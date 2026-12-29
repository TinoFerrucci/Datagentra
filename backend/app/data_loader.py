"""Data loader: handles CSV, Excel and SQLite file uploads, validation, analysis, and correction."""
from __future__ import annotations

import csv
import io
import os
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from pathlib import Path
from tempfile import gettempdir
from typing import Any
from unicodedata import decimal

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy import inspect as sa_inspect

from app.logger import get_logger

logger = get_logger("data_loader")

MAX_COLUMNS = 30
MAX_TABLES = 20
MAX_FILE_SIZE_MB = int(os.getenv("MAX_UPLOAD_SIZE_MB", "50"))


class ValidationError(Exception):
    pass


# ---------------------------------------------------------------------------
# In-memory session store
# ---------------------------------------------------------------------------

_sessions: dict[str, dict] = {}


def get_session(session_id: str) -> dict | None:
    return _sessions.get(session_id)


def set_session(session_id: str, data: dict) -> None:
    _sessions[session_id] = data


def delete_session(session_id: str) -> None:
    _sessions.pop(session_id, None)


def list_sessions() -> list[str]:
    return list(_sessions.keys())


# ---------------------------------------------------------------------------
# Column analysis helpers
# ---------------------------------------------------------------------------

def _infer_dtype_label(series: pd.Series) -> str:
    dtype = str(series.dtype)
    if "int" in dtype:
        return "INT"
    if "float" in dtype:
        return "FLOAT"
    if "datetime" in dtype or "date" in dtype:
        return "DATE"
    if "bool" in dtype:
        return "BOOLEAN"
    return "VARCHAR"


def _analyze_column(series: pd.Series) -> dict:
    dtype_label = _infer_dtype_label(series)
    total = len(series)
    null_count = int(series.isna().sum())
    null_pct = round(null_count / total * 100, 1) if total > 0 else 0.0
    unique_count = int(series.nunique(dropna=True))

    info: dict[str, Any] = {
        "dtype": dtype_label,
        "null_pct": null_pct,
        "unique_count": unique_count,
    }

    if dtype_label in ("INT", "FLOAT"):
        numeric = series.dropna()
        if len(numeric) > 0:
            info["min"] = float(numeric.min())
            info["max"] = float(numeric.max())
            info["mean"] = round(float(numeric.mean()), 4)
    else:
        top = series.value_counts(dropna=True).head(5)
        info["top_values"] = top.index.tolist()

    return info


def _analyze_dataframe(df: pd.DataFrame) -> dict:
    return {col: _analyze_column(df[col]) for col in df.columns}


# ---------------------------------------------------------------------------
# CSV loader
# ---------------------------------------------------------------------------

# A quote opens a quoted field only at the start of the field.
# Possessive repeats (*+) keep no backtracking state: an unclosed quote can span the whole file.
_QUOTED_FIELD = r'(?<![^,;\t\r\n])"(?:[^"]|"")*+"'
_HEADER_RECORD = re.compile(rf"(?:{_QUOTED_FIELD}|[^\r\n])*+")
# '7', '7,5', '1.234,56' or '1,25E+08'; '1.5' is not one of them.
_EUROPEAN_NUMBER = r"[+-]?(?:(?:[1-9]\d{0,2}(?:\.\d{3})+|\d+)(?:,\d+)?|\d+,\d+[eE][+-]?\d+)"

# The standard library stops at 128KB per field; the upload size limit already bounds it.
csv.field_size_limit(2**31 - 1)


def _decode_csv(content: bytes) -> str:
    """Decode CSV bytes: UTF-8 (with or without BOM) first, cp1252 as fallback."""
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        if b"\0" in content:  # UTF-16: cp1252 would turn it into garbage
            raise ValidationError("Could not parse CSV: save the file as UTF-8.") from None
        return content.decode("cp1252")


