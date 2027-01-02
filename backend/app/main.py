"""FastAPI application — all endpoints."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
from contextlib import aclosing, closing
from typing import Any

import anyio
import httpx
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from openai import APIConnectionError, RateLimitError
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy.exc import SQLAlchemyError, StatementError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import conversations as conv
from app import data_loader as dl
from app.agent import (
    MAX_RETRIES,
    SourceUnavailableError,
    _build_summary_prompt,
    _execute_sql,
    _fix_sql,
    _generate_sql,
    _get_db_type,
    _plan_query,
    _serialize_rows,
    _suggest_chart,
    multi_query_events,
    resolve_engine,
    resolve_source_name,
    run_pipeline,
)
from app.database import (
    get_external_engine,
    get_schema_ddl,
    get_schema_info,
    list_external_connections,
    readonly_engine,
    register_external_connection,
    remove_external_connection,
)
from app.llm_provider import get_llm
from app.logger import attach_to_uvicorn, get_frontend_logger, get_logger

logger = get_logger("api")
frontend_logger = get_frontend_logger()

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

limiter = Limiter(key_func=get_remote_address)

app = FastAPI(
    title="Datagentra API",
    description="Autonomous Data Analyst — Text-to-SQL with LLM",
    version="0.1.0",
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


def _env_list(name: str) -> list[str]:
    return [item.strip() for item in os.getenv(name, "").split(",") if item.strip()]


# There is no login: these lists are what keeps other websites away from the API.
_ALLOWED_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173", *_env_list("ALLOWED_ORIGINS")]
_ALLOWED_HOSTS = ["localhost", "127.0.0.1", *_env_list("ALLOWED_HOSTS")]

# The last middleware added runs first: log, Host, Origin, CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Middlewares pass receive and send through directly: BaseHTTPMiddleware buffers
# the response, so streamed events could get ahead of a disconnect.
def reject_foreign_origins(app: ASGIApp) -> ASGIApp:
    """CORS only hides the response: a request without preflight would still run."""
    async def middleware(scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http":
            origin = Request(scope).headers.get("origin")
            if origin is not None and origin not in _ALLOWED_ORIGINS:
                detail = "Origin not allowed. See ALLOWED_ORIGINS in the README."
                return await JSONResponse(status_code=403, content={"detail": detail})(scope, receive, send)
        await app(scope, receive, send)

    return middleware


app.add_middleware(reject_foreign_origins)

# Stops DNS rebinding: a foreign domain that resolves to this machine keeps its own Host.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=_ALLOWED_HOSTS)


def log_requests(app: ASGIApp) -> ASGIApp:
    async def middleware(scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await app(scope, receive, send)

        t0 = time.perf_counter()

        async def log_start(message: Message):
            if message["type"] == "http.response.start":
                request = Request(scope)
                logger.info(
                    "%s %s %d %.0fms | ip=%s",
                    request.method, request.url.path, message["status"], (time.perf_counter() - t0) * 1000,
                    request.client.host if request.client else "unknown",
                )
            await send(message)

        await app(scope, receive, log_start)

    return middleware


app.add_middleware(log_requests)


@app.on_event("startup")
async def on_startup():
    conv.init_db()
    attach_to_uvicorn()
    logger.info("Datagentra API started")


@app.on_event("shutdown")
async def on_shutdown():
    logger.info("Datagentra API shutting down")


# ---------------------------------------------------------------------------
# Active data source state (in-memory, per-server)
# ---------------------------------------------------------------------------

_active_source: dict = {"id": "sqlite_default", "type": "sqlite"}


def _chosen_source_id(requested: str | None) -> str | None:
    """The source to query: the requested one, else the active one (None means default)."""
    if requested:
        return requested
    active_id = _active_source["id"]
    return None if active_id == "sqlite_default" else active_id


# ---------------------------------------------------------------------------
# LLM error detection
# ---------------------------------------------------------------------------

_AUTH_ERROR_KEYWORDS = (
    "invalid_api_key",
    "incorrect api key",
    "invalid api key",
    "authentication",
    "unauthorized",
)

INVALID_API_KEY_MESSAGE = (
    "Invalid or expired API key. Please update your API key in Settings."
)


def _is_llm_auth_error(exc: BaseException) -> bool:
    """Return True when an LLM provider raised a 401-equivalent error."""
    status = getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
    if status == 401:
        return True

    response = getattr(exc, "response", None)
    response_status = getattr(response, "status_code", None) if response is not None else None
    if response_status == 401:
        return True

    if exc.__class__.__name__ in ("AuthenticationError", "PermissionDeniedError"):
        return True

    msg = str(exc).lower()
    if "401" in msg or any(kw in msg for kw in _AUTH_ERROR_KEYWORDS):
        return True

    return False


_BILLING_MESSAGE = (
    "Your OpenAI account has no active billing or remaining quota. "
    "Check https://platform.openai.com/account/billing and try again."
)
_RATE_MESSAGE = "The LLM provider is rate limiting requests. Wait a few seconds and try again."
_CONNECTION_MESSAGE = (
    "Could not reach the LLM provider. If you use Ollama, "
    "make sure it is running and OLLAMA_BASE_URL is correct."
)
_LLM_STATUS = {INVALID_API_KEY_MESSAGE: 401, _BILLING_MESSAGE: 402, _RATE_MESSAGE: 429, _CONNECTION_MESSAGE: 503}


def _friendly_llm_error(exc: Exception) -> str | None:
    if isinstance(exc, (SQLAlchemyError, HTTPException)):
        return None
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    message = str(exc).lower()
    if _is_llm_auth_error(exc):
        detail = INVALID_API_KEY_MESSAGE
    elif any(code in (getattr(exc, "code", None), getattr(exc, "type", None)) or code in message
             for code in ("billing_not_active", "insufficient_quota")):
        detail = _BILLING_MESSAGE
    elif isinstance(exc, RateLimitError) or status == 429 or re.search(r"(?:error code:|http)\s*429\b", message):
        detail = _RATE_MESSAGE
    elif (isinstance(exc, (httpx.ConnectError, APIConnectionError)) or message == "connection refused"
          or ("ollama" in message and ("connection refused" in message or "failed to connect" in message))):
        detail = _CONNECTION_MESSAGE
    else:
        return None
    logger.warning("LLM provider error | %s", exc)
    return detail


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class ChartConfig(BaseModel):
    x_key: str = ""
    y_keys: list[str] = []


class QueryPlan(BaseModel):
    needs_multiple_queries: bool = False
    first_query_title: str | None = None
    intent: str = "exploration"
    row_limit: int | None = None
    needs_chart: bool = True
    chart_hint: str | None = None
    user_wants_extensive: bool = False
    reasoning: str = ""


class QueryResult(BaseModel):
    title: str
    sql: str
    columns: list[str]
    rows: list[list[Any]]
    chart_type: str | None
    chart_config: ChartConfig | None
    chart_title: str | None
    status: str
    error: str | None


class AskResponse(BaseModel):
    queries: list[QueryResult] | None = None
    question: str
    sql: str
    columns: list[str]
    rows: list[list[Any]]
    summary: str
    chart_type: str
    chart_config: ChartConfig
    chart_title: str
    plan: QueryPlan
    source: str
    source_name: str
    llm_provider: str
    llm_model: str
    conversation_id: str


class AskRequest(BaseModel):
    question: str
    session_id: str | None = None
    conversation_id: str | None = None


class FixRequest(BaseModel):
    session_id: str
    prompt: str


class DataSourceSwitch(BaseModel):
    source_id: str


class UploadConfirm(DataSourceSwitch):
    replaces: str | None = None  # the uploaded source that this file takes the place of


class ConversationRename(BaseModel):
    title: str


class SetupRequest(BaseModel):
    provider: str   # "openai" | "ollama"
    model: str
    api_key: str | None = None


class DatabaseConnectRequest(BaseModel):
    db_type: str  # "postgres" | "mysql"
    host: str
    port: int
    database: str
    user: str
    password: str
    name: str | None = None


class RenameColumnRequest(BaseModel):
    session_id: str
    old_name: str
    new_name: str


class DropColumnRequest(BaseModel):
    session_id: str
    column_name: str


# ------ External database connections ------

@app.post("/api/database/connect")
async def connect_database(req: DatabaseConnectRequest):
    if req.db_type not in ("postgres", "mysql"):
        raise HTTPException(status_code=422, detail="db_type must be 'postgres' or 'mysql'.")
    import uuid as _uuid
    conn_id = f"{req.db_type}_{_uuid.uuid4().hex[:8]}"
    try:
        result = await asyncio.to_thread(
            register_external_connection,
            conn_id, req.db_type, req.host, req.port,
            req.database, req.user, req.password, req.name or "",
        )
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Connection failed: {exc}") from exc
    return {"status": "ok", "connection": result}


@app.get("/api/database/connections")
async def list_db_connections():
    return {"connections": list_external_connections()}


@app.delete("/api/database/connections/{conn_id}")
async def delete_db_connection(conn_id: str):
    if _active_source.get("id") == conn_id:
        _active_source["id"] = "sqlite_default"
        _active_source["type"] = "sqlite"
    removed = await asyncio.to_thread(remove_external_connection, conn_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Connection not found.")
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok"}


# ------ Ask endpoint ------

@app.post("/api/ask", response_model=AskResponse, response_model_exclude_unset=True)
@limiter.limit("10/minute")
async def ask(request: Request, req: AskRequest):
    """Main pipeline: natural language → SQL → results → chart."""
    try:
        session_id = _chosen_source_id(req.session_id)
        # Resolve the source first: a lost one must be reported even if the history cannot be read
        engine = await asyncio.to_thread(resolve_engine, session_id)
        # Fetch conversation history for context-aware SQL generation
        history = conv.get_recent_history(req.conversation_id) if req.conversation_id else []

        result = await asyncio.to_thread(
            run_pipeline, question=req.question, engine=engine, session_id=session_id, history=history
        )
    except SourceUnavailableError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        if detail := _friendly_llm_error(exc):
            raise HTTPException(status_code=_LLM_STATUS[detail], detail=detail) from exc
        status = 403 if isinstance(exc, PermissionError) else 422 if isinstance(exc, RuntimeError) else 500
        raise HTTPException(status_code=status, detail=str(exc)) from exc

    # Persist to conversation history
    conv_id = req.conversation_id
    if conv_id is None:
        conversation = conv.create_conversation()
        conv_id = conversation["id"]

    conv.auto_title(conv_id, req.question)
    conv.add_message(conv_id, "user", req.question)
    conv.add_message(conv_id, "agent", result.get("summary", ""), response=result)

    result["conversation_id"] = conv_id
    return result


# ------ Streaming ask endpoint ------

class AskStreamResponse(StreamingResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        async def send_event(message: Message):
            await send(message)
            # Buffered sends may not yield control to the disconnect listener.
            await anyio.lowlevel.checkpoint()

        # Listen even on ASGI 2.4+, where StreamingResponse only detects a
        # disconnect on the next send (potentially after saving the answer).
        async with anyio.create_task_group() as group:
            async def stream():
                async with aclosing(self.body_iterator):
                    await self.stream_response(send_event)
                group.cancel_scope.cancel()

            group.start_soon(stream)
            await self.listen_for_disconnect(receive)
            group.cancel_scope.cancel()


def _save_stream_result(req: AskRequest, result: dict) -> str:
    # Finish both writes in the same worker even if the client leaves during the save.
    conv_id = req.conversation_id
    if conv_id is None:
        conversation = conv.create_conversation()
        conv_id = conversation["id"]
    conv.auto_title(conv_id, req.question)
    conv.add_message(conv_id, "user", req.question)
    conv.add_message(conv_id, "agent", result["summary"], result)
    return conv_id


@app.post("/api/ask/stream")
@limiter.limit("10/minute")
async def ask_stream(request: Request, req: AskRequest):
    """Streaming pipeline: yields NDJSON events as each step completes.

    Events:
      {"event": "plan",         "plan": {...}}
      {"event": "sql",          "sql": "..."}
      {"event": "data",         "columns": [...], "rows": [...]}
      {"event": "query_error",  "query_index": 1, "query_title": "...", "db_error": "...", "sql": "..."}
      {"event": "summary_chunk","chunk": "..."}
      {"event": "chart",        "chart_type": "...", "chart_config": {...}, "chart_title": "..."}
      {"event": "done",         ...full result + "conversation_id"}
      {"event": "error",        "detail": "..."}
      {"event": "error",        "detail": "...", "db_error": "...", "sql": "..."} (execution retries exhausted)
      {"event": "error",        "detail": "...", "code": "source_unavailable"} (unknown session_id)

    Multi-query sql, data and chart events include query_index and query_title.
    """
    async def generate():
        try:
            session_id = _chosen_source_id(req.session_id)
            engine = await asyncio.to_thread(resolve_engine, session_id)
            source_name = resolve_source_name(session_id)
            history = conv.get_recent_history(req.conversation_id) if req.conversation_id else []

            db_type = _get_db_type(engine)
            ddl = await asyncio.to_thread(get_schema_ddl, engine)

            # Step 1: Plan
            plan = await asyncio.to_thread(_plan_query, req.question, ddl, history)
            yield json.dumps({"event": "plan", "plan": plan}) + "\n"

            if plan.get("needs_multiple_queries"):
                events = multi_query_events(
                    req.question, ddl, engine, history, plan, session_id, get_llm(),
                    source_name=source_name, stream=True, check_cancelled=anyio.from_thread.check_cancelled,
                )
                with closing(events):
                    while (event := await anyio.to_thread.run_sync(next, events, None)) is not None:
                        await anyio.lowlevel.checkpoint_if_cancelled()
                        if event["event"] == "done":
                            result = {k: v for k, v in event.items() if k != "event"}
                            event["conversation_id"] = await asyncio.to_thread(_save_stream_result, req, result)
                        yield json.dumps(event) + "\n"
                return

            # Step 2: Generate SQL (using the plan)
            sql = await asyncio.to_thread(
                _generate_sql, req.question, ddl, db_type, history, plan, engine.dialect.name
            )
            yield json.dumps({"event": "sql", "sql": sql}) + "\n"

            # Step 2: Execute with retries
            columns: list[str] = []
            rows: list[list] = []
            last_error = ""
            for attempt in range(MAX_RETRIES + 1):
                try:
                    columns, rows = await asyncio.to_thread(_execute_sql, sql, engine)
                    break
                except PermissionError as exc:
                    yield json.dumps({"event": "error", "detail": str(exc)}) + "\n"
                    return
                except SourceUnavailableError:
                    raise
                except Exception as exc:
                    last_error = str(exc)
                    if attempt < MAX_RETRIES:
                        sql = await asyncio.to_thread(
                            _fix_sql, sql, last_error, req.question, ddl, db_type, engine.dialect.name
                        )
                        yield json.dumps({"event": "sql", "sql": sql}) + "\n"
                    else:
                        original = exc.orig if isinstance(exc, StatementError) else None
                        yield json.dumps({
                            "event": "error",
                            "detail": f"Query failed after {MAX_RETRIES} retries.",
                            "db_error": str(original) if original is not None else last_error,
                            "sql": sql,
                        }) + "\n"
                        return

            serialized_rows = _serialize_rows(rows)
            yield json.dumps({"event": "data", "columns": columns, "rows": serialized_rows}) + "\n"

            # Stream summary chunks and task completions through the same queue.
            llm = get_llm()
            summary_prompt = _build_summary_prompt(req.question, columns, rows)
            summary = ""
            updates: asyncio.Queue[str | asyncio.Task] = asyncio.Queue()
            loop = asyncio.get_running_loop()
            stopped = threading.Event()

            def _produce_summary() -> None:
                if not hasattr(llm, "stream"):
                    text = llm.invoke(summary_prompt)
                    if not stopped.is_set():
                        loop.call_soon_threadsafe(updates.put_nowait, text)
                    return
                chunks = llm.stream(summary_prompt)
                try:
                    for raw in chunks:
                        if stopped.is_set():
                            return
                        # Reasoning models may send empty chunks before any text.
                        loop.call_soon_threadsafe(summary_started.set)
                        chunk = raw if isinstance(raw, str) else (
                            raw.content if hasattr(raw, "content") else str(raw)
                        )
                        if chunk:
                            loop.call_soon_threadsafe(updates.put_nowait, chunk)
                finally:
                    # A local model keeps generating until its stream is closed.
                    if hasattr(chunks, "close"):
                        chunks.close()

            summary_started = asyncio.Event()

            async def _produce_chart():
                # A serial provider must receive the summary request first.
                # A local table needs no model call and can be sent immediately.
                if plan.get("needs_chart") is not False:
                    await summary_started.wait()
                return await asyncio.to_thread(_suggest_chart, req.question, columns, rows, plan)

            summary_task = asyncio.create_task(asyncio.to_thread(_produce_summary))
            chart_task = asyncio.create_task(_produce_chart())
            pending = {summary_task, chart_task}
            for task in pending:
                task.add_done_callback(updates.put_nowait)

            try:
                while pending:
                    update = await updates.get()
                    # A disconnect can arrive together with the last update: do not go on to save.
                    await anyio.lowlevel.checkpoint_if_cancelled()
                    if isinstance(update, str):
                        summary += update
                        yield json.dumps({"event": "summary_chunk", "chunk": update}) + "\n"
                        continue

                    pending.remove(update)
                    result = update.result()
                    if update is summary_task:
                        summary_started.set()  # No chunks: empty stream or invoke only.
                    else:
                        chart_type, chart_config, chart_title = result
                        yield json.dumps({
                            "event": "chart", "chart_type": chart_type,
                            "chart_config": chart_config, "chart_title": chart_title,
                        }) + "\n"
            finally:
                stopped.set()
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

            summary = re.sub(r"<think>[\s\S]*?</think>", "", summary, flags=re.IGNORECASE).strip()

            # Persist to conversation history
            full_result: dict = {
                "question": req.question,
                "sql": sql,
                "columns": columns,
                "rows": serialized_rows,
                "summary": summary,
                "chart_type": chart_type,
                "chart_config": chart_config,
                "chart_title": chart_title,
                "plan": plan,
                "source": session_id or "sqlite_default",
                "source_name": source_name,
                "llm_provider": llm.provider_name,
                "llm_model": llm.model,
            }
            conv_id = await asyncio.to_thread(_save_stream_result, req, full_result)

            yield json.dumps({"event": "done", **full_result, "conversation_id": conv_id}) + "\n"

        except SourceUnavailableError as exc:
            yield json.dumps({"event": "error", "code": "source_unavailable", "detail": str(exc)}) + "\n"
        except Exception as exc:
            yield json.dumps({"event": "error", "detail": _friendly_llm_error(exc) or str(exc)}) + "\n"

    return AskStreamResponse(generate(), media_type="application/x-ndjson")


# ------ Schema question suggestions ------

_suggest_cache: dict[tuple[str, str, str, str], tuple[float, list[str]]] = {}


@app.get("/api/suggest")
@limiter.limit("5/minute")
async def suggest_questions(request: Request):
    """Generate interesting data exploration questions based on the active schema."""
    source_type = _active_source["type"]
    source_id = _active_source["id"]

    if source_type in ("postgres", "mysql"):
        engine = await asyncio.to_thread(get_external_engine, source_id)
        if engine is None:
            raise HTTPException(status_code=404, detail="External connection not found.")
    elif source_id == "sqlite_default":
        engine = readonly_engine
    else:
        from app.data_loader import get_engine_for_session
        uploaded = dl.get_session(source_id) is not None
        engine = await asyncio.to_thread(get_engine_for_session, source_id)
        if engine is None:
            # An upload removed meanwhile must not get the questions of another database.
            if uploaded:
                raise HTTPException(status_code=404, detail="Session engine not found.")
            engine = readonly_engine

    try:
        ddl = await asyncio.to_thread(get_schema_ddl, engine)
        llm = get_llm()

        key = (source_id, hashlib.sha256(ddl.encode()).hexdigest(), llm.provider_name, llm.model)
        try:
            ttl = int(os.getenv("SUGGEST_CACHE_TTL_SECONDS", "600"))
        except ValueError:
            ttl = 600
        now = time.monotonic()
        for expired in [k for k, (deadline, _) in _suggest_cache.items() if deadline <= now]:
            del _suggest_cache[expired]
        if ttl > 0 and key in _suggest_cache:
            return {"questions": _suggest_cache[key][1]}

        prompt = f"""You are a data analyst helping users explore a new database. Based on this schema, suggest 8 specific and interesting analytical questions a business user might ask.