def _detect_separator(text: str) -> str:
    """Use the header to propose separators and the first data row to break ambiguity."""
    header = _HEADER_RECORD.match(text.lstrip(" ")).group()
    unquoted = re.sub(_QUOTED_FIELD, "", header)
    separators = (",", ";", "\t")
    preferred = next((sep for sep in separators if sep in unquoted), ",")
    if "," in unquoted or not any(sep != preferred and sep in header for sep in separators):
        return preferred

    # Quote boundaries depend on the separator being tested, not on every candidate.
    with io.StringIO(text, newline="") as stream:
        for separator in (preferred, *(sep for sep in separators if sep != preferred)):
            if separator not in header:
                continue
            stream.seek(0)
            rows = csv.reader(stream, delimiter=separator)
            width = len(next(rows, []))
            first_row = next((row for row in rows if row), [])
            if width > 1 and len(first_row) >= width and not any(first_row[width:]):
                return separator
    return preferred


def _reject_extra_fields(text: str, separator: str, expected: int) -> None:
    """Reject rows with more values than the header: pandas would drop them or use them as index."""
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=separator)
    for number, row in enumerate(rows, start=1):
        if any(row[expected:]):
            raise ValidationError(
                f"CSV row {number} has {len(row)} fields but the header has {expected}; "
                "check the separator and the quotes."
            )


def _apply_decimal_comma(df: pd.DataFrame, text_df: pd.DataFrame) -> None:
    """Convert in df the columns of numbers where text_df shows a decimal comma."""
    for column in text_df.columns:
        values = text_df[column].dropna().str.strip()
        values = values[values != ""]
        if not values.str.contains(",").any():
            continue  # a comma in another column says nothing about the dots of this one
        plain = values.str.replace(".", "", regex=False).str.replace(",", ".", regex=False)
        plain = plain.str.replace(r"(?![0-9])\d", lambda match: str(decimal(match[0])), regex=True)
        # A cell such as '1.5' is not European: it keeps its dot.
        numbers = pd.to_numeric(values.mask(values.str.fullmatch(_EUROPEAN_NUMBER), plain), errors="coerce")
        if numbers.notna().all():
            df[column] = numbers


def load_csv(content: bytes, filename: str) -> dict:
    """Load, validate, and analyze a CSV file. Returns session data."""
    size_mb = len(content) / (1024 * 1024)
    logger.info("CSV upload | filename=%s | size=%.2fMB", filename, size_mb)
    if size_mb > MAX_FILE_SIZE_MB:
        logger.warning("CSV rejected: size %.2fMB exceeds limit %dMB", size_mb, MAX_FILE_SIZE_MB)
        raise ValidationError(f"File exceeds maximum size of {MAX_FILE_SIZE_MB}MB (got {size_mb:.1f}MB).")

    try:
        decoded = _decode_csv(content)
        blank_prefix = re.match(r"(?:[ \t]*(?:\r\n|\r|\n))*", decoded)
        text = decoded[blank_prefix.end():]
        separator = _detect_separator(text)
        if separator == "\t":
            # A tab-only line is a header with empty fields in TSV, not a blank line.
            empty_header = re.search(r"(?<![^\r\n])\t+(?=[\r\n])", blank_prefix.group())
            if empty_header:
                text = decoded[empty_header.start():]
        # index_col=False: no column of the file ever becomes the index, which is not persisted.
        options: dict[str, Any] = {"sep": separator, "index_col": False}
        header = pd.read_csv(io.StringIO(text), nrows=0, **options)  # the header as pandas reads it
        _reject_extra_fields(text, separator, len(header.columns))
        df = pd.read_csv(io.StringIO(text), **options)
        if separator == ";":
            _apply_decimal_comma(df, pd.read_csv(io.StringIO(text), dtype=str, **options))
    except ValidationError:
        raise
    except Exception as exc:
        logger.error("CSV parse error | filename=%s | error=%s", filename, exc)
        raise ValidationError(f"Could not parse CSV: {exc}") from exc

    if len(df.columns) > MAX_COLUMNS:
        logger.warning("CSV rejected: %d columns exceeds limit %d", len(df.columns), MAX_COLUMNS)
        raise ValidationError(
            f"CSV has {len(df.columns)} columns but maximum allowed is {MAX_COLUMNS}. "
            "Please reduce the number of columns before uploading."
        )

    session_id = str(uuid.uuid4())
    columns_info = _analyze_dataframe(df)
    preview = df.head(10).fillna("").to_dict(orient="records")

    session_data = {
        "session_id": session_id,
        "source_type": "csv",
        "filename": filename,
        "df": df,
        "columns_info": columns_info,
        "preview_rows": preview,
        "table_name": Path(filename).stem.replace(" ", "_").replace("-", "_"),
    }

    set_session(session_id, session_data)
    logger.info("CSV loaded | session=%s | rows=%d | cols=%d", session_id, len(df), len(df.columns))
    return _build_response(session_data)


def _build_response(session_data: dict) -> dict:
    df = session_data.get("df")
    source_type = session_data["source_type"]
    if df is not None:
        col_count = len(df.columns)
    else:
        col_count = session_data.get("table_count", 1)
    return {
        "session_id": session_data["session_id"],
        "source_type": source_type,
        "filename": session_data.get("filename", ""),
        "table_count": col_count if source_type in ("csv", "xlsx") else session_data.get("table_count", 1),
        "schema_analysis": session_data["columns_info"],
        "preview_rows": session_data["preview_rows"],
        "columns_info": session_data["columns_info"],
    }


# ---------------------------------------------------------------------------
# Excel loader
# ---------------------------------------------------------------------------

def load_excel(content: bytes, filename: str) -> dict:
    size_mb = len(content) / (1024 * 1024)
    logger.info("Excel upload | filename=%s | size=%.2fMB", filename, size_mb)
    if size_mb > MAX_FILE_SIZE_MB:
        raise ValidationError(f"File exceeds maximum size of {MAX_FILE_SIZE_MB}MB (got {size_mb:.1f}MB).")

    try:
        df = pd.read_excel(io.BytesIO(content), engine="openpyxl")
    except Exception as exc:
        logger.error("Excel parse error | filename=%s | error=%s", filename, exc)
        raise ValidationError(f"Could not parse Excel file: {exc}") from exc

    if len(df.columns) > MAX_COLUMNS:
        raise ValidationError(
            f"Excel has {len(df.columns)} columns but maximum allowed is {MAX_COLUMNS}."
        )

    session_id = str(uuid.uuid4())
    columns_info = _analyze_dataframe(df)
    preview = df.head(10).fillna("").to_dict(orient="records")

    session_data = {
        "session_id": session_id,
        "source_type": "xlsx",
        "filename": filename,
        "df": df,
        "columns_info": columns_info,
        "preview_rows": preview,
        "table_name": Path(filename).stem.replace(" ", "_").replace("-", "_"),
    }

    set_session(session_id, session_data)
    logger.info("Excel loaded | session=%s | rows=%d | cols=%d", session_id, len(df), len(df.columns))
    return _build_response(session_data)


# ---------------------------------------------------------------------------
# SQLite loader
# ---------------------------------------------------------------------------

def load_sqlite(content: bytes, filename: str) -> dict:
    """Load, validate, and analyze a SQLite .db file."""
    size_mb = len(content) / (1024 * 1024)
    logger.info("SQLite upload | filename=%s | size=%.2fMB", filename, size_mb)
    if size_mb > MAX_FILE_SIZE_MB:
        logger.warning("SQLite rejected: size %.2fMB exceeds limit %dMB", size_mb, MAX_FILE_SIZE_MB)
        raise ValidationError(f"File exceeds maximum size of {MAX_FILE_SIZE_MB}MB.")

    # Write to temp file
    session_id = str(uuid.uuid4())
    tmp_path = Path(gettempdir()) / f"datagentra_{session_id}.db"
    tmp_path.write_bytes(content)

    try:
        with closing(sqlite3.connect(str(tmp_path))) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [row[0] for row in cursor.fetchall()]
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        raise ValidationError(f"Could not open SQLite file: {exc}") from exc

    if len(tables) > MAX_TABLES:
        tmp_path.unlink(missing_ok=True)
        raise ValidationError(
            f"SQLite database has {len(tables)} tables but maximum allowed is {MAX_TABLES}."
        )

    # Validate columns per table
    try:
        engine = create_engine(f"sqlite:///{tmp_path}")
        try:
            inspector = sa_inspect(engine)

            all_columns_info: dict[str, Any] = {}
            preview_rows: list[dict] = []

            for table in tables:
                cols = inspector.get_columns(table)
                if len(cols) > MAX_COLUMNS:
                    raise ValidationError(
                        f"Table '{table}' has {len(cols)} columns but maximum allowed is {MAX_COLUMNS}."
                    )

                try:
                    df_table = pd.read_sql_table(table, engine)
                    table_cols_info = _analyze_dataframe(df_table)
                    all_columns_info[table] = table_cols_info
                    if not preview_rows:
                        preview_rows = df_table.head(10).fillna("").to_dict(orient="records")
                except Exception:
                    all_columns_info[table] = {}
        finally:
            engine.dispose()
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    session_data = {
        "session_id": session_id,
        "source_type": "sqlite",
        "filename": filename,
        "db_path": str(tmp_path),
        "tables": tables,
        "table_count": len(tables),
        "columns_info": all_columns_info,
        "preview_rows": preview_rows,
        "df": None,
    }

    set_session(session_id, session_data)
    logger.info("SQLite loaded | session=%s | tables=%d | names=%s", session_id, len(tables), tables)

    return {
        "session_id": session_id,
        "source_type": "sqlite",
        "filename": filename,
        "table_count": len(tables),
        "schema_analysis": all_columns_info,
        "preview_rows": preview_rows,
        "columns_info": all_columns_info,
    }