Schema:
{ddl}

Rules:
- Reference actual table and column names from the schema
- Mix different query types: rankings, trends, aggregations, distributions, comparisons
- Keep each question concise (under 65 characters)
- Return exactly 8 questions, one per line, no numbering, no bullet points

Questions:"""

        raw = await asyncio.to_thread(llm.invoke, prompt)
        raw = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.IGNORECASE).strip()

        questions = [
            line.strip().lstrip("0123456789.-) ")
            for line in raw.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ][:8]

        if ttl > 0:
            _suggest_cache[key] = (time.monotonic() + ttl, questions)
        return {"questions": questions}
    except HTTPException:
        raise
    except SourceUnavailableError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        if detail := _friendly_llm_error(exc):
            raise HTTPException(status_code=_LLM_STATUS[detail], detail=detail) from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ------ Conversation endpoints ------

@app.get("/api/conversations")
async def list_conversations():
    return {"conversations": conv.list_conversations()}


@app.post("/api/conversations")
async def create_conversation():
    return conv.create_conversation()


@app.get("/api/conversations/{conv_id}")
async def get_conversation(conv_id: str):
    data = conv.get_conversation(conv_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return data


@app.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: str):
    if not conv.delete_conversation(conv_id):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"status": "ok"}


@app.patch("/api/conversations/{conv_id}")
async def rename_conversation(conv_id: str, req: ConversationRename):
    if not conv.rename_conversation(conv_id, req.title):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"status": "ok"}


# ------ Upload endpoints ------

_UPLOAD_CORRECTION_TIMEOUT = 120


@app.post("/api/upload")
async def upload_file(file: UploadFile, separator: dl.CsvSeparator | None = None, skip_blank_header: bool = False):
    """Upload a CSV, Excel or SQLite file. Choose a separator to bypass CSV detection."""
    filename = file.filename or "upload"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if ext not in ("csv", "db", "xlsx", "xls"):
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported file type '.{ext}'. Accepted: .csv, .xlsx, .db",
        )
    if ext != "csv" and (separator is not None or skip_blank_header):
        raise HTTPException(status_code=422, detail="CSV format options only apply to .csv uploads.")

    content = await file.read()

    try:
        if ext == "csv":
            # A doubtful file is read once per separator: keep the server answering meanwhile.
            result = await asyncio.to_thread(
                dl.load_csv, content, filename, separator=separator, skip_blank_header=skip_blank_header
            )
        elif ext in ("xlsx", "xls"):
            result = dl.load_excel(content, filename)
        else:
            result = dl.load_sqlite(content, filename)
    except dl.AmbiguousCsvError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc), "options": exc.options})
    except dl.ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return result


@app.post("/api/upload/fix")
async def fix_upload(req: FixRequest):
    """Apply a natural-language correction to an uploaded CSV or Excel table."""
    try:
        deadline = time.monotonic() + _UPLOAD_CORRECTION_TIMEOUT
        async with asyncio.timeout(_UPLOAD_CORRECTION_TIMEOUT):
            return await asyncio.to_thread(dl.apply_correction, req.session_id, req.prompt, deadline=deadline)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="The correction timed out. Please try again.") from exc
    except dl.ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        if detail := _friendly_llm_error(exc):
            raise HTTPException(status_code=_LLM_STATUS[detail], detail=detail) from exc
        logger.exception("Upload correction failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc  # as /api/ask does


@app.post("/api/upload/rename-column")
async def rename_column(req: RenameColumnRequest):
    try:
        result = dl.rename_column(req.session_id, req.old_name, req.new_name)
        return result
    except dl.ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/upload/drop-column")
async def drop_column(req: DropColumnRequest):
    try:
        result = dl.drop_column(req.session_id, req.column_name)
        return result
    except dl.ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/upload/confirm")
async def confirm_upload(req: UploadConfirm):
    """Confirm an uploaded file as the active data source, in place of another upload if asked."""
    session = dl.get_session(req.source_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session '{req.source_id}' not found.")

    _active_source["id"] = req.source_id
    _active_source["type"] = session["source_type"]
    if req.replaces and req.replaces != req.source_id:
        dl.delete_session(req.replaces)  # only uploads are sessions: other sources are left alone

    return {"status": "ok", "active_source": _active_source}


@app.delete("/api/upload/{session_id}")
async def delete_upload(session_id: str):
    """Forget an uploaded file and delete its temporary copy."""
    try:
        removed = await asyncio.to_thread(dl.remove_upload, session_id)
    except OSError as exc:
        logger.warning("Could not delete the copy of an upload | session=%s | error=%s", session_id, exc)
        raise HTTPException(status_code=409, detail="The file is in use. Wait a moment and try again.") from exc
    if not removed:
        raise HTTPException(status_code=404, detail="Upload not found.")
    if _active_source["id"] == session_id:
        _active_source["id"] = "sqlite_default"
        _active_source["type"] = "sqlite"
    return {"status": "ok"}


# ------ Schema endpoint ------

@app.get("/api/schema")
async def get_schema():
    """Return the schema of the currently active data source."""
    try:
        source_id = _active_source["id"]
        source_type = _active_source["type"]

        if source_type in ("postgres", "mysql"):
            ext_engine = get_external_engine(source_id)
            if ext_engine is None:
                raise HTTPException(status_code=404, detail="External connection not found.")
            schema = get_schema_info(ext_engine)
        elif source_id == "sqlite_default":
            schema = get_schema_info(readonly_engine)
        else:
            from app.data_loader import get_engine_for_session
            engine = await asyncio.to_thread(get_engine_for_session, source_id)
            if engine is None:
                raise HTTPException(status_code=404, detail="Session engine not found.")
            schema = get_schema_info(engine)

        return {
            "source_id": source_id,
            "source_type": source_type,
            "tables": schema,
        }
    except HTTPException:
        raise
    except SourceUnavailableError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ------ Data source management ------

@app.get("/api/datasource")
async def list_datasources():
    """List all available data sources."""
    sources = [
        {
            "id": "sqlite_default",
            "type": "sqlite",
            "name": "E-commerce (default)",
            "active": _active_source["id"] == "sqlite_default",
        }
    ]
    for session_id in dl.list_sessions():
        session = dl.get_session(session_id)
        if session:
            sources.append({
                "id": session_id,
                "type": session["source_type"],
                "name": session.get("filename", session_id),
                "active": _active_source["id"] == session_id,
            })

    for ext in list_external_connections():
        sources.append({
            "id": ext["id"],
            "type": ext["type"],
            "name": ext["name"],
            "active": _active_source["id"] == ext["id"],
        })

    return {"sources": sources, "active": _active_source}


@app.put("/api/datasource")
async def switch_datasource(req: DataSourceSwitch):
    """Switch the active data source."""
    if req.source_id == "sqlite_default":
        _active_source["id"] = "sqlite_default"
        _active_source["type"] = "sqlite"
        return {"status": "ok", "active_source": _active_source}

    ext_engine = await asyncio.to_thread(get_external_engine, req.source_id)
    if ext_engine is not None:
        ext_conns = list_external_connections()
        ext_info = next((c for c in ext_conns if c["id"] == req.source_id), None)
        if ext_info:
            _active_source["id"] = req.source_id
            _active_source["type"] = ext_info["type"]
            return {"status": "ok", "active_source": _active_source}

    session = dl.get_session(req.source_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session '{req.source_id}' not found.")

    _active_source["id"] = req.source_id
    _active_source["type"] = session["source_type"]

    return {"status": "ok", "active_source": _active_source}


# ------ LLM info ------

@app.get("/api/llm-info")
async def llm_info():
    """Return active LLM provider info."""
    from app.llm_provider import get_llm
    try:
        llm = get_llm()
        return {"provider": llm.provider_name, "model": llm.model}
    except Exception as exc:
        return {"provider": "unknown", "model": "unknown", "error": str(exc)}


# ------ Setup & Config ------

# Priority order for sorting OpenAI models in the UI
_OPENAI_MODEL_PRIORITY = [
    "gpt-4o",
    "gpt-4o-mini",
    "gpt-4-turbo",
    "gpt-4",
    "gpt-3.5-turbo",
]

# Models to exclude from the list (embeddings, audio, image, etc.)
_OPENAI_MODEL_EXCLUDE_PREFIXES = (
    "text-", "tts-", "whisper-", "dall-e", "davinci", "babbage",
    "curie", "ada", "embedding", "moderation", "o1-mini", "o1-preview",
)


def _sort_openai_models(models: list[dict]) -> list[dict]:
    """Sort models: known priority first, then alphabetical."""
    def key(m: dict) -> tuple:
        mid = m["id"]
        try:
            return (0, _OPENAI_MODEL_PRIORITY.index(mid))
        except ValueError:
            return (1, mid)
    return sorted(models, key=key)


@app.get("/api/setup/status")
async def get_setup_status():
    """Check whether the LLM is properly configured."""
    provider = os.getenv("LLM_PROVIDER", "openai").lower()
    if provider == "openai":
        api_key = os.getenv("OPENAI_API_KEY", "")
        configured = bool(api_key) and api_key not in ("", "sk-your-key-here")
        return {"configured": configured, "provider": provider, "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini")}
    # ollama: configured if model is set
    model = os.getenv("OLLAMA_MODEL", "")
    return {"configured": bool(model), "provider": provider, "model": model}


@app.post("/api/setup")
async def save_setup(req: SetupRequest):
    """Persist LLM configuration to LLM_SETTINGS_PATH, or .env without it, and reload the singleton."""
    from pathlib import Path

    from dotenv import set_key

    from app.llm_provider import reset_llm

    env_path = os.getenv("LLM_SETTINGS_PATH") or str(Path(__file__).parent.parent / ".env")

    set_key(env_path, "LLM_PROVIDER", req.provider)
    os.environ["LLM_PROVIDER"] = req.provider

    if req.provider == "openai":
        if req.api_key:
            set_key(env_path, "OPENAI_API_KEY", req.api_key)
            os.environ["OPENAI_API_KEY"] = req.api_key
        set_key(env_path, "OPENAI_MODEL", req.model)
        os.environ["OPENAI_MODEL"] = req.model
    else:
        set_key(env_path, "OLLAMA_MODEL", req.model)
        os.environ["OLLAMA_MODEL"] = req.model

    reset_llm()
    return {"status": "ok", "provider": req.provider, "model": req.model}


@app.get("/api/ollama/models")
async def get_ollama_models():
    """List models available in the local Ollama instance."""
    import httpx
    base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{base_url}/api/tags", timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            models = [{"name": m["name"], "size": m.get("size", 0)} for m in data.get("models", [])]
            return {"running": True, "models": models, "base_url": base_url}
    except Exception:
        return {"running": False, "models": [], "base_url": base_url}


@app.get("/api/openai/models/current")
async def get_openai_models_current():
    """Return the available GPT models using the already-configured OPENAI_API_KEY."""
    import httpx
    api_key = os.getenv("OPENAI_API_KEY", "")
    if not api_key or api_key in ("", "sk-your-key-here"):
        raise HTTPException(status_code=404, detail="No OpenAI API key configured.")
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://api.openai.com/v1/models",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10.0,
            )
            if resp.status_code == 401:
                raise HTTPException(status_code=401, detail="Stored API key is invalid.")
            resp.raise_for_status()
            data = resp.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach OpenAI: {exc}") from exc

    models = [
        {"id": m["id"], "name": m["id"]}
        for m in data.get("data", [])
        if m["id"].startswith("gpt-")
        and not any(m["id"].startswith(p) for p in _OPENAI_MODEL_EXCLUDE_PREFIXES)
    ]
    return {"valid": True, "models": _sort_openai_models(models)}


# ------ Frontend log ingestion ------

class FrontendLogEntry(BaseModel):
    level: str           # "debug" | "info" | "warn" | "error"
    message: str
    context: dict | None = None
    timestamp: str | None = None


_FRONTEND_LOG_LEVELS = {
    "debug": 10,
    "info": 20,
    "warn": 30,
    "warning": 30,
    "error": 40,
}


@app.post("/api/logs")
async def ingest_frontend_log(entry: FrontendLogEntry):
    """Receive a log entry from the browser and write it to logs/frontend/client.log."""
    level = _FRONTEND_LOG_LEVELS.get(entry.level.lower(), 20)
    ctx = f" | ctx={entry.context}" if entry.context else ""
    ts = f" | ts={entry.timestamp}" if entry.timestamp else ""
    frontend_logger.log(level, "[%s]%s%s %s", entry.level.upper(), ts, ctx, entry.message)
    return {"ok": True}


class OpenAIValidateRequest(BaseModel):
    api_key: str


@app.post("/api/openai/models")
async def get_openai_models_with_key(req: OpenAIValidateRequest):
    """Validate an OpenAI API key and return the available GPT models."""
    import httpx
    if not req.api_key.startswith("sk-"):
        raise HTTPException(status_code=422, detail="API key must start with 'sk-'.")
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://api.openai.com/v1/models",
                headers={"Authorization": f"Bearer {req.api_key}"},
                timeout=10.0,
            )
            if resp.status_code == 401:
                raise HTTPException(status_code=401, detail="Invalid API key.")
            if resp.status_code == 429:
                raise HTTPException(status_code=429, detail="Rate limited. Try again in a moment.")
            resp.raise_for_status()
            data = resp.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach OpenAI: {exc}") from exc

    # Filter to GPT chat/completion models only
    models = [
        {"id": m["id"], "name": m["id"]}
        for m in data.get("data", [])
        if m["id"].startswith("gpt-")
        and not any(m["id"].startswith(p) for p in _OPENAI_MODEL_EXCLUDE_PREFIXES)
    ]
    return {"valid": True, "models": _sort_openai_models(models)}