# ---------------------------------------------------------------------------
# Interactive correction
# ---------------------------------------------------------------------------

def apply_correction(session_id: str, prompt: str) -> dict:
    """Apply a natural-language correction to a CSV dataframe using the LLM."""
    import json
    import re

    logger.info("Applying correction | session=%s | prompt=%s", session_id, prompt[:120])
    session = get_session(session_id)
    if session is None:
        logger.warning("Correction failed: session not found | session=%s", session_id)
        raise ValidationError(f"Session '{session_id}' not found.")
    if session["source_type"] not in ("csv", "xlsx"):
        raise ValidationError("Corrections are only supported for CSV and Excel sources.")

    df: pd.DataFrame = session["df"].copy()
    columns = list(df.columns)

    from app.llm_provider import get_llm
    llm = get_llm()

    llm_prompt = f"""You are a data transformation assistant. The user wants to modify a CSV dataset.

Current columns: {columns}

User instruction: "{prompt}"

Respond with exactly one JSON object describing the transformation. No extra text, no markdown.

Supported actions:
- {{"action": "rename", "old_name": "<exact column name from the list>", "new_name": "<new name>"}}
- {{"action": "drop", "column": "<exact column name from the list>"}}
- {{"action": "convert_date", "column": "<exact column name from the list>"}}
- {{"action": "fillna", "column": "<exact column name from the list>", "value": "<fill value>"}}
- {{"action": "unsupported", "reason": "<brief explanation in the same language as the instruction>"}}

JSON:"""

    raw = llm.invoke(llm_prompt).strip()
    raw = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.IGNORECASE).strip()

    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        raise ValidationError("Could not interpret the instruction. Please rephrase and try again.") from None

    try:
        action = json.loads(match.group())
    except json.JSONDecodeError:
        raise ValidationError("Could not interpret the instruction. Please rephrase and try again.") from None

    action_type = action.get("action")

    if action_type == "rename":
        old_name = action.get("old_name", "")
        new_name = action.get("new_name", "")
        matching = [c for c in df.columns if c.lower() == old_name.lower()]
        if matching:
            df = df.rename(columns={matching[0]: new_name})

    elif action_type == "drop":
        col_name = action.get("column", "")
        matching = [c for c in df.columns if c.lower() == col_name.lower()]
        if matching:
            df = df.drop(columns=matching)

    elif action_type == "convert_date":
        col_name = action.get("column", "")
        matching = [c for c in df.columns if c.lower() == col_name.lower()]
        if matching:
            try:
                df[matching[0]] = pd.to_datetime(df[matching[0]], errors="coerce")
            except Exception:
                pass

    elif action_type == "fillna":
        col_name = action.get("column", "")
        fill_val = action.get("value", "")
        matching = [c for c in df.columns if c.lower() == col_name.lower()]
        if matching:
            try:
                df[matching[0]] = df[matching[0]].fillna(fill_val)
            except Exception:
                pass

    elif action_type == "unsupported":
        raise ValidationError(action.get("reason", "Unsupported operation."))

    # Update session
    session["df"] = df
    session["columns_info"] = _analyze_dataframe(df)
    session["preview_rows"] = df.head(10).fillna("").to_dict(orient="records")
    set_session(session_id, session)
    logger.info("Correction applied | session=%s | action=%s", session_id, action_type)

    return _build_response(session)


# ---------------------------------------------------------------------------
# Persist CSV to SQLite for querying
# ---------------------------------------------------------------------------

def rename_column(session_id: str, old_name: str, new_name: str) -> dict:
    session = get_session(session_id)
    if session is None:
        raise ValidationError(f"Session '{session_id}' not found.")
    if session["source_type"] not in ("csv", "xlsx"):
        raise ValidationError("Column rename is only supported for CSV and Excel sources.")

    df: pd.DataFrame = session["df"]
    matching = [c for c in df.columns if c == old_name]
    if not matching:
        raise ValidationError(f"Column '{old_name}' not found.")
    df = df.rename(columns={old_name: new_name})

    session["df"] = df
    session["columns_info"] = _analyze_dataframe(df)
    session["preview_rows"] = df.head(10).fillna("").to_dict(orient="records")
    set_session(session_id, session)
    logger.info("Column renamed | session=%s | %s -> %s", session_id, old_name, new_name)
    return _build_response(session)


def drop_column(session_id: str, column_name: str) -> dict:
    session = get_session(session_id)
    if session is None:
        raise ValidationError(f"Session '{session_id}' not found.")
    if session["source_type"] not in ("csv", "xlsx"):
        raise ValidationError("Column drop is only supported for CSV and Excel sources.")

    df: pd.DataFrame = session["df"]
    matching = [c for c in df.columns if c == column_name]
    if not matching:
        raise ValidationError(f"Column '{column_name}' not found.")
    df = df.drop(columns=matching)

    session["df"] = df
    session["columns_info"] = _analyze_dataframe(df)
    session["preview_rows"] = df.head(10).fillna("").to_dict(orient="records")
    set_session(session_id, session)
    logger.info("Column dropped | session=%s | col=%s", session_id, column_name)
    return _build_response(session)


def persist_csv_session(session_id: str) -> str:
    """Make sure the CSV/Excel data is in a temporary SQLite file and return the database URL."""
    session = get_session(session_id)
    if session is None:
        raise ValidationError(f"Session '{session_id}' not found.")

    table_name: str = session["table_name"]
    tmp_path = Path(gettempdir()) / f"datagentra_{session_id}.db"
    db_url = f"sqlite:///{tmp_path}"

    # One writer per session: callers can be in different threads.
    with session.setdefault("persist_lock", threading.Lock()):
        df: pd.DataFrame = session["df"]
        # Changes assign a new DataFrame (never edit it in place), so identity tells if the file is current.
        if session.get("persisted_df") is df and tmp_path.exists():
            return db_url

        session.pop("persisted_df", None)
        engine = create_engine(db_url)
        try:
            with engine.begin() as conn:
                # pysqlite opens no transaction before DROP/CREATE: without this, readers see a half-built table.
                conn.exec_driver_sql("BEGIN")
                df.to_sql(table_name, conn, if_exists="replace", index=False)
        finally:
            engine.dispose()

        session["db_path"] = str(tmp_path)
        session["tables"] = [table_name]
        session["persisted_df"] = df

    return db_url


def get_engine_for_session(session_id: str):
    """Return a SQLAlchemy engine for the given session (CSV or SQLite)."""
    from app.database import _make_readonly_engine

    session = get_session(session_id)
    if session is None:
        return None

    if session["source_type"] in ("csv", "xlsx"):
        db_url = persist_csv_session(session_id)
        if db_url.startswith("sqlite:///"):
            db_path = db_url.replace("sqlite:///", "")
            return _make_readonly_engine(f"sqlite:///{db_path}")
    elif session["source_type"] == "sqlite":
        db_path = session.get("db_path")
        if db_path:
            return _make_readonly_engine(f"sqlite:///{db_path}")

    return None
