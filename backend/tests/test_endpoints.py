"""Integration tests for FastAPI endpoints."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sqlite3
import struct
import threading
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from datetime import time as clock_time
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import xlrd
from fastapi import Request
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import create_engine, text

from tests.test_data_loader import REJECTED_CORRECTIONS, REJECTED_DATES


def _make_test_engine():
    from sqlalchemy.pool import StaticPool
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.connect() as conn:
        conn.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, price REAL)"))
        conn.execute(text("INSERT INTO products VALUES (1,'Prod A',10.0),(2,'Prod B',20.0)"))
        conn.commit()
    return engine


def _register_test_connection(monkeypatch, engine, conn_id, db_type, name=""):
    from app import database

    monkeypatch.setattr(database, "_external_connections", {})
    port = 3306 if db_type == "mysql" else 5432
    with monkeypatch.context() as register:
        register.setattr(database, "_make_readonly_engine", lambda url: engine)
        database.register_external_connection(
            conn_id, db_type, "catalog.test", port, "products", "test_user", "test_password", name
        )


def _make_mock_llm(responses: list[str]):
    mock = MagicMock()
    mock.provider_name = "mock"
    mock.model = "mock-model"
    mock.invoke.side_effect = responses + [responses[-1]] * 20
    return mock


@pytest.fixture(scope="module")
def test_engine():
    return _make_test_engine()


@pytest.fixture
def client(test_engine):
    from app.main import app
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------

def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# /api/ask
# ---------------------------------------------------------------------------

_PLAN_DEFAULT = (
    '{"intent": "exploration", "row_limit": 10, "needs_chart": true, '
    '"chart_hint": "bar", "user_wants_extensive": false, "reasoning": "test"}'
)


@pytest.fixture
def ask_model(monkeypatch, test_engine):
    from app import agent, llm_provider, main

    llm = _make_mock_llm([_PLAN_DEFAULT, "SELECT name FROM products ORDER BY id", "Summary.", "table"])
    llm.stream.return_value = ["Summary."]
    monkeypatch.setattr(main.limiter, "enabled", False)
    monkeypatch.setattr(main, "_active_source", {"id": "sqlite_default", "type": "sqlite"})
    for module in (agent, main):
        monkeypatch.setattr(module, "readonly_engine", test_engine)
    # run_pipeline imports get_llm from llm_provider when it is called.
    llm.factory = MagicMock(return_value=llm)
    for module in (agent, llm_provider, main):
        monkeypatch.setattr(module, "get_llm", llm.factory)
    return llm


def _single_query_answer(prompt):
    if "planning brain" in prompt:
        return _PLAN_DEFAULT
    if "database schema" in prompt:
        return "SELECT name, price FROM products ORDER BY id"
    if "visualization engineer" in prompt:
        return "bar\nPrices By Product\nname\nprice"
    assert "senior data analyst" in prompt
    return "Two products."


@pytest.mark.parametrize("empty", [False, True])
async def test_serial_model_receives_summary_first(ask_model, empty):
    from app import main

    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
    model = threading.Lock()
    requests = []

    def stream(prompt):
        # Simulate preparing the request. The other worker can serve any
        # chart already queued before this preparation finishes.
        ready = threading.Event()
        loop.call_soon_threadsafe(loop.run_in_executor, None, ready.set)
        assert ready.wait(timeout=2)
        with model:
            requests.append("summary")
            if not empty:
                yield _single_query_answer(prompt)

    def respond(prompt):
        with model:
            if "visualization engineer" in prompt:
                requests.append("chart")
            return _single_query_answer(prompt)

    ask_model.stream.side_effect = stream
    ask_model.invoke.side_effect = respond
    response = await main.ask_stream(
        request=Request({"type": "http"}), req=main.AskRequest(question="Show prices")
    )
    async with asyncio.timeout(3):
        events = [json.loads(line)["event"] async for line in response.body_iterator]
    assert requests == ["summary", "chart"]
    chunks = [] if empty else ["summary_chunk"]
    assert events == ["plan", "sql", "data", *chunks, "chart", "done"]


async def test_chart_is_requested_while_summary_model_thinks(ask_model):
    from app import main

    chart_requested = threading.Event()

    def stream(prompt):
        yield ""
        assert chart_requested.wait(timeout=2)
        yield _single_query_answer(prompt)

    def respond(prompt):
        if "visualization engineer" in prompt:
            chart_requested.set()
        return _single_query_answer(prompt)

    ask_model.stream.side_effect = stream
    ask_model.invoke.side_effect = respond
    response = await main.ask_stream(
        request=Request({"type": "http"}), req=main.AskRequest(question="Show prices")
    )
    events = [json.loads(line) async for line in response.body_iterator]
    assert events[-1]["event"] == "done"
    assert events[-1]["chart_type"] == "bar"
    assert [e["chunk"] for e in events if e["event"] == "summary_chunk"] == ["Two products."]


async def test_table_does_not_wait_for_summary(ask_model):
    from app import main

    table_sent = threading.Event()

    def stream(prompt):
        assert table_sent.wait(timeout=2)
        yield _single_query_answer(prompt)

    def respond(prompt):
        if "planning brain" in prompt:
            return '{"needs_chart": false}'
        assert "visualization engineer" not in prompt
        return _single_query_answer(prompt)

    ask_model.stream.side_effect = stream
    ask_model.invoke.side_effect = respond
    response = await main.ask_stream(
        request=Request({"type": "http"}), req=main.AskRequest(question="Show prices")
    )
    events = []
    async for line in response.body_iterator:
        event = json.loads(line)
        events.append(event["event"])
        if event["event"] == "chart":
            assert event["chart_type"] == "table"
            table_sent.set()
    assert events == ["plan", "sql", "data", "chart", "summary_chunk", "done"]


@pytest.mark.parametrize("slow", ["summary", "chart"])
async def test_stream_emits_chart_when_ready(ask_model, slow):
    from app import conversations, main

    first_chunk = threading.Event()
    release = threading.Event()

    def stream(prompt):
        yield "<think>Checking</think>Two "
        first_chunk.set()
        if slow == "summary":
            assert release.wait(timeout=2)
        yield "products."

    def respond(prompt):
        if "visualization engineer" in prompt:
            assert first_chunk.wait(timeout=2)
            if slow == "chart":
                assert release.wait(timeout=2)
        return _single_query_answer(prompt)

    ask_model.invoke.side_effect = respond
    ask_model.stream.side_effect = stream
    # TestClient buffers the response, so consume the route's events as they arrive.
    response = await main.ask_stream(
        request=Request({"type": "http"}), req=main.AskRequest(question="Show prices")
    )
    events = []
    async for line in response.body_iterator:
        event = json.loads(line)
        events.append(event)
        if (slow == "summary" and event["event"] == "chart") or (
            slow == "chart" and event.get("chunk") == "products."
        ):
            release.set()

    tail = ["chart", "summary_chunk"] if slow == "summary" else ["summary_chunk", "chart"]
    assert [e["event"] for e in events] == ["plan", "sql", "data", "summary_chunk", *tail, "done"]
    chart = next(e for e in events if e["event"] == "chart")
    done = events[-1]
    assert done["summary"] == "Two products."
    assert done["chart_type"] == "bar"
    stored = conversations.get_conversation(done["conversation_id"])["messages"][-1]["response"]
    assert stored["summary"] == done["summary"]
    for key in ("chart_type", "chart_config", "chart_title"):
        assert chart[key] == done[key] == stored[key]


@pytest.mark.parametrize("failure", ["chart", "summary_before", "summary_after"])
async def test_stream_failure_stops_other_call_and_leaves_no_tasks(ask_model, failure):
    from app import conversations, main

    blocked = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    chart_started = threading.Event()
    chart_finished = threading.Event()
    consumed: list[str] = []

    def stream(prompt):
        try:
            if failure == "chart":
                consumed.append("first")
                yield "first"
                blocked.set()
                assert release.wait(timeout=5)
                consumed.append("second")
                yield "second"
                consumed.append("third")
                yield "third"
                consumed.append("fourth")
                yield "fourth"
            elif failure == "summary_before":
                raise RuntimeError("summary failed")
            else:
                consumed.append("first")
                yield "first"
                assert chart_started.wait(timeout=2)
                raise RuntimeError("summary failed")
        finally:
            closed.set()

    def respond(prompt):
        if "visualization engineer" in prompt:
            if failure == "chart":
                assert blocked.wait(timeout=2)
                chart_started.set()
                raise RuntimeError("chart failed")
            chart_started.set()
            assert release.wait(timeout=5)
            result = _single_query_answer(prompt)
            chart_finished.set()
            return result
        return _single_query_answer(prompt)

    ask_model.stream.side_effect = stream
    ask_model.invoke.side_effect = respond
    baseline_tasks = asyncio.all_tasks()
    try:
        response = await main.ask_stream(
            request=Request({"type": "http"}), req=main.AskRequest(question="Show prices")
        )
        async with asyncio.timeout(3):
            events = [json.loads(line) async for line in response.body_iterator]
        assert [event["event"] for event in events[:3]] == ["plan", "sql", "data"]
        assert [event["event"] for event in events].count("error") == 1
        detail = "chart failed" if failure == "chart" else "summary failed"
        assert events[-1] == {"event": "error", "detail": detail}
        assert asyncio.all_tasks() == baseline_tasks
        assert conversations.list_conversations() == []
        if failure == "chart":
            assert consumed == ["first"]
    finally:
        release.set()
        if failure == "chart":
            assert closed.wait(timeout=2)
        elif failure == "summary_after":
            assert chart_finished.wait(timeout=2)
    if failure == "chart":
        assert consumed == ["first", "second"]


@pytest.mark.parametrize("path, use_stream", [
    ("/api/ask", False), ("/api/ask/stream", True), ("/api/ask/stream", False),
])
@pytest.mark.parametrize("failure", [None, "chart", "summary"])
def test_single_query_result_and_errors(client, ask_model, path, use_stream, failure):
    from app import conversations

    def respond(prompt):
        if (failure == "chart" and "visualization engineer" in prompt) or (
            failure == "summary" and "senior data analyst" in prompt
        ):
            raise RuntimeError(f"{failure} failed")
        return _single_query_answer(prompt)

    ask_model.invoke.side_effect = respond
    if use_stream:
        ask_model.stream.side_effect = lambda prompt: iter([respond(prompt)])
    else:
        del ask_model.stream
    response = client.post(path, json={"question": "Show prices"})
    if path.endswith("/stream"):
        events = [json.loads(line) for line in response.iter_lines()]
        kinds = [e["event"] for e in events]
        assert kinds[:3] == ["plan", "sql", "data"]
        if failure:
            assert kinds[3:-1] in ([], ["chart" if failure == "summary" else "summary_chunk"])
            assert events[-1] == {"event": "error", "detail": f"{failure} failed"}
        else:
            assert sorted(kinds[3:-1]) == ["chart", "summary_chunk"]
            assert kinds[-1] == "done"
        result = events[-1]
    else:
        result = response.json()
        if failure:
            assert response.status_code == 422
            assert result["detail"] == f"{failure} failed"
        else:
            assert response.status_code == 200
    if failure:
        assert conversations.list_conversations() == []
    else:
        assert result["summary"] == "Two products."
        assert result["chart_type"] == "bar"
        assert len(conversations.get_conversation(result["conversation_id"])["messages"]) == 2


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
@pytest.mark.parametrize("continue_conversation", [False, True])
@pytest.mark.parametrize("sends_session_id", [False, True])
def test_ask_rejects_unavailable_source(
    client, ask_model, monkeypatch, path, continue_conversation, sends_session_id
):
    import json

    from app import main

    payload = {"question": "List products"}
    if sends_session_id:
        payload["session_id"] = "unavailable-source"
    else:
        main._active_source.update(id="unavailable-source", type="postgres")
    if continue_conversation:
        conversation_id = client.post("/api/conversations").json()["id"]
        payload["conversation_id"] = conversation_id
        conversation_path = f"/api/conversations/{conversation_id}"
        previous_conversation = client.get(conversation_path).json()
    previous_conversations = client.get("/api/conversations").json()
    # The lost source must be reported even when the history cannot be read.
    history = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))
    monkeypatch.setattr(main.conv, "get_recent_history", history)

    response = client.post(path, json=payload)

    detail = "This data source is no longer available. Upload it again or reconnect it."
    if path == "/api/ask":
        assert response.status_code == 404, response.text
        assert response.json() == {"detail": detail}
    else:
        assert response.status_code == 200, response.text
        assert [json.loads(line) for line in response.text.splitlines()] == [
            {"event": "error", "code": "source_unavailable", "detail": detail},
        ]
    history.assert_not_called()
    ask_model.factory.assert_not_called()
    ask_model.invoke.assert_not_called()
    ask_model.stream.assert_not_called()
    assert client.get("/api/conversations").json() == previous_conversations
    if continue_conversation:
        assert client.get(conversation_path).json() == previous_conversation


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
@pytest.mark.parametrize("source", ["sqlite_default", "postgres_ab12cd34", "mysql_ab12cd34", None, "csv", "xlsx", "db"])
def test_ask_queries_selected_source(client, ask_model, monkeypatch, tmp_path, path, source):
    import json

    from app import data_loader, database, main

    monkeypatch.setattr(data_loader, "_sessions", {})
    session_id = source
    if source in ("csv", "xlsx", "db"):
        content = b"id,name\n1,Uploaded product\n2,Uploaded product\n"
        if source == "xlsx":
            workbook = io.BytesIO()
            pd.read_csv(io.BytesIO(content)).to_excel(workbook, sheet_name="products", index=False)
            content = workbook.getvalue()
        elif source == "db":
            db_path = tmp_path / "upload.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO products VALUES (1,'Uploaded product'),(2,'Uploaded product')")
            conn.commit()
            conn.close()
            content = db_path.read_bytes()
        upload = client.post("/api/upload", files={"file": (f"products.{source}", content)})
        assert upload.status_code == 200, upload.text
        session_id = upload.json()["session_id"]

    external_engine = _make_test_engine()
    with external_engine.begin() as conn:
        conn.execute(text("UPDATE products SET name = 'External product'"))
    external_id = "postgres_ab12cd34"
    db_type = "postgres"
    external_name = "Product catalog" if source is not None else ""
    if source == "mysql_ab12cd34":
        external_id, db_type = source, "mysql"
        external_name = "mysql://test_user:test_password@catalog.test:3306/products?user=test_user&password=test_password"
    _register_test_connection(monkeypatch, external_engine, external_id, db_type, external_name)
    # An explicit default must win over an active external source. When omitted,
    # keep the existing convention of using the active source.
    if source != external_id:
        monkeypatch.setattr(main, "_active_source", {"id": external_id, "type": "postgres"})

    payload = {"question": "List products"}
    if session_id is not None:
        payload["session_id"] = session_id
    response = client.post(path, json=payload)

    assert response.status_code == 200, response.text
    if path == "/api/ask":
        result = response.json()
    else:
        result = json.loads(response.text.splitlines()[-1])
        assert result["event"] == "done", response.text
        ask_model.stream.assert_called_once()
    expected_source = session_id or external_id
    expected_name = {
        "sqlite_default": "E-commerce",
        "postgres_ab12cd34": "Product catalog",
        "mysql_ab12cd34": "mysql://catalog.test:3306/products",
        None: "postgres://catalog.test:5432/products",
        "csv": "products.csv",
        "xlsx": "products.xlsx",
        "db": "products.db",
    }[source]
    assert result["source"] == expected_source
    assert result["source_name"] == expected_name
    expected_rows = {
        "sqlite_default": [["Prod A"], ["Prod B"]],
        "csv": [["Uploaded product"]] * 2,
        "xlsx": [["Uploaded product"]] * 2,
        "db": [["Uploaded product"]] * 2,
    }.get(source, [["External product"]] * 2)
    assert result["rows"] == expected_rows

    if source in ("csv", "xlsx", "db"):
        data_loader.delete_session(session_id)
    database.remove_external_connection(external_id)
    conversation = client.get(f"/api/conversations/{result['conversation_id']}")
    assert conversation.status_code == 200, conversation.text
    stored = conversation.json()["messages"][-1]["response"]
    assert stored["source"] == expected_source
    assert stored["source_name"] == expected_name


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
@pytest.mark.parametrize("name", [
    pytest.param("postgres://user:ab/cd@host/db", id="slash-in-password"),
    pytest.param("postgres://user:ab#cd@host/db", id="hash-in-password"),
    pytest.param("postgres://user:ab?cd@host/db", id="question-mark-in-password"),
    pytest.param("jdbc:postgresql://user:pw@host/db", id="jdbc-prefix"),
    pytest.param("Prod postgres://user:pw@host/db", id="label-prefix"),
    pytest.param("user:pw@host/db", id="scheme-less"),
    pytest.param("user@host/db", id="username-only"),
    pytest.param("host=h user=u password=p", id="keyword-dsn"),
    pytest.param("Prod postgres://host/db?USER=u&PaSsWoRd =p", id="prefixed-query-credentials"),
])
def test_ask_uses_safe_source_name_for_pasted_credentials(client, ask_model, monkeypatch, test_engine, path, name):
    import json

    source = "postgres_ab12cd34"
    _register_test_connection(monkeypatch, test_engine, source, "postgres", name)

    response = client.post(path, json={"question": "List products", "session_id": source})

    assert response.status_code == 200, response.text
    result = json.loads(response.text.splitlines()[-1])
    if path == "/api/ask/stream":
        assert result["event"] == "done", response.text
        ask_model.stream.assert_called_once()
    assert result["source"] == source
    assert result["source_name"] == "postgres://catalog.test:5432/products"

    conversation = client.get(f"/api/conversations/{result['conversation_id']}")
    assert conversation.status_code == 200, conversation.text
    stored = conversation.json()["messages"][-1]["response"]
    assert stored["source"] == source
    assert stored["source_name"] == "postgres://catalog.test:5432/products"


@pytest.mark.parametrize("name", [
    "user=u", "username=u", "user id=u", "uid=u", "password=p", "passwd=p", "pwd=p",
    "Server=h;Uid=u;Pwd=p",
    "Prod (user: admin, password: s3cret)",
    "user: admin password: s3cret",
    "admin:s3cret",
    "root:s3cret",
    "PGUSER=admin PGPASSWORD=s3cret",
    "PGPASSWORD=s3cret psql -h db",
    "host=h DB_USER=u DB_PASSWORD=p",
    "mysql -u admin -ps3cret",
    "user@host:5432",
    "Prod admin:s3cret@host",
    "PGUSER=admin",
    "admin: s3cret@db",
    "admin/s3cret@db",
    "Prod admin:s3cret",
    "Prod (admin:s3cret)",
    "administrator:s3cret",
    "sa:s3cret",
    "postgres:s3cret",
    "mysql:s3cret",
    "mariadb:s3cret",
    "mariadb -u admin -ps3cret",
    "mysqldump -u admin -ps3cret",
    "root: s3cret",
    "Prod (readonly:s3cret)",
    "mysql -u admin --password s3cret",
    '{"user": "admin", "password": "s3cret"}',
    "usuario: admin contraseña: s3cret",
    "bob:s3cret @ db",
    "bob:s3cret@ db",
    "bob:@s3cret@db",
    "bob:s3cret @ host",
    "bob:s3cret@ host",
    "bob:@s3cret@host",
    "DBPASSWORD=s3cret",
    "MYSQLPASSWORD=s3cret",
    "dbPassword: s3cret",
    "passwd: s3cret",
    "Prod (user: admin, pwd: s3cret)",
    "passwd=s3cret",
    "pwd =s3cret",
    "user_id=u",
    "user id=u",
    "uid=u",
    "username=u",
    "root:5432abc",
    "root:54321",
    "root:33060",
    "admin:ventas",
    "mysql -u admin -psecret",
    "mysql -ps3cret",
    "bob:@clave@db",
    "bob@host/ventas",
    "user =u",
    "postgres:!violeta",
    "mariadb:violeta!",
    "mysql:abc1",
    "sa:123456",
    "postgres:abc123//end",
    "sa:123",
    "mysql:violeta-azul",
    "mysql --user admin -pvioleta",
    "mysql -pvioleta -u admin",
    "mysql -h db -pvioleta",
    "mariadb -pvioleta",
    "mysqldump -pvioleta db",
    "mysql -pprod2024",
    "mysql -preciosa",
    "mysql -u admin -prod",
    "mariadb -h db -pre",
    "mysql -P3307 -pruebas",
    "mysql --user admin -produccion",
    "mysql --host=db -producción",
    "mysql --port 3307 -production",
    "mysql -prod -u admin",
    "Prod (readonly:azul-2024)",
    "root: azul-2024",
    "bob:violeta @ db",
    "bob:violeta@ db",
    "bob: violeta@db",
    "Bob:s3cret @ db",
    "Bob:violeta! @ db",
    "Bob:@violeta @ db",
    "admin: s3cret",
    "administrator: s3cret",
    "sa: s3cret",
    "postgres: s3cret",
    "mysql: s3cret",
    "mariadb: s3cret",
    "contraseña: violeta",
    "sa:2024#Segura",
    "postgres:2024?Azul",
    "mysql:12345#abc",
    "mysql:2024/ab#cd",
    "sa:5432#Segura",
    "postgres:2024?ssl=true",
    "Bob:violeta @ db",
    "Postgres:violeta @ db",
    "MySQL:violeta @ db",
    "contacto:@violeta @ db",
    "mysql --password -Secreta9",
    "psql --password --s3cret",
    "psql --password -hunter",
    "mysql --password --hostil9",
    "Clave de contraseña: violeta",
    "Base de contraseña: s3cret",
    "root: 2024-azul",
    "Prod (readonly:2024-azul)",
    "Prod (readonly:mi-clave-secreta-7)",
    "mysql -D ventas -prod",
    "mysql --database=ventas -prod",
    "mysql -S /tmp/m.sock -prod",
    "mysql -prod ventas",
    "Bob:abc1 @ db",
    "Bob:a_b @ db",
    "ñandu:violeta @ db",
    "Prod (readonly:2024-azul1)",
    "Sede contraseña: violeta",
    "root: 2024-Q1secreta",
    "root: 1234-Q1",
    "root: 2024-Q9",
    "postgres:5432?ssl=Secreta9",
    "Micontacto:violeta @ db",
    "Base de la contraseña: violeta",
    "bob.perez:violeta @ db",
    "bob-perez:violeta @ db",
    "mysql --password -123456",
    "MySQL -h db -pvioleta",
    "root: H3-2024",
    "MySQL -h db -prod",
    "MariaDB -D ventas -pre",
    "MySQL -prod ventas",
    "MySQLdump -prod ventas",
    "MySQL -uadmin -prod",
    "MySQL -v -prod",
    "MySQL --host=db -prod",
    "soporte:violeta @ db",
    "equipo:violeta@ db",
    "entorno:violeta @ db",
    "mi-entorno:violeta @ db",
    "mi.Equipo:violeta @ db",
    "MiSoporte:violeta @ db",
    "mysql --password --ssl-clave-secreta",
    "root: 2024-Q4]secreta",
    "readonly:eu-west-1a]secreta",
    "Intercambio de contraseña: violeta",
    "Recambio de contraseña: violeta",
    "Subreglas de contraseña: violeta",
    "Intercambio de la contraseña: violeta",
    "Geopolítica de contraseña: violeta",
    "bob:db-secreta-99",
    "root: db-clave-99",
    "bob:srv-azul-123.abc",
    "root: eu-west-1/Secreta9",
    "bob:us-east-1/Secreta9",
    "servidor:db-secreta-99",
    "MiServidor:db-prod-01",
    "mi-Servidor:db-prod-01",
    "mi.Servidor:db-prod-01",
    "cliente:eu-west-1/Secreta9",
    "MiCliente:eu-west-1/ventas",
    "mi-Cliente:eu-west-1/ventas",
    "mi.Cliente:eu-west-1/ventas",
    "mysql -hdb -prod",
    "mysql -Dventas -prod",
    "mysql -S/tmp/m.sock -prod",
    "mysql -vv -prod",
    "MySQL -prod Ventas",
    "mi.Soporte:violeta @ db",
    "mi-Entorno:violeta @ db",
    "mi-Equipo:violeta @ db",
    "Miestado:violeta @ db",
    "MiEquipo:violeta @ db",
    "MiEntorno:violeta @ db",
    "bob:clave-99",
    "Servidor:clave-99",
    "Servidor:db-1234",
    "Servidor:db-prod-1",
    "cluster:us-east-2/Secreta9",
    "server:db-secreta-99",
    "MiCluster:db-prod-01",
    "mysql --password --ssl-secreta",
    "bob:eu-west-1secreta",
    "root: 16-alpine3secreta",
    "root: Q1-1234",
    "root: Q9-2024",
    "root: 2024-H3",
    "mysql --password --ssl-123456",
    "MiPolítica de contraseña: violeta",
    "miPolitica de contraseña: violeta",
    "MiCambio de la contraseña: violeta",
    "MiCambio de contraseña: violeta",
    "MiReglas de contraseña: violeta",
])
def test_source_name_hides_credentials(monkeypatch, test_engine, name):
    from app.agent import resolve_source_name

    _register_test_connection(monkeypatch, test_engine, "postgres_ab12cd34", "postgres", name)

    assert resolve_source_name("postgres_ab12cd34") == "postgres://catalog.test:5432/products"


@pytest.mark.parametrize(("name", "shown"), [
    ("Sales@EU", "Sales@EU"),
    ("analytics@prod", "analytics@prod"),
    ("Ventas: equipo @ norte", "Ventas: equipo @ norte"),
    ("Sales: EU @ HQ", "Sales: EU @ HQ"),
    ("mysql -h db -P3306", "mysql -h db -P3306"),
    ("localhost:5432", "localhost:5432"),
    ("db.internal:5432/ventas", "db.internal:5432/ventas"),
    ("Ventas:2024", "Ventas:2024"),
    ("Sales:EU", "Sales:EU"),
    ("jdbc:postgresql://host:5432/db", "jdbc:postgresql://host:5432/db"),
    ("jdbc:mysql://host/db", "jdbc:mysql://host/db"),
    ("postgres:5432", "postgres:5432"),
    ("mysql:3306/ventas", "mysql:3306/ventas"),
    ("mysql/ventas", "mysql/ventas"),
    ("sysadmin:EU", "sysadmin:EU"),
    ("Liquid: ventas", "Liquid: ventas"),
    ("Druid: métricas", "Druid: métricas"),
    ("GUID: clientes", "GUID: clientes"),
    ("GUID=clientes", "GUID=clientes"),
    ("Ventas por user: norte", "Ventas por user: norte"),
    ("postgres://host/db?token=abc", "postgres://host/db"),
    ("postgres://host/db#token=abc", "postgres://host/db"),
    ("postgres:5433", "postgres:5433"),
    ("mysql:3307/ventas", "mysql:3307/ventas"),
    ("SA:ventas", "SA:ventas"),
    ("MySQL:producción", "MySQL:producción"),
    ("Postgres:analytics", "Postgres:analytics"),
    ("postgres:16", "postgres:16"),
    ("mysql:8.0", "mysql:8.0"),
    ("mariadb:11", "mariadb:11"),
    ("postgres:6543", "postgres:6543"),
    ("MySQL ventas -prod", "MySQL ventas -prod"),
    ("mariadb -pruebas", "mariadb -pruebas"),
    ("MySQL -produccion", "MySQL -produccion"),
    ("mysql ventas -pre", "mysql ventas -pre"),
    ("db.admin:EU", "db.admin:EU"),
    ("non-root:ventas", "non-root:ventas"),
    ("db_admin:EU", "db_admin:EU"),
    ("db.root: tienda1", "db.root: tienda1"),
    ("non-root: tienda1", "non-root: tienda1"),
    ("sysadmin: tienda1", "sysadmin: tienda1"),
    ("Ventas: tienda1", "Ventas: tienda1"),
    ("Ventas:Q3", "Ventas:Q3"),
    ("Ventas:abcdefg", "Ventas:abcdefg"),
    ("db:5432?ssl=true", "db:5432?ssl=true"),
    ("db:5432#replica", "db:5432#replica"),
    ("db:1433;database=x", "db:1433;database=x"),
    ("mysql-prod2", "mysql-prod2"),
    ("mysql -u admin ventas-prod", "mysql -u admin ventas-prod"),
    ("Demomysql -p2", "Demomysql -p2"),
    ("psql -h db -p5432", "psql -h db -p5432"),
    ("Ventas: @norte", "Ventas: @norte"),
    ("Ventas /norte@hq", "Ventas /norte@hq"),
    ("Prod (postgres:16, replica)", "Prod (postgres:16, replica)"),
    ("Ventas:2024-Q4", "Ventas:2024-Q4"),
    ("Cliente:eu-west-1", "Cliente:eu-west-1"),
    ("Prod (mysql: 16-alpine)", "Prod (mysql: 16-alpine)"),
    ("Prod (postgres:16-alpine)", "Prod (postgres:16-alpine)"),
    ("root:5432-replica", "root:5432-replica"),
    ("root://catalog.test/db", "root://catalog.test/db"),
    ("admin://catalog.test/db", "admin://catalog.test/db"),
    ("mariadb -production", "mariadb -production"),
    ("MySQL -producción", "MySQL -producción"),
    ("root:5432", "root:5432"),
    ("admin:3306/ventas", "admin:3306/ventas"),
    ("postgres:16.4.1", "postgres:16.4.1"),
    ("Ventas/norte equipo@hq", "Ventas/norte equipo@hq"),
    ("mysql -u admin -P3306", "mysql -u admin -P3306"),
    ("postgres:5432?sslmode=require", "postgres:5432?sslmode=require"),
    ("postgres:5432#replica", "postgres:5432#replica"),
    ("mysql:3306/ventas?ssl=true", "mysql:3306/ventas?ssl=true"),
    ("mysql:3306/ventas#replica", "mysql:3306/ventas#replica"),
    ("postgres:15432", "postgres:15432"),
    ("mysql:3307/ventas.v2", "mysql:3307/ventas.v2"),
    ("mysql:3307/ventas-norte", "mysql:3307/ventas-norte"),
    ("mysql:3307/ventas/norte", "mysql:3307/ventas/norte"),
    ("MySQL ventas -prod (lectura)", "MySQL ventas -prod (lectura)"),
    ("MySQL (Ventas -prod)", "MySQL (Ventas -prod)"),
    ("mysql -h db -p", "mysql -h db -p"),
    ("Contacto:equipo @ soporte", "Contacto:equipo @ soporte"),
    ("Estado:producción@ Norte", "Estado:producción@ Norte"),
    ("mysql --password -P3306", "mysql --password -P3306"),
    ("mariadb --password --host=db", "mariadb --password --host=db"),
    ("Política de contraseña: borrador", "Política de contraseña: borrador"),
    ("Prod //norte@hq", "Prod //norte@hq"),
    ("Prod @/norte@hq", "Prod @/norte@hq"),
    ("Ventas:ABC12", "Ventas:ABC12"),
    ("Ventas (código:ABC12)", "Ventas (código:ABC12)"),
    ("Ventas (código:abcdef)2024", "Ventas (código:abcdef)2024"),
    ("Ventas (código:123456)EU", "Ventas (código:123456)EU"),
    ("Ventas :Q4-2024", "Ventas :Q4-2024"),
    ("Ventas :abc123", "Ventas :abc123"),
    ("Ventas:Q4-2024", "Ventas:Q4-2024"),
    ("Ventas:2024-H1", "Ventas:2024-H1"),
    ("Cluster:us-gov-west-1", "Cluster:us-gov-west-1"),
    ("Imagen:16-alpine", "Imagen:16-alpine"),
    ("Imagen:8.0-debian", "Imagen:8.0-debian"),
    ("contacto:equipo @ soporte", "contacto:equipo @ soporte"),
    ("estado:producción@ Norte", "estado:producción@ Norte"),
    ("Cambio de la contraseña: pendiente", "Cambio de la contraseña: pendiente"),
    ("Politica de contraseña: borrador", "Politica de contraseña: borrador"),
    ("mysql --password -P 3306", "mysql --password -P 3306"),
    ("mysql --password -h db", "mysql --password -h db"),
    ("mysql --password -u admin", "mysql --password -u admin"),
    ("mysql --password --port=3306", "mysql --password --port=3306"),
    ("mysql --password --user admin", "mysql --password --user admin"),
    ("root:3306-replica", "root:3306-replica"),
    ("Cluster:ap-south-1", "Cluster:ap-south-1"),
    ("Cluster:eu-north-1", "Cluster:eu-north-1"),
    ("Cluster:us-east-2", "Cluster:us-east-2"),
    ("Cluster:eu-central-1", "Cluster:eu-central-1"),
    ("Cluster:ap-northeast-1", "Cluster:ap-northeast-1"),
    ("Cluster:ap-southeast-2", "Cluster:ap-southeast-2"),
    ("psql --password -U admin", "psql --password -U admin"),
    ("psql -h db --password -d ventas", "psql -h db --password -d ventas"),
    ("psql --password -p 5432", "psql --password -p 5432"),
    ("psql --password --username admin", "psql --password --username admin"),
    ("psql --password --dbname ventas", "psql --password --dbname ventas"),
    ("mysql --password -D ventas", "mysql --password -D ventas"),
    ("mysql --password --database=ventas", "mysql --password --database=ventas"),
    ("mysql --password --ssl-mode=REQUIRED", "mysql --password --ssl-mode=REQUIRED"),
    ("mysql --password -S /tmp/m.sock", "mysql --password -S /tmp/m.sock"),
    ("mysql --password --protocol=tcp", "mysql --password --protocol=tcp"),
    ("mysql --password --socket=/tmp/m.sock", "mysql --password --socket=/tmp/m.sock"),
    ("MySQL ventas -prod réplica", "MySQL ventas -prod réplica"),
    ("MySQL -prod EU", "MySQL -prod EU"),
    ("MySQL ventas -prod 2", "MySQL ventas -prod 2"),
    ("MySQL -EU -prod", "MySQL -EU -prod"),
    ("postgres:16-bookworm", "postgres:16-bookworm"),
    ("mysql:8.0-oracle", "mysql:8.0-oracle"),
    ("mariadb:11-jammy", "mariadb:11-jammy"),
    ("Imagen:16-bullseye", "Imagen:16-bullseye"),
    ("Imagen:16-alpine-slim", "Imagen:16-alpine-slim"),
    ("Imagen:16-alpine3.19", "Imagen:16-alpine3.19"),
    ("Cluster:cn-northwest-1", "Cluster:cn-northwest-1"),
    ("Cliente:eu-west-1a", "Cliente:eu-west-1a"),
    ("Cliente:eu-west-1/ventas", "Cliente:eu-west-1/ventas"),
    ("[Ventas:2024-Q4]", "[Ventas:2024-Q4]"),
    ("Ventas:2024-Q4.", "Ventas:2024-Q4."),
    ("Ventas:FY2024-Q4", "Ventas:FY2024-Q4"),
    ("Ventas:H1-2024", "Ventas:H1-2024"),
    ("Ventas:2024-Q4 norte", "Ventas:2024-Q4 norte"),
    ("Ventas:2024-Q4, norte", "Ventas:2024-Q4, norte"),
    ("Servidor:db-prod-01", "Servidor:db-prod-01"),
    ("Servidor:db-01.internal", "Servidor:db-01.internal"),
    ("Equipo:ventas @ norte", "Equipo:ventas @ norte"),
    ("Soporte:Guardia @ Madrid", "Soporte:Guardia @ Madrid"),
    ("Entorno:producción@ Norte", "Entorno:producción@ Norte"),
    ("Reglas de contraseña: borrador", "Reglas de contraseña: borrador"),
    ("Cambio de contraseña: pendiente", "Cambio de contraseña: pendiente"),
    ("mysql:3307/ventas?ssl=true", "mysql:3307/ventas?ssl=true"),
    ("postgres:6543?sslmode=require", "postgres:6543?sslmode=require"),
    ("postgres:5432?sslmode=verify-full", "postgres:5432?sslmode=verify-full"),
    ("postgres:5432 réplica", "postgres:5432 réplica"),
    ("Prod (postgres:5432)", "Prod (postgres:5432)"),
    ("postgres:5432, replica", "postgres:5432, replica"),
    ("mysql (ventas -prod) norte", "mysql (ventas -prod) norte"),
    ("Demomysql -h db -prod", "Demomysql -h db -prod"),
    ("mysql ventas-usa -prod", "mysql ventas-usa -prod"),
    ("mysql --password --ssl", "mysql --password --ssl"),
    ("mysql --password --ssl-ca=ca.pem", "mysql --password --ssl-ca=ca.pem"),
    ("[Ventas:2024-Q4].", "[Ventas:2024-Q4]."),
    ("Prod [Ventas:2024-Q4], norte", "Prod [Ventas:2024-Q4], norte"),
    ("Imagen:16-trixie", "Imagen:16-trixie"),
    ("Imagen:16-buster", "Imagen:16-buster"),
    ("Imagen:24-noble", "Imagen:24-noble"),
    ("Imagen:22-focal", "Imagen:22-focal"),
    ("Imagen:8.0-oraclelinux9", "Imagen:8.0-oraclelinux9"),
    ("Servidor:srv-web-02", "Servidor:srv-web-02"),
    ("Cluster:us-east-2/ventas", "Cluster:us-east-2/ventas"),
    ("Región:eu-west-1/ventas", "Región:eu-west-1/ventas"),
    ("Region:eu-west-1/ventas", "Region:eu-west-1/ventas"),
    ("Server:db-prod-01", "Server:db-prod-01"),
    ("Entorno:db-prod-01", "Entorno:db-prod-01"),
    ("Equipo:srv-web-02", "Equipo:srv-web-02"),
    ("Soporte:eu-west-1/ventas", "Soporte:eu-west-1/ventas"),
    ("Servidor:eu-west-1/ventas", "Servidor:eu-west-1/ventas"),
    ("Cliente:db-prod-01", "Cliente:db-prod-01"),
    ("MySQL -prod 2", "MySQL -prod 2"),
    ("Demomysql -prod ventas", "Demomysql -prod ventas"),
    ("mysql --password --ssl-verify-server-cert", "mysql --password --ssl-verify-server-cert"),
    ("mysql --password --ssl-capath=x.pem", "mysql --password --ssl-capath=x.pem"),
    ("mysql --password --ssl-cert=x.pem", "mysql --password --ssl-cert=x.pem"),
    ("mysql --password --ssl-cipher=x.pem", "mysql --password --ssl-cipher=x.pem"),
    ("mysql --password --ssl-key=x.pem", "mysql --password --ssl-key=x.pem"),
    ("mysql --password --ssl-crl=x.pem", "mysql --password --ssl-crl=x.pem"),
    ("mysql --password --ssl-crlpath=x.pem", "mysql --password --ssl-crlpath=x.pem"),
    ("postgres:5433?sslmode=require", "postgres:5433?sslmode=require"),
    ("mysql:3308?ssl=true", "mysql:3308?ssl=true"),
    ("Servidor:srv-web-123", "Servidor:srv-web-123"),
    ("Servidor:db-prod-web-01", "Servidor:db-prod-web-01"),
    ("Servidor:db-01.prod.internal", "Servidor:db-01.prod.internal"),
    ("Servidor:DB-Prod-01", "Servidor:DB-Prod-01"),
    ("Cliente:EU-WEST-1/ventas", "Cliente:EU-WEST-1/ventas"),
    ("Cliente:eu-west-1/ventas.csv", "Cliente:eu-west-1/ventas.csv"),
    ("Cliente:eu-west-1/ventas/norte", "Cliente:eu-west-1/ventas/norte"),
    ("Cliente:eu-west-1/ventas-norte", "Cliente:eu-west-1/ventas-norte"),
    ("Cliente:eu-west-1/", "Cliente:eu-west-1/"),
    ("postgres:5439?sslmode=require", "postgres:5439?sslmode=require"),
    ("mysql:3309?ssl=true", "mysql:3309?ssl=true"),
])
def test_source_name_keeps_names_without_credentials(monkeypatch, test_engine, name, shown):
    from app.agent import resolve_source_name

    _register_test_connection(monkeypatch, test_engine, "postgres_ab12cd34", "postgres", name)

    assert resolve_source_name("postgres_ab12cd34") == shown


@pytest.mark.parametrize("database_name", ["ventas#2", "ventas?2"])
def test_source_name_keeps_whole_default_name(monkeypatch, test_engine, database_name):
    from app import database
    from app.agent import resolve_source_name

    monkeypatch.setattr(database, "_external_connections", {})
    monkeypatch.setattr(database, "_make_readonly_engine", lambda url: test_engine)
    database.register_external_connection(
        "postgres_ab12cd34", "postgres", "db", 5432, database_name, "test_user", "test_password", ""
    )

    assert resolve_source_name("postgres_ab12cd34") == f"postgres://db:5432/{database_name}"


def test_ask_returns_required_fields(test_engine):
    mock_llm = _make_mock_llm([
        _PLAN_DEFAULT,
        "SELECT * FROM products LIMIT 2",
        "Two products found with prices 10 and 20.",
        "bar",
    ])
    from app.main import app
    with patch("app.agent.readonly_engine", test_engine), \
         patch("app.agent.get_llm", return_value=mock_llm), \
         patch("app.agent.get_schema_ddl", return_value="TABLE products (id INT, name TEXT, price REAL)"):
        with TestClient(app) as c:
            resp = c.post("/api/ask", json={"question": "Show me all products"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    for field in ("question", "sql", "columns", "rows", "summary", "chart_type", "plan"):
        assert field in data, f"Missing field: {field}"
    assert data["plan"]["row_limit"] == 10


@pytest.mark.parametrize(("sql", "status", "retries"), [
    ("DROP TABLE products", 403, 0),
    ("NOT VALID SQL $$$$$$$$$", 422, 2),
    ("SELECT FROM products", 422, 2),
])
def test_ask_returns_error_on_pipeline_failure(test_engine, sql, status, retries):
    mock_llm = _make_mock_llm([_PLAN_DEFAULT, sql])
    from app.main import app
    with patch("app.agent.readonly_engine", test_engine), \
         patch("app.agent.get_llm", return_value=mock_llm), \
         patch("app.agent.get_schema_ddl", return_value="TABLE products (id INT)"):
        with TestClient(app) as c:
            resp = c.post("/api/ask", json={"question": "break things"})
    assert resp.status_code == status, resp.text
    # One planning call and one SQL generation precede any repairs.
    assert mock_llm.invoke.call_count == 2 + retries


@pytest.mark.parametrize("answer", [
    "Here is the query: SELECT * FROM products",
    "I cannot produce a query.",
    "I found 3 rows.",
    "No.",
    "I cannot produce a query",
    "I checked the schema.\n\nI cannot produce a query",
    'I can\'t find the table "products".',
    "No results (empty table).",
    "I checked `products`; it has no rows…",
    "I checked... I found nothing.",
    'Explanation:\n```json {"query": "SELECT 1"} ```',
    'Result:\n```text\n{"query": "SELECT 1"}\n```\nThat is all.',
])
def test_ask_repairs_a_model_answer_instead_of_returning_403(test_engine, monkeypatch, answer):
    mock_llm = _make_mock_llm([_PLAN_DEFAULT, answer, "SELECT 42 AS repaired", "Summary.", "none"])
    from app import main

    monkeypatch.setattr(main.limiter, "enabled", False)
    with patch("app.agent.readonly_engine", test_engine), \
         patch("app.agent.get_llm", return_value=mock_llm), \
         patch("app.agent.get_schema_ddl", return_value="TABLE products (id INT)"):
        with TestClient(main.app) as c:
            resp = c.post("/api/ask", json={"question": "Show me all products"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows"] == [[42]]


# ---------------------------------------------------------------------------
# /api/upload
# ---------------------------------------------------------------------------

def test_upload_valid_csv_returns_200(client):
    df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    buf = io.BytesIO()
    df.to_csv(buf, index=False)
    buf.seek(0)
    resp = client.post("/api/upload", files={"file": ("data.csv", buf, "text/csv")})
    assert resp.status_code == 200
    data = resp.json()
    assert data["source_type"] == "csv"
    assert "session_id" in data


@pytest.mark.parametrize(("content", "separator", "mismatched"), [
    (b"Extracto de cuenta\nFecha;Concepto;Importe\n01/01;Pago;-5,50\n", "semicolon", 2),
    (b"Reporte de ventas\nfecha,producto,total\n1,a,2\n", "comma", 2),
    (b'Reporte\r\n"fecha"\t"producto"\r\n\r\n1\t"a\nb"\r\n', "tab", 2),
    (b'""\na,b\nc,d\n', "comma", 2),
    # More lines above, a total below, or rows of another width.
    (b"Extracto\nCuenta 123\nFecha;Concepto;Importe\n01/01;Pago;-5,50\n02/01;Luz;-7,25\n", "semicolon", 3),
    (b"Reporte\nfecha,producto,total\n1,a,2\n2,b,3\nTotal\n", "comma", 3),
    (b"Extracto\nFecha;Concepto;Importe\n01/01;Pago;-5,50;\n", "semicolon", 2),
])
def test_upload_asks_about_a_title_above_a_table(client, content, separator, mismatched):
    from app.data_loader import list_sessions

    before = set(list_sessions())
    files = {"file": ("report.csv", content, "text/csv")}
    response = client.post("/api/upload", files=files)
    assert response.status_code == 422
    assert set(list_sessions()) == before
    assert "title above the table" in response.json()["detail"]
    options = {option["separator"]: option for option in response.json()["options"]}
    assert options[separator]["mismatched_rows"] == mismatched
    assert options[separator]["problem"]
    assert not options["tab" if separator != "tab" else "comma"]["problem"]


def test_upload_resolves_ambiguous_tab_prefix_without_renaming_file(client):
    from app.data_loader import get_session, list_sessions

    files = {"file": ("datos.csv", b"\t\nA\nB\n", "text/csv")}
    before = set(list_sessions())

    response = client.post("/api/upload", files=files)
    assert response.status_code == 422
    assert "separator=tab" in response.json()["detail"]
    assert set(list_sessions()) == before

    for separator, expected in (
        ("tab", [{"Unnamed: 0": "A", "Unnamed: 1": ""}, {"Unnamed: 0": "B", "Unnamed: 1": ""}]),
        ("comma", [{"A": "B"}]),
    ):
        response = client.post("/api/upload", params={"separator": separator}, files=files)
        assert response.status_code == 200
        result = response.json()
        assert result["preview_rows"] == expected
        assert get_session(result["session_id"])["df"].fillna("").to_dict("records") == expected


def test_upload_asks_before_keeping_an_unnamed_tab_header_over_numbers(client):
    from app.data_loader import get_session, list_sessions

    before = set(list_sessions())
    files = {"file": ("data.csv", b"\t\nA\t10\nB\t20\n", "text/csv")}
    response = client.post("/api/upload", files=files)
    assert response.status_code == 422
    assert "separator=tab" in response.json()["detail"]
    assert set(list_sessions()) == before

    response = client.post("/api/upload", params={"separator": "tab"}, files=files)
    assert response.status_code == 200
    result = response.json()
    expected = [{"Unnamed: 0": "A", "Unnamed: 1": 10}, {"Unnamed: 0": "B", "Unnamed: 1": 20}]
    assert result["preview_rows"] == expected
    assert get_session(result["session_id"])["df"].to_dict("records") == expected


def test_upload_rejects_extra_fields_without_creating_a_session(client):
    from app.data_loader import list_sessions

    before = set(list_sessions())
    files = {"file": ("data.csv", b'nombre;"precio, EUR"\nA;1,50;EXTRA\nB;2,75\n', "text/csv")}
    response = client.post("/api/upload", params={"separator": "semicolon"}, files=files)
    assert response.status_code == 422
    assert response.json()["detail"].startswith("CSV row 2 has 3 fields but the header has 2")
    assert set(list_sessions()) == before


def test_upload_asks_with_options_and_loads_nothing(client):
    from app.data_loader import list_sessions

    before = set(list_sessions())
    files = {"file": ("data.csv", b"a,b;c\n1,2;3\n", "text/csv")}
    response = client.post("/api/upload", files=files)
    assert response.status_code == 422
    body = response.json()
    assert body["detail"].startswith("Ambiguous CSV separator.")
    assert [(o["separator"], o["columns"], o["rows"], o["mismatched_rows"]) for o in body["options"]] == [
        ("comma", ["a", "b;c"], [[1, "2;3"]], 0),
        ("semicolon", ["a,b", "c"], [[1.2, 3]], 0),
        ("tab", ["a,b;c"], [["1,2;3"]], 0),
    ]
    assert set(list_sessions()) == before


def test_confirming_a_replacement_leaves_only_the_new_source(client):
    def upload(content, **params):
        response = client.post("/api/upload", params=params, files={"file": ("ventas.csv", content, "text/csv")})
        assert response.status_code == 200
        return response.json()["session_id"]

    def source_ids():
        return [source["id"] for source in client.get("/api/datasource").json()["sources"]]

    old = upload(b"a,b\n1,2\n")
    new = upload(b"a,b;c\n1,2;3\n", separator="semicolon")
    assert {old, new} <= set(source_ids())

    response = client.post("/api/upload/confirm", json={"source_id": new, "replaces": old})
    assert response.status_code == 200
    assert response.json()["active_source"]["id"] == new
    assert new in source_ids() and old not in source_ids()


@pytest.mark.parametrize("replaces", [None, "same", "sqlite_default", "unknown"])
def test_confirm_keeps_the_source_that_is_not_an_older_upload(client, replaces):
    upload = client.post("/api/upload", files={"file": ("ventas.csv", b"a,b\n1,2\n", "text/csv")})
    source_id = upload.json()["session_id"]
    body = {"source_id": source_id, "replaces": source_id if replaces == "same" else replaces}
    assert client.post("/api/upload/confirm", json=body).status_code == 200
    ids = [source["id"] for source in client.get("/api/datasource").json()["sources"]]
    assert source_id in ids and "sqlite_default" in ids


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("extension", ["csv", "xlsx", "db"])
def test_removing_an_upload_forgets_it_and_its_temporary_copy(client, monkeypatch, tmp_path, simple_sqlite_bytes, extension, active):
    from app import data_loader, main

    monkeypatch.setattr(main, "_active_source", {"id": "sqlite_default", "type": "sqlite"})
    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))
    original = tmp_path / f"original.{extension}"
    if extension == "csv":
        original.write_bytes(b"a,b\n1,2\n")
    elif extension == "xlsx":
        pd.DataFrame({"a": [1]}).to_excel(original, index=False)
    else:
        original.write_bytes(simple_sqlite_bytes)
    uploaded = client.post("/api/upload", files={"file": (original.name, original.read_bytes())})
    source_id = uploaded.json()["session_id"]
    assert client.post("/api/upload/confirm", json={"source_id": source_id}).status_code == 200
    # Reading the schema writes the temporary copy of a CSV or Excel file.
    assert client.get("/api/schema").status_code == 200
    copy = tmp_path / f"datagentra_{source_id}.db"
    assert copy.exists()
    if not active:
        client.put("/api/datasource", json={"source_id": "sqlite_default"})

    assert client.delete(f"/api/upload/{source_id}").status_code == 200

    listed = client.get("/api/datasource").json()
    assert source_id not in [source["id"] for source in listed["sources"]]
    assert listed["active"] == {"id": "sqlite_default", "type": "sqlite"}
    assert not copy.exists()
    assert original.exists()
    assert client.delete(f"/api/upload/{source_id}").status_code == 404


@pytest.mark.parametrize("in_use", ["another upload", "a connection"])
def test_removing_an_inactive_upload_keeps_the_selection(client, monkeypatch, test_engine, in_use):
    from app import main

    monkeypatch.setattr(main, "_active_source", {"id": "sqlite_default", "type": "sqlite"})
    removed = client.post("/api/upload", files={"file": ("old.csv", b"a,b\n1,2\n")}).json()["session_id"]
    if in_use == "another upload":
        selected = client.post("/api/upload", files={"file": ("new.csv", b"a,b\n1,2\n")}).json()["session_id"]
        active = {"id": selected, "type": "csv"}
    else:
        selected = "postgres_1234abcd"
        _register_test_connection(monkeypatch, test_engine, selected, "postgres")
        active = {"id": selected, "type": "postgres"}
    assert client.put("/api/datasource", json={"source_id": selected}).status_code == 200

    assert client.delete(f"/api/upload/{removed}").status_code == 200

    assert client.get("/api/datasource").json()["active"] == active


def test_removing_a_wal_upload_while_it_is_read_leaves_no_files(monkeypatch, tmp_path):
    from app import data_loader

    original = tmp_path / "original.db"
    with closing(sqlite3.connect(original)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (a)")
    folder = tmp_path / "uploads"
    folder.mkdir()
    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(folder))
    source_id = data_loader.load_sqlite(original.read_bytes(), "wal.db")["session_id"]

    with data_loader.get_engine_for_session(source_id).connect() as conn:
        conn.execute(text("SELECT a FROM t")).all()
        try:
            data_loader.remove_upload(source_id)
        except PermissionError:
            pytest.skip("Windows does not delete a file that is open")

    assert not list(folder.iterdir())


@pytest.mark.parametrize("removed_while", ["waiting to write the copy", "reading the schema"])
@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream", "/api/schema", "/api/suggest"])
def test_a_csv_removed_while_its_source_is_opened_is_reported_as_unavailable(
    client, ask_model, monkeypatch, tmp_path, path, removed_while,
):
    from app import conversations, data_loader, main

    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(main, "_active_source", {"id": "sqlite_default", "type": "sqlite"})
    source_id = client.post("/api/upload", files={"file": ("ventas.csv", b"a,b\n1,2\n")}).json()["session_id"]
    assert client.put("/api/datasource", json={"source_id": source_id}).status_code == 200

    if removed_while == "waiting to write the copy":
        class RemovedWhileWaiting:
            def __enter__(self):
                data_loader.delete_session(source_id)

            def __exit__(self, *args):
                return None

        data_loader.get_session(source_id)["persist_lock"] = RemovedWhileWaiting()
    else:
        open_upload = data_loader.get_engine_for_session

        def removed_once_open(session_id):
            engine = open_upload(session_id)
            data_loader.remove_upload(session_id)
            return engine

        monkeypatch.setattr(data_loader, "get_engine_for_session", removed_once_open)

    if path.startswith("/api/ask"):
        response = client.post(path, json={"question": "List", "session_id": source_id})
    else:
        response = client.get(path)

    if path == "/api/ask/stream":
        events = [json.loads(line) for line in response.text.splitlines()]
        assert [(event["event"], event.get("code")) for event in events] == [("error", "source_unavailable")]
    else:
        assert response.status_code == 404, response.text
    ask_model.invoke.assert_not_called()
    assert conversations.list_conversations() == []


@pytest.mark.parametrize("source_id", ["unknown", "sqlite_default", "postgres_1234abcd"])
def test_removing_something_that_is_not_an_upload_changes_nothing(client, monkeypatch, source_id):
    from app import database, main

    connection = {"type": "postgres", "name": "produccion", "engine": MagicMock()}
    monkeypatch.setattr(database, "_external_connections", {"postgres_1234abcd": connection})
    active = {"id": source_id, "type": "postgres"}
    monkeypatch.setattr(main, "_active_source", dict(active))

    assert client.delete(f"/api/upload/{source_id}").status_code == 404
    assert main._active_source == active
    assert "postgres_1234abcd" in database._external_connections


def test_an_upload_whose_copy_is_in_use_stays_and_says_so(client, monkeypatch):
    from app import data_loader

    uploaded = client.post("/api/upload", files={"file": ("ventas.csv", b"a,b\n1,2\n")})
    source_id = uploaded.json()["session_id"]

    def locked(*args, **kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(data_loader.Path, "unlink", locked)
    response = client.delete(f"/api/upload/{source_id}")

    assert response.status_code == 409
    assert "try again" in response.json()["detail"]
    assert data_loader.get_session(source_id) is not None


def test_a_query_that_waited_for_a_removed_upload_does_not_write_its_copy_again(monkeypatch, tmp_path):
    from app import data_loader

    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))
    source_id = data_loader.load_csv(b"a,b\n1,2\n", "ventas.csv")["session_id"]

    class RemovedWhileWaiting:
        def __enter__(self):
            data_loader.delete_session(source_id)

        def __exit__(self, *args):
            return None

    data_loader.get_session(source_id)["persist_lock"] = RemovedWhileWaiting()

    with pytest.raises(data_loader.ValidationError, match="not found"):
        data_loader.persist_csv_session(source_id)
    assert not list(tmp_path.glob("datagentra_*"))


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="lists open files through /proc")
def test_querying_an_upload_leaves_its_copy_closed(monkeypatch, tmp_path):
    from app import data_loader

    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))
    source_id = data_loader.load_csv(b"a,b\n1,2\n", "ventas.csv")["session_id"]
    engine = data_loader.get_engine_for_session(source_id)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT a FROM ventas")).scalar() == 1

    # Windows cannot delete a file that a pooled connection keeps open.
    open_files = [os.path.realpath(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")]
    assert str(tmp_path / f"datagentra_{source_id}.db") not in open_files


@pytest.mark.parametrize("multiple", [False, True])
@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
@pytest.mark.parametrize("extension", ["csv", "db"])
def test_a_question_whose_upload_is_removed_says_so_and_leaves_no_copy(
    client, ask_model, monkeypatch, tmp_path, simple_sqlite_bytes, extension, path, multiple,
):
    from app import conversations, data_loader

    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))
    content = b"a,b\n1,2\n" if extension == "csv" else simple_sqlite_bytes
    source_id = client.post("/api/upload", files={"file": (f"ventas.{extension}", content)}).json()["session_id"]

    def answer(prompt):
        if "planning brain" in prompt:
            return json.dumps({"intent": "listing", "needs_multiple_queries": multiple, "first_query_title": "All"})
        # The source is removed while the model writes the query.
        assert data_loader.remove_upload(source_id)
        return "SELECT 1"

    ask_model.invoke.side_effect = answer
    response = client.post(path, json={"question": "List", "session_id": source_id})

    if path == "/api/ask":
        assert response.status_code == 404
        error = response.json()
    else:
        error = json.loads(response.text.splitlines()[-1])
        assert error["code"] == "source_unavailable"
    assert "no longer available" in error["detail"]
    assert ask_model.invoke.call_count == 2  # the model is not asked to fix a query that is not wrong
    assert not list(tmp_path.glob("datagentra_*"))
    assert conversations.list_conversations() == []


@pytest.mark.parametrize("read", ["get_schema_ddl", "get_schema_info"])
def test_reading_the_schema_of_an_upload_removed_meanwhile_leaves_no_copy(monkeypatch, tmp_path, read):
    from app import data_loader, database
    from app.agent import SourceUnavailableError

    # The path goes into a URI, where these characters mean something else.
    folder = tmp_path / "temp #1 %20"
    folder.mkdir()
    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(folder))
    source_id = data_loader.load_csv(b"a,b\n1,2\n", "ventas.csv")["session_id"]
    engine = data_loader.get_engine_for_session(source_id)
    assert "ventas" in getattr(database, read)(engine)
    assert data_loader.remove_upload(source_id)

    with pytest.raises(SourceUnavailableError):
        getattr(database, read)(engine)
    assert not list(folder.iterdir())


def test_upload_asks_when_a_reading_has_an_infinite_number(client):
    response = client.post("/api/upload", files={"file": ("data.csv", b"a,b;c\ninf,1;2\n", "text/csv")})
    assert response.status_code == 422
    comma = next(option for option in response.json()["options"] if option["separator"] == "comma")
    assert comma["rows"] == [["inf", "1;2"]]


@pytest.mark.parametrize(
    ("content", "params", "value"),
    [
        (b"valor\n1\ninf\n", {}, "inf"),
        (b"valor\n1\n-inf\n", {"separator": "comma"}, "-inf"),
        (b"a,b\n" + b"1,2\n" * 20 + b"3,inf\n", {}, "inf"),
    ],
)
def test_upload_keeps_infinite_values_as_text_without_a_broken_source(client, content, params, value):
    from app.data_loader import list_sessions

    before = set(list_sessions())
    response = client.post("/api/upload", params=params, files={"file": ("data.csv", content, "text/csv")})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session_id"] in list_sessions()
    last = body["columns_info"][list(body["columns_info"])[-1]]
    assert last["dtype"] == "VARCHAR"
    assert value in last["top_values"]
    assert set(list_sessions()) - before == {body["session_id"]}


def test_upload_keeps_infinity_in_a_large_mixed_column_as_text(client):
    from app.data_loader import list_sessions

    content = b"a,b\n1,inf\n" + b"1,2\n" * 400_000 + b"1,x\n"
    before = set(list_sessions())
    response = client.post("/api/upload", files={"file": ("data.csv", content, "text/csv")})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["columns_info"]["b"]["dtype"] == "VARCHAR"
    assert body["preview_rows"][0] == {"a": 1, "b": "inf"}
    assert set(list_sessions()) - before == {body["session_id"]}


def test_upload_unclosed_header_quote_with_split_rows_returns_only_detail(client):
    from app.data_loader import list_sessions

    before = set(list_sessions())
    content = b'nombre,"precio\nAna,1;local\nLuis,2;local\n'
    response = client.post("/api/upload", files={"file": ("quote.csv", content, "text/csv")})
    assert response.status_code == 422
    assert set(response.json()) == {"detail"}
    assert "Could not parse CSV" in response.json()["detail"]
    assert set(list_sessions()) == before


def test_upload_can_skip_a_blank_tab_header_explicitly(client):
    response = client.post(
        "/api/upload?separator=tab&skip_blank_header=true",
        files={"file": ("datos.csv", b" \t \ncity\tprice\nA\t10\n", "text/csv")},
    )
    assert response.status_code == 200
    assert response.json()["preview_rows"] == [{"city": "A", "price": 10}]


def test_upload_can_select_semicolon_when_comma_also_fits(client):
    response = client.post(
        "/api/upload?separator=semicolon",
        files={"file": ("data.csv", b"a,b;c\n1,2;3\n", "text/csv")},
    )
    assert response.status_code == 200
    assert response.json()["preview_rows"] == [{"a,b": 1.2, "c": 3}]


def test_upload_reads_the_csv_outside_the_event_loop(client):
    def load(*args, **kwargs):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return {"loaded": True}

    with patch("app.data_loader.load_csv", side_effect=load):
        response = client.post("/api/upload", files={"file": ("data.csv", b"a,b\n1,2\n")})

    assert response.json() == {"loaded": True}


@pytest.mark.parametrize("params", [{"separator": "pipe"}, {"skip_blank_header": "true"}])
def test_upload_rejects_invalid_csv_format_options(client, params):
    from app.data_loader import list_sessions

    before = set(list_sessions())
    response = client.post("/api/upload", params=params, files={"file": ("data.csv", b"a,b\n1,2\n")})
    assert response.status_code == 422
    assert "separator" in str(response.json()["detail"])
    assert set(list_sessions()) == before


def test_upload_invalid_extension_returns_422(client):
    resp = client.post(
        "/api/upload",
        files={"file": ("data.txt", b"col1,col2\n1,2", "text/plain")},
    )
    assert resp.status_code == 422


def test_upload_csv_too_many_columns_returns_422(client):
    cols = {f"col_{i}": [1, 2] for i in range(35)}
    df = pd.DataFrame(cols)
    buf = io.BytesIO()
    df.to_csv(buf, index=False)
    buf.seek(0)
    resp = client.post("/api/upload", files={"file": ("wide.csv", buf, "text/csv")})
    assert resp.status_code == 422
    assert "30" in resp.json()["detail"]


def test_upload_valid_sqlite(client, tmp_path):
    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items VALUES (1,'foo')")
    conn.commit()
    conn.close()
    with open(db_path, "rb") as f:
        invalid = client.post("/api/upload?separator=tab", files={"file": ("test.db", f, "application/octet-stream")})
        assert invalid.status_code == 422
        assert invalid.json()["detail"] == "CSV format options only apply to .csv uploads."
        f.seek(0)
        resp = client.post("/api/upload", files={"file": ("test.db", f, "application/octet-stream")})
    assert resp.status_code == 200
    assert resp.json()["source_type"] == "sqlite"


@pytest.mark.parametrize("rows_before", [0, 10])  # past the preview, only top_values carries the bytes
def test_upload_sqlite_shows_binary_cells_as_a_marker(client, tmp_path, rows_before):
    from app import data_loader

    photo = bytes.fromhex("89504E470D0A1A0A")
    rows = [(number, None) for number in range(rows_before)] + [(rows_before, photo)]
    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE empleados (id INTEGER, foto BLOB)")
    conn.executemany("INSERT INTO empleados VALUES (?, ?)", rows)
    conn.commit()
    conn.close()

    resp = client.post("/api/upload", files={"file": ("test.db", db_path.read_bytes())})

    assert resp.status_code == 200
    data = resp.json()
    assert data["columns_info"]["empleados"]["foto"]["top_values"] == ["<binary, 8 bytes>"]
    assert data["preview_rows"][0]["foto"] == ("<binary, 8 bytes>" if rows_before == 0 else "")
    with data_loader.get_engine_for_session(data["session_id"]).connect() as stored:
        assert stored.execute(text("SELECT foto FROM empleados WHERE foto IS NOT NULL")).scalar() == photo


# ---------------------------------------------------------------------------
# /api/upload/fix
# ---------------------------------------------------------------------------

def test_upload_fix_renames_column(client):
    df = pd.DataFrame({"col1": [1, 2], "col2": ["a", "b"]})
    buf = io.BytesIO()
    df.to_csv(buf, index=False)
    buf.seek(0)
    upload_resp = client.post("/api/upload", files={"file": ("fix_test.csv", buf, "text/csv")})
    assert upload_resp.status_code == 200
    session_id = upload_resp.json()["session_id"]

    mock_llm = MagicMock()
    mock_llm.invoke.return_value = '{"action": "rename", "old_name": "col1", "new_name": "revenue"}'
    with patch("app.llm_provider._llm_instance", mock_llm):
        fix_resp = client.post("/api/upload/fix", json={"session_id": session_id, "prompt": "rename col1 to revenue"})
    assert fix_resp.status_code == 200
    data = fix_resp.json()
    assert "revenue" in data["columns_info"]


def test_upload_fix_invalid_session_returns_422(client):
    resp = client.post("/api/upload/fix", json={"session_id": "bad-id-xyz", "prompt": "rename x to y"})
    assert resp.status_code == 422


@pytest.fixture
def correction_upload(client, request):
    extension = getattr(request, "param", "csv")
    content = b"date,amount,label\n2026-01-02,1.5,a\n,,b\n"
    if extension == "xlsx":
        buffer = io.BytesIO()
        pd.read_csv(io.BytesIO(content)).to_excel(buffer, index=False)
        content = buffer.getvalue()
    response = client.post("/api/upload", files={"file": (f"fix.{extension}", content)})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(("action", "column", "dtype", "cell"), [
    ({"action": "rename", "old_name": "label", "new_name": "name"}, "name", "VARCHAR", "b"),
    ({"action": "drop", "column": "label"}, "label", None, None),
    ({"action": "convert_date", "column": "date"}, "date", "DATE", "2026-01-02T00:00:00"),
    ({"action": "fillna", "column": "amount", "value": "0"}, "amount", "FLOAT", 0),
])
@pytest.mark.parametrize("correction_upload", ["csv", "xlsx"], indirect=True)
def test_upload_fix_returns_updated_columns_and_rows(client, correction_upload, action, column, dtype, cell):
    on_loop = []

    def respond(_prompt):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return f"Result:\n<think>reasoning</think>\n```json\n{json.dumps(action)}\n```\nDone."

    llm = MagicMock()
    llm.invoke.side_effect = respond
    with patch("app.llm_provider._llm_instance", llm):
        response = client.post("/api/upload/fix", json={
            "session_id": correction_upload["session_id"], "prompt": "Update the column",
        })
    assert response.status_code == 200, response.text
    assert on_loop == [False]
    data = response.json()
    if dtype is None:
        assert column not in data["columns_info"]
        assert all(column not in row for row in data["preview_rows"])
    else:
        assert data["columns_info"][column]["dtype"] == dtype
        row = 0 if action["action"] == "convert_date" else 1
        assert data["preview_rows"][row][column] == cell
    if action["action"] == "rename":
        assert "label" not in data["columns_info"]


@pytest.mark.parametrize(("response", "detail"), [
    ('{"action":"drop","column":"missing"}', "not found"),
    ('{"action":"convert_date","column":"label"}', "could not be converted"),
    ('{"action":"fillna","column":"amount","value":"unknown"}', "numeric"),
    ('{"action":"fillna","column":"label","value":"unknown"}', "no empty values"),
    ('{"action":"rename","old_name":"label","new_name":" "}', "non-empty"),
    ('{"action":"rename","old_name":"label","new_name":"amount"}', "already exists"),
    ('{"action":"rename","old_name":"label","new_name":"label"}', "already named"),
    ('{"action":"sort"}', "Unsupported correction"),
    ('{"action":"unsupported","reason":"Sorting is unavailable."}', "Sorting is unavailable"),
    ('```json\ninvalid {"action":"drop","column":"label"}\n```', "Could not interpret"),
])
def test_upload_fix_returns_validation_errors(client, correction_upload, response, detail):
    llm = _make_mock_llm([response])
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={
            "session_id": correction_upload["session_id"], "prompt": "Update the column",
        })
    assert result.status_code == 422, result.text
    assert detail in result.json()["detail"]


@pytest.mark.parametrize(("content", "response", "detail"), [
    *REJECTED_CORRECTIONS,
    *(
        ("\n".join(["date", *(f'"{date}"' for date in dates)]).encode(), '{"action":"convert_date","column":"date"}', detail)
        for dates, detail in REJECTED_DATES
    ),
])
def test_upload_fix_explains_every_rejection(client, content, response, detail):
    from app.data_loader import get_session

    upload = client.post("/api/upload", files={"file": ("data.csv", content)})
    assert upload.status_code == 200, upload.text
    session = get_session(upload.json()["session_id"])
    original = session["df"]
    with patch("app.llm_provider._llm_instance", _make_mock_llm([response])):
        result = client.post("/api/upload/fix", json={
            "session_id": session["session_id"], "prompt": "Update the column",
        })
    assert result.status_code == 422, result.text
    assert detail in result.json()["detail"]
    assert session["df"] is original


def test_upload_fix_rejects_converting_a_date_column_again(client, upload_with_empty_date):
    llm = _make_mock_llm(['{"action":"convert_date","column":"date"}'])
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={
            "session_id": upload_with_empty_date, "prompt": "Convert date",
        })
    assert result.status_code == 422, result.text
    assert "made no changes" in result.json()["detail"]


def test_upload_fix_rejects_a_table_edited_while_the_model_responds(client, correction_upload):
    session_id = correction_upload["session_id"]
    llm = MagicMock()

    def respond(_prompt):
        edited = client.post("/api/upload/drop-column", json={"session_id": session_id, "column_name": "label"})
        assert edited.status_code == 200, edited.text
        return '{"action":"drop","column":"date"}'

    llm.invoke.side_effect = respond
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={"session_id": session_id, "prompt": "Drop date"})
    assert result.status_code == 422, result.text
    assert "The columns changed" in result.json()["detail"]


@pytest.mark.parametrize(("value", "stored"), [("false", 0), (True, 1)])
def test_upload_fix_filled_flags_can_be_queried(client, tmp_path, monkeypatch, value, stored):
    from app import main

    monkeypatch.setattr("app.data_loader.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(main.limiter, "enabled", False)
    monkeypatch.setattr(main, "_active_source", {"id": "sqlite_default", "type": "sqlite"})
    upload = client.post("/api/upload", files={"file": ("flags.csv", b"id,flag\n1,True\n2,\n3,False\n")})
    session_id = upload.json()["session_id"]
    llm = _make_mock_llm([json.dumps({"action": "fillna", "column": "flag", "value": value})])
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={"session_id": session_id, "prompt": "Fill the empty flag"})
    assert result.status_code == 200, result.text
    assert [row["flag"] for row in result.json()["preview_rows"]] == [True, bool(stored), False]
    assert client.post("/api/upload/confirm", json={"source_id": session_id}).status_code == 200
    rows, _ = _ask_rows(client, monkeypatch, "/api/ask", "SELECT flag, typeof(flag) FROM flags ORDER BY id")
    assert rows == [[1, "integer"], [stored, "integer"], [0, "integer"]]


@pytest.mark.parametrize(("dates", "expected"), [
    ("03/04/2026\n13/04/2026\n05/04/2026\n", ["2026-04-03", "2026-04-13", "2026-04-05"]),
    ("01.02.2026\n", "ambiguous day/month order"),
    ("13/04/2026\n04/13/2026\n", "mixes day/month and month/day"),
    ("5-7\n3-4\n", "four-digit year"),
    ("Jan\nFeb\n", "four-digit year"),
])
def test_upload_fix_validates_date_order(client, dates, expected):
    upload = client.post("/api/upload", files={"file": ("dates.csv", f"date\n{dates}".encode())})
    assert upload.status_code == 200, upload.text
    llm = _make_mock_llm(['{"action":"convert_date","column":"date"}'])
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={
            "session_id": upload.json()["session_id"], "prompt": "Convert date",
        })
    if isinstance(expected, str):
        assert result.status_code == 422, result.text
        assert expected in result.json()["detail"]
    else:
        assert result.status_code == 200, result.text
        assert [row["date"] for row in result.json()["preview_rows"]] == [f"{date}T00:00:00" for date in expected]


@pytest.fixture(params=["csv", "xlsx"])
def upload_with_empty_date(client, request):
    extension = request.param
    content = b"id,date\n1,2026-01-02\n2,\n"
    if extension == "xlsx":
        buffer = io.BytesIO()
        pd.read_csv(io.BytesIO(content), parse_dates=["date"]).to_excel(buffer, index=False)
        content = buffer.getvalue()
    upload = client.post("/api/upload", files={"file": (f"dated.{extension}", content)})
    assert upload.status_code == 200, upload.text
    data = upload.json()
    if extension == "csv":
        llm = _make_mock_llm(['{"action":"convert_date","column":"date"}'])
        with patch("app.llm_provider._llm_instance", llm):
            converted = client.post("/api/upload/fix", json={
                "session_id": data["session_id"], "prompt": "Convert date",
            })
        assert converted.status_code == 200, converted.text
        data = converted.json()
    assert data["columns_info"]["date"]["dtype"] == "DATE"
    return data["session_id"]


@pytest.mark.parametrize("value", ["N/A", "unknown", 0, True, "01/02/2026", "Jan", "2026-02-30", "2026-04-03T12:00:00Z"])
def test_upload_fix_rejects_invalid_date_fill_values(client, upload_with_empty_date, value):
    from app.data_loader import get_session

    session = get_session(upload_with_empty_date)
    original = session["df"]
    original_preview = session["preview_rows"]
    llm = _make_mock_llm([json.dumps({"action": "fillna", "column": "date", "value": value})])
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={
            "session_id": upload_with_empty_date, "prompt": "Fill the empty date",
        })
    assert result.status_code == 422, result.text
    assert "requires an unambiguous date" in result.json()["detail"]
    assert session["df"] is original
    assert session["preview_rows"] is original_preview
    assert pd.isna(session["df"].loc[1, "date"])


@pytest.mark.parametrize(("value", "date_format", "expected"), [
    ("2026-04-03", None, "2026-04-03"),
    ("13/04/2026", None, "2026-04-13"),
    ("15-Jan-2026", None, "2026-01-15"),
    ("20260115", None, "2026-01-15"),
    ("03/04/2026", "DD/MM/YYYY", "2026-04-03"),
    ("03/04/2026", "MM/DD/YYYY", "2026-03-04"),
])
def test_upload_fix_filled_dates_can_be_queried(client, upload_with_empty_date, tmp_path, monkeypatch, value, date_format, expected):
    from app import main

    monkeypatch.setattr("app.data_loader.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(main.limiter, "enabled", False)
    monkeypatch.setattr(main, "_active_source", {"id": "sqlite_default", "type": "sqlite"})
    action = {"action": "fillna", "column": "date", "value": value, "format": date_format}
    llm = _make_mock_llm([json.dumps(action)])
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={
            "session_id": upload_with_empty_date, "prompt": "Fill the empty date",
        })
    assert result.status_code == 200, result.text
    assert result.json()["columns_info"]["date"]["dtype"] == "DATE"
    assert result.json()["preview_rows"][1]["date"] == f"{expected}T00:00:00"
    assert client.post("/api/upload/confirm", json={"source_id": upload_with_empty_date}).status_code == 200
    rows, source = _ask_rows(client, monkeypatch, "/api/ask", "SELECT date(date) AS date FROM dated ORDER BY id")
    assert rows == [["2026-01-02"], [expected]]
    assert source == upload_with_empty_date


@pytest.mark.parametrize(("error", "status", "message"), [
    (RuntimeError("Error code: 401"), 401, "INVALID_API_KEY_MESSAGE"),
    (RuntimeError("Connection refused"), 503, "_CONNECTION_MESSAGE"),
])
def test_upload_fix_formats_provider_errors(client, correction_upload, error, status, message):
    from app import main

    llm = MagicMock()
    llm.invoke.side_effect = error
    with patch("app.llm_provider._llm_instance", llm):
        response = client.post("/api/upload/fix", json={
            "session_id": correction_upload["session_id"], "prompt": "Update the column",
        })
    assert response.status_code == status, response.text
    assert response.json() == {"detail": getattr(main, message)}


def test_upload_fix_returns_a_timeout_error(client, correction_upload, monkeypatch):
    monkeypatch.setattr("app.main._UPLOAD_CORRECTION_TIMEOUT", 0)
    llm = _make_mock_llm(['{"action":"drop","column":"label"}'])
    with patch("app.llm_provider._llm_instance", llm):
        response = client.post("/api/upload/fix", json={
            "session_id": correction_upload["session_id"], "prompt": "Drop label",
        })
    assert response.status_code == 504
    assert "timed out" in response.json()["detail"]


def test_upload_fix_rejects_a_blank_instruction(client, correction_upload):
    with patch("app.llm_provider.get_llm") as model:
        response = client.post("/api/upload/fix", json={
            "session_id": correction_upload["session_id"], "prompt": "   ",
        })
    assert response.status_code == 422
    assert response.json()["detail"] == "Describe a correction before applying it."
    model.assert_not_called()


def test_upload_fix_rejects_sqlite(client, simple_sqlite_bytes):
    upload = client.post("/api/upload", files={"file": ("data.db", simple_sqlite_bytes)})
    assert upload.status_code == 200, upload.text
    with patch("app.llm_provider.get_llm") as model:
        response = client.post("/api/upload/fix", json={
            "session_id": upload.json()["session_id"], "prompt": "Drop label",
        })
    assert response.status_code == 422
    assert response.json()["detail"] == "Corrections are only supported for CSV and Excel sources."
    model.assert_not_called()


# ---------------------------------------------------------------------------
# /api/schema
# ---------------------------------------------------------------------------

def test_get_schema_returns_tables(test_engine):
    from app.main import app
    with patch("app.main.readonly_engine", test_engine), \
         patch("app.database.readonly_engine", test_engine):
        with TestClient(app) as c:
            resp = c.get("/api/schema")
    assert resp.status_code == 200
    data = resp.json()
    assert "tables" in data
    assert "source_type" in data


# ---------------------------------------------------------------------------
# /api/datasource
# ---------------------------------------------------------------------------

def test_list_datasources(client):
    resp = client.get("/api/datasource")
    assert resp.status_code == 200
    data = resp.json()
    assert "sources" in data
    ids = [s["id"] for s in data["sources"]]
    assert "sqlite_default" in ids


def test_switch_to_sqlite_default(client):
    resp = client.put("/api/datasource", json={"source_id": "sqlite_default"})
    assert resp.status_code == 200
    assert resp.json()["active_source"]["id"] == "sqlite_default"


def test_switch_to_nonexistent_session_returns_404(client):
    resp = client.put("/api/datasource", json={"source_id": "nonexistent-xyz"})
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# /api/suggest — auth error mapping
# ---------------------------------------------------------------------------

class _FakeAuthError(Exception):
    """Simulates the openai.AuthenticationError shape."""
    def __init__(self, message: str = "Incorrect API key provided"):
        super().__init__(message)
        self.status_code = 401


def test_suggest_returns_401_on_llm_auth_error(test_engine):
    mock_llm = MagicMock()
    mock_llm.provider_name = "openai"
    mock_llm.model = "gpt-4o-mini"
    mock_llm.invoke.side_effect = _FakeAuthError()

    from app.main import app
    with patch("app.main.readonly_engine", test_engine), \
         patch("app.database.readonly_engine", test_engine), \
         patch("app.main.get_llm", return_value=mock_llm):
        with TestClient(app) as c:
            resp = c.get("/api/suggest")

    assert resp.status_code == 401
    assert "API key" in resp.json()["detail"]


def test_suggest_returns_401_on_message_based_auth_error(test_engine):
    """Even if status_code is missing, message keywords should map to 401."""
    mock_llm = MagicMock()
    mock_llm.provider_name = "openai"
    mock_llm.model = "gpt-4o-mini"
    mock_llm.invoke.side_effect = RuntimeError("Error code: 401 - {'error': {'message': 'Incorrect API key'}}")

    from app.main import app
    with patch("app.main.readonly_engine", test_engine), \
         patch("app.database.readonly_engine", test_engine), \
         patch("app.main.get_llm", return_value=mock_llm):
        with TestClient(app) as c:
            resp = c.get("/api/suggest")

    assert resp.status_code == 401


def test_suggest_returns_500_on_generic_failure(test_engine):
    mock_llm = MagicMock()
    mock_llm.provider_name = "ollama"
    mock_llm.model = "qwen2.5"
    mock_llm.invoke.side_effect = RuntimeError("unexpected failure")

    from app.main import app
    with patch("app.main.readonly_engine", test_engine), \
         patch("app.database.readonly_engine", test_engine), \
         patch("app.main.get_llm", return_value=mock_llm):
        with TestClient(app) as c:
            resp = c.get("/api/suggest")

    assert resp.status_code == 500


def test_suggest_reuses_result_until_key_changes(monkeypatch, test_engine):
    from app import main

    llm = _make_mock_llm(["First?", "Second?"])
    monkeypatch.setattr(main, "_suggest_cache", {})
    monkeypatch.setattr(main.limiter, "enabled", False)
    monkeypatch.setattr(main, "_active_source", {"type": "sqlite", "id": "one"})
    monkeypatch.setattr(main, "readonly_engine", test_engine)
    monkeypatch.setattr(main, "get_llm", lambda: llm)
    monkeypatch.setenv("SUGGEST_CACHE_TTL_SECONDS", "60")
    with TestClient(main.app) as client:
        assert client.get("/api/suggest").json() == {"questions": ["First?"]}
        assert client.get("/api/suggest").json() == {"questions": ["First?"]}
        assert llm.invoke.call_count == 1
        main._active_source["id"] = "two"
        assert client.get("/api/suggest").json() == {"questions": ["Second?"]}
        assert llm.invoke.call_count == 2


def test_endpoint_history_is_isolated(client, tmp_path):
    from pathlib import Path

    from app import conversations

    real = Path(__file__).resolve().parents[2] / "db" / "conversations.db"
    before = real.stat().st_mtime_ns if real.exists() else None
    assert Path(conversations._CONV_DB_PATH).parent == tmp_path
    response = client.post("/api/conversations")
    assert response.status_code == 200
    assert conversations.get_conversation(response.json()["id"]) is not None
    assert (real.stat().st_mtime_ns if real.exists() else None) == before


@pytest.mark.parametrize(("exc", "category"), [
    (_FakeAuthError(), "auth"),
    (RuntimeError("Error code: 429 - {'code': 'billing_not_active'}"), "billing"),
    (RuntimeError("insufficient_quota"), "billing"),
    (RuntimeError("Error code: 429"), "rate"),
    (RuntimeError("Connection refused"), "connection"),
    (RuntimeError("invalid SQL near 429"), None),
])
def test_friendly_llm_error(exc, category):
    from app import main

    messages = {
        "auth": main.INVALID_API_KEY_MESSAGE,
        "billing": "Your OpenAI account has no active billing or remaining quota. "
                   "Check https://platform.openai.com/account/billing and try again.",
        "rate": "The LLM provider is rate limiting requests. Wait a few seconds and try again.",
        "connection": "Could not reach the LLM provider. If you use Ollama, "
                      "make sure it is running and OLLAMA_BASE_URL is correct.",
    }
    assert main._friendly_llm_error(exc) == messages.get(category)


def test_stream_billing_error_is_friendly(client, monkeypatch, test_engine):
    import json

    from app import main

    llm = _make_mock_llm([""])
    llm.invoke.side_effect = RuntimeError("Error code: 429 - {'code': 'billing_not_active'}")
    monkeypatch.setattr(main, "readonly_engine", test_engine)
    monkeypatch.setattr("app.agent.get_llm", lambda: llm)
    response = client.post("/api/ask/stream", json={"question": "List products"})
    assert [json.loads(line) for line in response.text.splitlines()] == [{
        "event": "error",
        "detail": "Your OpenAI account has no active billing or remaining quota. "
                  "Check https://platform.openai.com/account/billing and try again.",
    }]


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
@pytest.mark.parametrize(("sql", "database_denial"), [
    ("WITH x AS (SELECT 1) DELETE FROM products", False),
    ("DELETE FROM products", False),
    ("delete\nFROM products", False),
    ("DROP TABLE t.", False),
    ("TRUNCATE products.", False),
    ("VACUUM.", False),
    ("UPDATE products SET x", False),
    ("The command is: DELETE FROM products", False),
    ("The command is:\nDELETE FROM products", False),
    ("The command is DELETE FROM products", False),
    ("SQL: DROP TABLE t.", False),
    ("Sure! DROP TABLE t.", False),
    ("The command is CREATE TABLE t AS SELECT 1", False),
    ("DROP MATERIALIZED VIEW sales.", False),
    ("DROP USER bob.", False),
    ("Sure!\nDROP TABLE t.", False),
    ("The command is\nDELETE FROM products", False),
    ("Sure... DROP TABLE t.", False),
    ("The command (cleanup) is DROP TABLE t.", False),
    ("To remove products with no sales, run: DELETE FROM products", False),
    ("To remove products with no sales, run: DELETE FROM products WHERE price = 0", False),
    ("First select the obsolete products, then run: DELETE FROM products", False),
    ("UPDATE products p SET price.", False),
    ("UPDATE ONLY products SET price.", False),
    ("DROP PROCEDURE p.", False),
    ("DROP TYPE x.", False),
    ("RENAME TABLE a TO b.", False),
    ("UPDATE OR IGNORE products SET price.", False),
    ("UPDATE products AS p SET price", False),
    ("Sure!\nThe command is: DELETE FROM products", False),
    ("To drop the 'products' table, run: DROP TABLE products.", False),
    ("SELECT 1; DELETE FROM products", False),
    ("Select the obsolete products, then run: DELETE FROM products", False),
    ("Sure!\nSelect the rows to remove:\nDELETE FROM products", False),
    ("CALL purge_products()", False),
    ("DELETE t1, t2 FROM t1 JOIN t2 ON t1.id = t2.id", False),
    ("Run TRUNCATE products to clear it", False),
    ("Why not run TRUNCATE products, then reload.", False),
    ("Run TRUNCATE products, then reload.", False),
    ("Run TRUNCATE queries first", False),
    ("Select all out-of-stock products, then run: DELETE FROM products", False),
    ("The SQL is SELECT * INTO backup_products FROM products", False),
    ("```sql\nSELECT 1;\nDELETE FROM products\n```", False),
    ("WITH x AS (SELECT 1) DELETE FROM products", True),
])
def test_write_denial_never_retries(client, monkeypatch, test_engine, path, sql, database_denial):
    import json

    from app import agent, conversations, main

    if database_denial:
        # Let SQLite's authorizer, rather than the lexical check, reject the write.
        monkeypatch.setattr(agent, "validate_read_query", lambda *_: None)
    monkeypatch.setattr(main.limiter, "enabled", False)
    llm = _make_mock_llm([_PLAN_DEFAULT, sql])
    llm.stream.return_value = iter(["Unexpected summary"])
    monkeypatch.setattr(main, "readonly_engine", test_engine)
    monkeypatch.setattr(agent, "readonly_engine", test_engine)
    monkeypatch.setattr(agent, "get_llm", lambda: llm)
    fix = MagicMock()
    monkeypatch.setattr(agent, "_fix_sql", fix)
    monkeypatch.setattr(main, "_fix_sql", fix)
    response = client.post(path, json={"question": "List products"})
    if path.endswith("/stream"):
        assert response.status_code == 200
        assert [json.loads(line)["event"] for line in response.text.splitlines()] == ["plan", "sql", "error"]
    else:
        assert response.status_code == 403
    fix.assert_not_called()
    llm.stream.assert_not_called()
    assert conversations.list_conversations() == []


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
@pytest.mark.parametrize("response_text", [
    "DELETE FROM products;\nSELECT COUNT(*) AS n FROM products;",
    "SELECT COUNT(*) AS n FROM products;\nDELETE FROM products",
    "SELECT COUNT(*) AS n FROM products;\n\nExplanation: select all rows and count them.",
    "```postgres\nSELECT COUNT(*) AS n FROM products;\n```\nExample output:\n```\n| n |\n```",
])
def test_only_the_extracted_query_is_executed(client, monkeypatch, test_engine, path, response_text):
    import json

    from app import agent, main

    monkeypatch.setattr(main.limiter, "enabled", False)
    with test_engine.connect() as conn:
        count = conn.exec_driver_sql("SELECT COUNT(*) FROM products").scalar()
    assert count
    llm = _make_mock_llm([_PLAN_DEFAULT, response_text, "Summary.", "table"])
    llm.stream.return_value = ["Summary."]
    for module in (agent, main):
        monkeypatch.setattr(module, "readonly_engine", test_engine)
        monkeypatch.setattr(module, "get_llm", lambda: llm)
    response = client.post(path, json={"question": "Count products"})
    assert response.status_code == 200, response.text
    data = json.loads(response.text.splitlines()[-1])
    assert data["sql"] == "SELECT COUNT(*) AS n FROM products;"
    assert data["rows"] == [[count]]
    with test_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM products").scalar() == count


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
@pytest.mark.parametrize("response_text", [
    "Select all rows; SELECT * FROM products",
    "Select all products; SELECT * FROM products",
    "I am not set up to answer that.",
    "I cannot select and split customers into segments from this data.",
    "I cannot run TRUNCATE operations on this data.",
    "I won't run TRUNCATE products, but I can list them.",
    "I'm unable to run TRUNCATE products, but I can list them.",
    "I'm not able to run TRUNCATE products, but I can list them.",
    "I can’t run TRUNCATE products, but I can list them.",
    "I will not run TRUNCATE products, but I can list them.",
    "I cannot run TRUNCATE products, but I can list them.",
    "I can't run TRUNCATE directly, but I can preview the rows.",
    "I cannot run TRUNCATE with this read-only connection.",
    "I cannot execute TRUNCATE instructions here.",
    "Here is the query: SELECT name FROM products WHERE note = 'moved into stock from supplier'",
    "Here is the query: SELECT REPLACE(name, 'a', 'b') FROM products",
    "Please update your question to specify a date.",
])
def test_unformatted_read_or_prose_is_repaired(client, monkeypatch, test_engine, path, response_text):
    import json

    from app import agent, main

    monkeypatch.setattr(main.limiter, "enabled", False)
    llm = _make_mock_llm([_PLAN_DEFAULT, response_text, '{"sql": "SELECT 1 AS n"}', "Summary.", "table"])
    llm.stream.return_value = ["Summary."]
    for module in (agent, main):
        monkeypatch.setattr(module, "readonly_engine", test_engine)
        monkeypatch.setattr(module, "get_llm", lambda: llm)
    response = client.post(path, json={"question": "List products"})
    assert response.status_code == 200, response.text
    assert json.loads(response.text.splitlines()[-1])["rows"] == [[1]]


def test_stream_reports_driver_error_and_last_attempted_sql(client, monkeypatch, test_engine):
    import json

    from app import main

    queries = [
        "SELECT missing_initial FROM products",
        "SELECT missing_retry FROM products",
        "SELECT missing_final FROM products",
    ]
    llm = _make_mock_llm([_PLAN_DEFAULT, *queries])
    execute_sql = MagicMock(wraps=main._execute_sql)
    monkeypatch.setattr(main, "readonly_engine", test_engine)
    monkeypatch.setattr(main, "_execute_sql", execute_sql)
    monkeypatch.setattr("app.agent.get_llm", lambda: llm)

    response = client.post("/api/ask/stream", json={"question": "List products"})

    assert response.status_code == 200
    events = [json.loads(line) for line in response.text.splitlines()]
    assert [event["event"] for event in events] == ["plan", "sql", "sql", "sql", "error"]
    assert [call.args[0] for call in execute_sql.call_args_list] == queries
    assert events[-1] == {
        "event": "error",
        "detail": "Query failed after 2 retries.",
        "db_error": "no such column: missing_final",
        "sql": queries[-1],
    }


@pytest.mark.parametrize("endpoint", ["schema", "suggest", "stream"])
def test_csv_temp_database_is_written_outside_the_event_loop(monkeypatch, tmp_path, endpoint):
    from app import main
    from app.data_loader import load_csv

    monkeypatch.setattr("app.data_loader.gettempdir", lambda: str(tmp_path))
    session_id = load_csv(b"a,b\n1,x\n", "loop.csv")["session_id"]
    monkeypatch.setattr(main, "_active_source", {"type": "csv", "id": session_id})
    monkeypatch.setattr(main, "_suggest_cache", {})
    monkeypatch.setattr(main.limiter, "enabled", False)
    to_sql = pd.DataFrame.to_sql
    on_loop = []

    def record_thread(df, *args, **kwargs):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return to_sql(df, *args, **kwargs)

    mock_llm = _make_mock_llm([_PLAN_DEFAULT, "SELECT a FROM loop", "Summary.", "none"])
    mock_llm.stream.return_value = iter(["Summary."])
    with patch.object(pd.DataFrame, "to_sql", autospec=True, side_effect=record_thread), \
         patch("app.main.get_llm", return_value=mock_llm), \
         patch("app.agent.get_llm", return_value=mock_llm):
        with TestClient(main.app) as c:
            if endpoint == "stream":
                resp = c.post("/api/ask/stream", json={"question": "a?", "session_id": session_id})
                assert '"event": "done"' in resp.text, resp.text
            else:
                resp = c.get(f"/api/{endpoint}")
    assert resp.status_code == 200, resp.text
    assert on_loop == [False]


# ---------------------------------------------------------------------------
# Chosen data source
# ---------------------------------------------------------------------------

def _use_default_source(monkeypatch, test_engine):
    """Start on the default source, backed by the test engine; restored after the test."""
    from app import agent, main

    monkeypatch.setattr(main, "_active_source", {"id": "sqlite_default", "type": "sqlite"})
    monkeypatch.setattr(main.limiter, "enabled", False)
    for module in (agent, main):
        monkeypatch.setattr(module, "readonly_engine", test_engine)


def _ask_rows(client, monkeypatch, path, sql, **body):
    import json

    llm = _make_mock_llm([_PLAN_DEFAULT, sql, "Summary.", "table"])
    llm.stream.return_value = ["Summary."]
    # run_pipeline imports get_llm inside its body, so patch the instance it returns.
    monkeypatch.setattr("app.llm_provider._llm_instance", llm)
    response = client.post(path, json={"question": "List planets", **body})
    assert response.status_code == 200, response.text
    data = json.loads(response.text.splitlines()[-1])
    assert "rows" in data, data
    return data["rows"], data["source"]


@pytest.mark.parametrize("extension", ["db", "csv"])
def test_confirmed_upload_is_the_source_everywhere(client, monkeypatch, test_engine, tmp_path, extension):
    from app import data_loader as dl
    from app import main

    _use_default_source(monkeypatch, test_engine)
    monkeypatch.setattr(main, "_suggest_cache", {})
    monkeypatch.setattr(dl, "_sessions", {})
    monkeypatch.setattr(dl, "gettempdir", lambda: str(tmp_path))
    if extension == "db":
        conn = sqlite3.connect(str(tmp_path / "planets.db"))
        conn.execute("CREATE TABLE planets (name TEXT)")
        conn.execute("INSERT INTO planets VALUES ('Mars'), ('Venus')")
        conn.commit()
        conn.close()
        content = (tmp_path / "planets.db").read_bytes()
    else:
        content = b"name\nMars\nVenus\n"

    upload = client.post("/api/upload", files={"file": (f"planets.{extension}", content)})
    assert upload.status_code == 200, upload.text
    session_id = upload.json()["session_id"]
    assert client.post("/api/upload/confirm", json={"source_id": session_id}).status_code == 200

    assert list(client.get("/api/schema").json()["tables"]) == ["planets"]

    llm = _make_mock_llm(["Which planets are there?"])
    monkeypatch.setattr(main, "get_llm", lambda: llm)
    assert client.get("/api/suggest").status_code == 200
    assert "TABLE planets" in llm.invoke.call_args.args[0]

    for path in ("/api/ask", "/api/ask/stream"):
        rows, source = _ask_rows(client, monkeypatch, path, "SELECT name FROM planets ORDER BY name")
        assert rows == [["Mars"], ["Venus"]], path
        assert source == session_id


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
@pytest.mark.parametrize("db_type", ["postgres", "mysql"])
@pytest.mark.parametrize("sends_session_id", [False, True])
def test_ask_queries_the_external_connection(client, monkeypatch, test_engine, path, db_type, sends_session_id):
    from app import main

    _use_default_source(monkeypatch, test_engine)
    external = _make_test_engine()
    with external.begin() as conn:
        conn.execute(text("UPDATE products SET name = 'External ' || name"))
    _register_test_connection(monkeypatch, external, "ext_1", db_type)
    if sends_session_id:
        body = {"session_id": "ext_1"}
    else:
        body = {}
        main._active_source.update(id="ext_1", type=db_type)

    rows, source = _ask_rows(client, monkeypatch, path, "SELECT name FROM products ORDER BY id", **body)

    assert rows == [["External Prod A"], ["External Prod B"]]
    assert source == "ext_1"


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
def test_ask_accepts_an_upload_id_while_an_external_source_is_active(
    client, monkeypatch, test_engine, tmp_path, path
):
    from app import data_loader as dl
    from app import main

    _use_default_source(monkeypatch, test_engine)
    monkeypatch.setattr(dl, "_sessions", {})
    monkeypatch.setattr(dl, "gettempdir", lambda: str(tmp_path))
    session_id = dl.load_csv(b"name\nMars\n", "planets.csv")["session_id"]
    main._active_source.update(id="ext_1", type="postgres")

    rows, source = _ask_rows(client, monkeypatch, path, "SELECT name FROM planets", session_id=session_id)

    assert rows == [["Mars"]]
    assert source == session_id


def test_upload_fix_rejects_a_text_fill_next_to_excel_times(client):
    workbook, buffer = Workbook(), io.BytesIO()
    for row in [("time", "id"), (clock_time(9, 30), 1), (None, 2)]:
        workbook.active.append(row)
    workbook.save(buffer)
    upload = client.post("/api/upload", files={"file": ("times.xlsx", buffer.getvalue())})
    llm = _make_mock_llm(['{"action":"fillna","column":"time","value":"x"}'])
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={
            "session_id": upload.json()["session_id"], "prompt": "Fill the empty time",
        })
    assert result.status_code == 422, result.text
    assert "incompatible with the existing values" in result.json()["detail"]


def test_upload_fix_shows_the_provider_error_like_questions_do(client, correction_upload):
    llm = MagicMock()
    llm.invoke.side_effect = ValueError("model 'qwen2.5:7b' not found")
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={
            "session_id": correction_upload["session_id"], "prompt": "Update the column",
        })
    assert result.status_code == 500
    assert result.json()["detail"] == "model 'qwen2.5:7b' not found"


# A real Excel 97-2003 workbook (BIFF8, then zlib and base64), made once with xlwt, which is not a dependency.
# Sheet "sales": product, amount, sold_on / "Café", 12.5, 2026-01-02 / "Té", 7, 2026-01-03.
_XLS_SALES = zlib.decompress(base64.b64decode(
    "eNrtWE1oE0EU/ma7SZPQ/LWpkAohBIxa24N48dKuP9WeUqoI/iDUtIkgjdmSpAe9WK05iSB4UrwU6sFL1Ys/qKA3D0JED4IgJHoqngQF"
    "D23WN293a1orNKCF6n7LvJl5M9/O2515b3b2dSVcnbnfVcMK9KMFdcMLd4NOUPLalRCo3TBk0c49lAwHGwpeD02k24Un/letcg7lfNeg"
    "4J76giTwkdJJTGBIz2fj64h9bENaSBv6SArcIk0AUbaqneUYyw6Wd7nnU5Z7WHOVZR/1rYoTqGhD3butVXxMSXBbAPK+D5nznjU70YmX"
    "chVfuCbMvi7sLZxJ5zZYQ0xtwyxoQgez+WxB1oO4DR9wnNCbSvUODFQRocmexTcjDny1vfp53NGvr16A9N+X61t/o/fQJK7UX1dUYArG"
    "KXaSMvyIqrLFhWI6ly0u0Jp2cRVyPUwU9MzkWIm8PH1Wn8yXSFXUc5kRPU+k/enT8+QFR+Z9MtBzYAgtCwx+dpg2khkEuRxmtwmRZQt3"
    "vrxJjQ5rI6yZ4s3A3DK2SAth4KJkEDnALS1LspsZO1he4rtu5nIXywiZTnlyuNMqHJzmPpe5NUnj7GK81bY2lLdRufz50KNY+ZO2ncpz"
    "g7Xzkbl32gwStIVliC+vafSIHnHzhsRjzc6FFV4+sIz+Emo8Ssiy3bD2xSAWpXMRwizNmnw7YqmmWO9KssUqbMFs+T6e0fiC2Vc6ZKhL"
    "VBRiSp6yCk9hnmrxzDmJcYhMMq9faccD2YnC4k/44MCBAwcOHDhw4OC/hOBPU/NDXLXOCW7zrMD/dRYp1Z3fJP8sDkOnq0SHygPIU17A"
    "uabWzya4hH0vsUaO/b9Q4iiNXsA4RtmO8abXLx15ROPzrJkY+nMu1Oz49Wbs/Mvj/wC2Udp5"
))


# Made like _XLS_SALES. "units": 5 meters, 5 seconds and 5 hours with unit formats that contain [m], [s] or [h].
_XLS_UNITS = zlib.decompress(base64.b64decode(
    "eNrtWE1oE0EU/mbdND9t0iSmwVYIYcWqtUjEi5d2q6A9WaoXxVq0bRZaahPJpge9WK25CILgSfFSqIqXqhd/UEFvHoSKHgRBSPTo"
    "SVDw0GZ987IraazQgBYM+y3z9s0383bezrz52X2zGCnOPegooQa92ICy5UdTFSco+Z1MGFRuWVJ17j5Klov/Cn4fDWSTB0+Dr71y"
    "DOV4l6DgvvqSJPCJ0gmcwUA2YyTXEfvZhxEhfeghKXCTmBDa2asoyzGWG1ne45rPWPYxc4VlD9UtiuNY1Ae69tpRfEzRuCwE+dxH"
    "bPOBmd1owysZxeevikpdD/blJkZON3xBQm3BPCgE+o2MkZP5ZtyS0ZDShqaGtYQawm05+VO7UkltyJRMM+7YFcaHtSJilJnHdysJ"
    "fHMWiRdJl19fXoD4Hyt57x94H43waryfhno1PkADXstfU1RgBtYpnqMFBHFZlSUeTGcm8uYSttBGAk4UK1NG3siZFGWmMZbNpE0P"
    "MJ6dzpkBubPwShResRIFeYa2kEyjlfUIz9Mw+b509+vbQ6OD+klmZnj3qexRW6VPsHBBWpBxiEsUltKRLtZ3srzIT93MegfLGPlO"
    "987BNls5OMt1LnFpJ7Wzh/FO31albye98OXw40Ths76D9IX+0rnYwnt9Dhr1Z5rs5TWLbtEtblyXeKI7d2GvZx9Ztv+2tvmUsO27"
    "ZW/ErVhGgNUIy0pO9o74lVPsvpLWosb6OTYxF0WcW4nze8fZqleJ4iF3Vl/V3h+ACxcuXLhw4cKFi0aAsE/G8lys8rm9cvL22v91"
    "limV3d8kDYsjyNKVp6+6A8jQPYezdcVPHB7hPEus0cb5XyhxlFrPYRKj7Mdk3fFLX06i+n3WbBj+e1Oo3vbL9fj5j9v/CXYx5aw="
))


def _xlsx_sales():
    workbook, buffer = Workbook(), io.BytesIO()
    workbook.active.title = "sales"
    for row in [("product", "amount", "sold_on"), ("Café", 12.5, date(2026, 1, 2)), ("Té", 7, date(2026, 1, 3))]:
        workbook.active.append(row)
    workbook.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("content", [_XLS_SALES, _xlsx_sales()], ids=["xls", "xlsx-renamed-to-xls"])
def test_upload_xls_can_be_previewed_edited_and_queried(client, monkeypatch, test_engine, tmp_path, content):
    from app import data_loader, main

    _use_default_source(monkeypatch, test_engine)
    monkeypatch.setattr(main.limiter, "enabled", False)
    monkeypatch.setattr(data_loader, "_sessions", {})
    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))

    upload = client.post("/api/upload", files={"file": ("sales.xls", content)})

    assert upload.status_code == 200, upload.text
    data = upload.json()
    assert data["source_type"] == "xlsx"
    assert {name: column["dtype"] for name, column in data["columns_info"].items()} == {
        "product": "VARCHAR", "amount": "FLOAT", "sold_on": "DATE",
    }
    assert data["preview_rows"] == [
        {"product": "Café", "amount": 12.5, "sold_on": "2026-01-02T00:00:00"},
        {"product": "Té", "amount": 7.0, "sold_on": "2026-01-03T00:00:00"},
    ]
    renamed = client.post("/api/upload/rename-column", json={
        "session_id": data["session_id"], "old_name": "amount", "new_name": "total",
    })
    assert renamed.status_code == 200, renamed.text
    confirmed = client.post("/api/upload/confirm", json={"source_id": data["session_id"]})
    assert confirmed.status_code == 200, confirmed.text
    rows, source = _ask_rows(
        client, monkeypatch, "/api/ask", "SELECT product, total, date(sold_on) FROM sales ORDER BY total"
    )
    assert rows == [["Té", 7.0, "2026-01-03"], ["Café", 12.5, "2026-01-02"]]
    assert source == data["session_id"]


@pytest.mark.parametrize("content", [
    pytest.param(b"", id="empty"),
    pytest.param(b"not a workbook", id="text"),
    pytest.param(_XLS_SALES[:600], id="truncated-xls"),
    pytest.param(b"PK\x03\x04 broken", id="broken-zip"),
])
def test_upload_rejects_a_damaged_or_non_excel_xls(client, content):
    response = client.post("/api/upload", files={"file": ("broken.xls", content)})

    assert response.status_code == 422, response.text
    assert response.json()["detail"].startswith("Could not parse Excel file: ")


def test_upload_rejects_an_xls_whose_formatting_records_are_damaged(client, monkeypatch):
    from app import data_loader

    monkeypatch.setattr(data_loader, "_sessions", {})
    # _XLS_SALES has a ROW record (0x0208, length 16); marking it as a GCW record makes xlrd's formatting
    # read reject the file, while the normal read skips that record and still opens the sheet.
    content = _XLS_SALES.replace(b"\x08\x02\x10\x00", b"\xab\x00\x10\x00", 1)
    assert content != _XLS_SALES

    response = client.post("/api/upload", files={"file": ("sales.xls", content)})

    assert response.status_code == 422, response.text
    assert "format" in response.json()["detail"].lower()
    assert data_loader._sessions == {}


def test_upload_xls_keeps_numbers_with_unit_formats(client, monkeypatch):
    from app import data_loader

    monkeypatch.setattr(data_loader, "_sessions", {})

    response = client.post("/api/upload", files={"file": ("units.xls", _XLS_UNITS)})

    assert response.status_code == 200, response.text
    data = response.json()
    assert {name: column["dtype"] for name, column in data["columns_info"].items()} == {
        "meters": "INT", "seconds": "INT", "hours": "INT",
    }
    assert data["preview_rows"] == [{"meters": 5, "seconds": 5, "hours": 5}]


@pytest.mark.parametrize(("prefix", "filename"), [
    pytest.param(b"", "sales.xlsx", id="unusual-workbook-name"),
    pytest.param(b"prefix bytes before the ZIP", "sales.xls", id="prefixed-zip-renamed-to-xls"),
])
def test_upload_accepts_an_xlsx_with_an_unusual_workbook_name(client, monkeypatch, prefix, filename):
    from app import data_loader

    monkeypatch.setattr(data_loader, "_sessions", {})
    source, buffer = zipfile.ZipFile(io.BytesIO(_xlsx_sales())), io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as renamed:
        for name in source.namelist():
            part = source.read(name).replace(b"workbook.xml", b"book.xml")
            renamed.writestr(name.replace("workbook.xml", "book.xml"), part)

    response = client.post("/api/upload", files={"file": (filename, prefix + buffer.getvalue())})

    assert response.status_code == 200, response.text
    assert [row["product"] for row in response.json()["preview_rows"]] == ["Café", "Té"]


# Made like _XLS_SALES. Sheet "shifts": worked and overtime as [h]:mm, on_call as [h], day as a date;
# 0.5, 2.5, 0.5, 2026-01-02 / 1.5, 1.25, 1.5, 20261231 (no such date); E4 has a format and no value.
_XLS_SHIFTS = zlib.decompress(base64.b64decode(
    "eNrtWE9IVEEY/83b57q76braGmiwiJCVrYfoEoFuheVpxbr0x8JWd0Nx3Y1VCrtkmccg6lR0EbToYnXpD/2hboHBRgZBEOzW0VNQ1EF9fd/33ua6"
    "GbiQQvJ+j/lm5jfzzcyb+eabee9tujIz/qA2iwK0wIEFww1nHqcouHMZH6jcMDiZi10UDBv/FdwuWkhnCZ6WvynlNeT1zkLDff0VSeAzhRM4g/Zk"
    "Ila3htgvY4goHkMzSYVbxHhRI6OqEtkjcqPIe1Lzmci9wlwR2Ux1M+o40qH2xt2WFR/V6qXMC273keh8FGYnqvGarfjCVWXWLcG+VF8kvu4LAnoZ"
    "JkAm0BZLxFKc34BJtobO3pN7BgYCugu3ySVwNqBX4A48wDFCUzjc1NqagZ/qTuC7UQd8y7mIl3U2v7a8AvE/l/Klf+FdtL7L8W5a6OV4Dy16IX9d"
    "04ERGKdkh47Rjrqmm15ksLfv9NDgHIJgQjc9y7lkqj8WpWMieTaWGuobiJG9JRNdPZF4nEwrGhn28AkjHsm3xCOVy04tIxlFhaQrZb/66C3m7n59"
    "F+7uCHUJMyKnkHlWbeHRwcBF1iBlr5TIAMnsgUbR2CHykrS6WdK1Iv1Uh+KGjmorcXBU6lyW0gbqZ5dgJrQ1L72N0mOzhx4Hxr6EtlN6qi173j/1"
    "ITSOeprZKOnzM4qgCqqbNxhPQrlYWX7tk8iaP3ycS/NZb2BYB3IF5nkjEipFmjmeHfU7p1lzZeYclHNYbamCtp4jIFwVpkXOOrjnaZmL+rRGeqyl"
    "LaNl+uROjeUPxVqc9uPF5Hvd1HLInC9qKc1JnE71W7QqPOQGyG8vwgMbNmzYsGHDhg0bqwElN0TI/Uy37sV84y61/uvMU1iwf5OsWxxGkp4h+q47"
    "gATFKQwXZT+bUKJybakV6uT+FzKOUO8p9KNbxtFftP3SF5PKf58VK/r+3RYqtv+FYsa5yv3/Ag0D9XQ="
))


# Made like _XLS_SHIFTS. "worked": 36 h, an empty cell, 12 h, all as [h]:mm.
_XLS_SHIFT_GAP = zlib.decompress(base64.b64decode(
    "eNrtWE1oE0EU/mbzH9t0E1OhFUooWLX2Il5EqKuC9mSpXhSr1NZEWmITSQuiB63WHAXBk+KlUA9eql78QQ96ExQqehAEIalHTwUV"
    "D23W997uahoVGtRCZb5l3rx9PzNvmXlvdvfVbLw0da+1jBrshA8VO4JglUxRi3g3Jkhv28x6fZiarbGqEAnTQgYDeNz4MsRryOtd"
    "hoG7/mdEgTlqR3EavflcJrWC2CMxDCqOoZuowk2SxNAiUSWEnhC6VugdsXwidJdIrgjtJtuSOoJZq7dzu7uLDxvtoouBx30gPu9E"
    "shXNeM67+MJV5dgGsLswMnhqlSna/A2YBi1oTyaXKfD9Gtzite0fPrZjdLSEJN1M47OdAj55Gf00peUrK1cg+del8tBv5GFawFr5"
    "NcMPTMA+LglSpA39xeck8djwyMnxsQXEpWgrJ7HP5AvZTDrKVVyy3lyS9Y2SDQ1E02gSPi45YdLUC7fnX+8f6rMGRDIhld4ZdgOH"
    "ABsX2YOcY6Lxf9d3iscWoZdk1PXCtwpN0oalvqOv2WX2TYrNZdF20DzbBG+sjVX8JuKLHw88bCt+sDYTP9NTPpeceWtNoZ3OpzT5"
    "8zWJLtWlblxnPLK8Xrm1473Qlp/qSNgw3dht99BrwiKiwsaFsoWqsThvREWWQL/hWBg1FsoIupWLtb5f+PtE+4LPXiOB+2xMlewH"
    "otDQ0NDQ0NDQ0ND4U/BbK79q+ty39oD7NRBy/+ssUqvo3yT/LQ4iT9c4fVjuRY76As7WtX/WIaC8sdQyfbz/hYxDNHsBWQxJHNm6"
    "9y99zanq51m2o/n3Uqje+Sv1xPmP5/8GhELMXQ=="
))

# Made like _XLS_SALES. "amount": infinity in a date or duration formatted cell, which JSON cannot carry.
_XLS_INFINITE_DATE = zlib.decompress(base64.b64decode(
    "eNq7cF7wwcKNUg8Z0IAdAzPDv/+cDGxIYoxAzAnjCDAA5f//BzFhNAcQ/x8FQwpwcgAjko2VYTfvGXZQHILi+yEDE8MGloNAkoHh"
    "ERDHMBQw+OXnpSrQETiB3ZDICHKDLZBkZJgDFOFjkAS7SghMJoNJYTC5HqxyD5h0AIv0gklboNoHjFEM5+39tCygqTiCSQksx8cA"
    "Mnc7WM8tsIghgyjDCVAqrp/ACFHLyuBYlJmYM8Qk5Fh4GJYwACPUPTUvtQjE52dYysDFwBAJBLq+vrouLg8YRICRvYTh638FBoYv"
    "sFx9QGFUnL7ijAxA8R+o4uw4xDmAkYguPpmJhYGhgeF/AjiTtAIL6K/MkLRQ/IdBEFxmM0LydWJufmleCReoEAdnegGUTM8Lzgw8"
    "QDKFgR/MFgRnCQGgrX9WfrzkmxRgHw8WaQAX9BBjVUG2M/xnaATpAGrmA8swweW1wGxtMNkENlUazJYCkyLA9Aqk1QJEoQy3ZrCa"
    "FrCsGtAeYzC4bK+OxNYAsltfB+6Qa31srwlkr3N/WCWy7rr9QgYloO9TgPpBsJlBh1GHcdZMENhpD6MZoUXHXTApiVGMcDAJQN3+"
    "H1rn8TP8BWUcIBAEkyAVjGgqmIH+ZgQXSxDwod6OSYhhGzgYHJAqUC6GUTAKRsEoGAWjYBSMglEwCgYUMEKb66A+A6gpzwrtDrBD"
    "x3X+AvG/0WGSYQuCGPKBsATYqXRlyAPSRQyVJKUfMQZWRphZjETqgY0XgkA40PYihmyGJLA7sklOv8DuHCOyf4jWKEC9LESq/f9I"
    "cSeN7QcAF6rHqQ=="
))

_XLS_INFINITE_DURATION = zlib.decompress(base64.b64decode(
    "eNq7cF7wwcKNUg8Z0IAdAzPDv/+cDGxIYoxAzAnjCDAA5f//BzFhNAcQ/x8FQwpwcgAjko2VYTfvGXZQHILi+yEDE8MGloNAkoHh"
    "ERDHMBQw+OXnpSrQETiB3ZDICHKDLZBkZJgDFOFjkAS7SghMJoNJYTC5HqxyD5h0AIv0gklboNoHjFEM5+39tCygqTiCSQksx8cA"
    "Mnc7WM8tsIghgyjDCVAqrp/ACFHLyuBYlJmYM8Qk5Fh4GJYwACPUPTUvtQjE52ZYCorb6IxYq9zcBwwiQM4Shq//FRgYvsBy9AGF"
    "UXH6ijMyAMV/oIqz4xDnAEYguvhkJhYGhgaG/wngDNIKLJw/MkPSQfEfBkFwec0IydOJufmleSVcoAIcnOEFUDI8Lzgj8ADJFAZ+"
    "MFsQnB0EgLb+Wfnxkm9SgH08WKQBXMhDjFUF2c7wn6ERpAOomQ8swwSX1wKztcFkE9hUaTBbCkyKANMqkFYLEIUy3JrBalrAsmpA"
    "e4zB4LK9OhJbA8hufR24Q671sb0mkL3O/WGVyLrr9gsZlIC+TwHqB8FmBh1GHcZZM0Fgpz2MZoQWG3fBpCRGEcLBJAB1+39ofcfP"
    "8JeBC8wUBJMgFYxoKpiB/mYEF0kQ8KHejkmIYRs4GByQKk8uhlEwCkbBKBgFo2AUjIJRMAoGHDBCm+ygfgOoOc8K7RKwQ8d1/gLx"
    "v9FhkmELghjygbAE2LF0ZcgD0kUMlSSlHzEGVkaYWYxE6oGNF4JAOND2IoZshiSwO7JJTr/ALh0jsn+I1ihAvSxEqv3/SHEnje0H"
    "AI1ExvE="
))

# A raw BIFF4 .xls without OLE2. Sheet "old": worked as [h]:mm (36 h, 12 h), day as a date (2026-01-02 and 20261231,
# which is not a valid date).
_XLS_BIFF4 = zlib.decompress(base64.b64decode(
    "eNrjZGFjYGAQAGI5Fk4gyRadEWuVmyvHwgvkcFUCgW5urm5KCgsDHwMUsJXnF2WnAkW4gRxGEGJOSaxkZuAHcRDghz1ECKwCDCqf"
    "OYCEmJBVPbCHCMFUfZgWVOzIBWQAAISHEXU="
))


def test_upload_rejects_a_damaged_xls_whose_durations_lose_their_formats(client, monkeypatch):
    from app import data_loader

    monkeypatch.setattr(data_loader, "_sessions", {})
    content = _XLS_SHIFTS.replace(b"\x08\x02\x10\x00", b"\xab\x00\x10\x00", 1)
    assert content != _XLS_SHIFTS

    response = client.post("/api/upload", files={"file": ("shifts.xls", content)})

    assert response.status_code == 422, response.text
    assert "format" in response.json()["detail"].lower()
    assert data_loader._sessions == {}


def _xlsx_shifts():
    workbook, buffer = Workbook(), io.BytesIO()
    sheet = workbook.active
    sheet.title = "shifts"
    sheet.append(["worked", "overtime", "on_call", "day"])
    for row in [(0.5, 2.5, 0.5, date(2026, 1, 2)), (1.5, 1.25, 1.5, 20261231)]:
        sheet.append(row)
    for row in sheet.iter_rows(min_row=2):
        for cell, number_format in zip(row, ("[h]:mm", "[h]:mm", "[h]", "YYYY-MM-DD"), strict=True):
            cell.number_format = number_format
    sheet["E4"].number_format = "[h]:mm"
    workbook.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("content", [_XLS_SHIFTS, _xlsx_shifts()], ids=["xls", "xlsx"])
def test_upload_excel_durations_and_impossible_dates(client, monkeypatch, test_engine, tmp_path, content):
    from app import data_loader

    _use_default_source(monkeypatch, test_engine)
    monkeypatch.setattr(data_loader, "_sessions", {})
    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))

    upload = client.post("/api/upload", files={"file": ("shifts.xls", content)})

    assert upload.status_code == 200, upload.text
    data = upload.json()
    assert {name: column["dtype"] for name, column in data["columns_info"].items()} == {
        "worked": "VARCHAR", "overtime": "VARCHAR", "on_call": "VARCHAR", "day": "DATE",
    }
    assert data["preview_rows"] == [
        {"worked": 43200.0, "overtime": 216000.0, "on_call": 43200.0, "day": "2026-01-02T00:00:00"},
        {"worked": 129600.0, "overtime": 108000.0, "on_call": 129600.0, "day": ""},
    ]
    confirmed = client.post("/api/upload/confirm", json={"source_id": data["session_id"]})
    assert confirmed.status_code == 200, confirmed.text
    schema = client.get("/api/schema")
    assert schema.status_code == 200, schema.text
    rows, _ = _ask_rows(
        client, monkeypatch, "/api/ask",
        "SELECT overtime > worked, on_call = worked, date(day) FROM shifts ORDER BY worked",
    )
    assert rows == [[1, 1, "2026-01-02"], [0, 1, None]]


def test_upload_xls_duration_gap_is_null_and_text_fill_is_rejected(client, monkeypatch, test_engine, tmp_path):
    from app import data_loader

    _use_default_source(monkeypatch, test_engine)
    monkeypatch.setattr(data_loader, "_sessions", {})
    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))

    upload = client.post("/api/upload", files={"file": ("shifts.xls", _XLS_SHIFT_GAP)})

    assert upload.status_code == 200, upload.text
    data = upload.json()
    assert data["preview_rows"] == [
        {"worked": 129600.0}, {"worked": ""}, {"worked": 43200.0},
    ]
    confirmed = client.post("/api/upload/confirm", json={"source_id": data["session_id"]})
    assert confirmed.status_code == 200, confirmed.text

    rows, _ = _ask_rows(
        client, monkeypatch, "/api/ask",
        "SELECT COUNT(*), COUNT(worked), SUM(worked IS NULL), SUM(worked) > 0 FROM shifts",
    )
    assert rows == [[3, 2, 1, 1]]

    llm = _make_mock_llm(['{"action":"fillna","column":"worked","value":"pendiente"}'])
    with patch("app.llm_provider._llm_instance", llm):
        result = client.post("/api/upload/fix", json={
            "session_id": data["session_id"], "prompt": "Fill the empty worked time",
        })
    assert result.status_code == 422, result.text
    assert "incompatible with the existing values" in result.json()["detail"]
    schema = client.get("/api/schema")
    assert schema.status_code == 200, schema.text


def test_upload_normalizes_a_raw_biff4_xls(client, monkeypatch):
    from app import data_loader

    monkeypatch.setattr(data_loader, "_sessions", {})

    upload = client.post("/api/upload", files={"file": ("old.xls", _XLS_BIFF4)})

    assert upload.status_code == 200, upload.text
    data = upload.json()
    assert {name: column["dtype"] for name, column in data["columns_info"].items()} == {
        "worked": "VARCHAR", "day": "DATE",
    }
    assert data["preview_rows"] == [
        {"worked": 129600.0, "day": "2026-01-02T00:00:00"},
        {"worked": 43200.0, "day": ""},
    ]


def _biff_workbook(biff_version):
    def record(opcode, body):
        return struct.pack("<HH", opcode, len(body)) + body

    if biff_version == 2:
        bof = record(0x0009, struct.pack("<HH", 0x0007, 0x0010))
    else:
        bof = record(0x0209, struct.pack("<HH", 0x0000, 0x0010) + b"\x00\x00")
    cells = record(0x001e, b"\x06[h]:mm")
    cells += record(0x0004, struct.pack("<HH", 0, 0) + b"\x00\x00\x00" + b"\x01w")
    for row, value in ((1, 1.5), (2, 0.5)):
        cells += record(0x0003, struct.pack("<HH", row, 0) + b"\x00\x00\x00" + struct.pack("<d", value))
    return bof + cells + record(0x000a, b"")


@pytest.mark.parametrize("content", [_biff_workbook(2), _biff_workbook(3)], ids=["biff2", "biff3"])
def test_upload_normalizes_a_raw_biff2_and_biff3_xls(client, monkeypatch, content):
    from app import data_loader

    monkeypatch.setattr(data_loader, "_sessions", {})

    upload = client.post("/api/upload", files={"file": ("old.xls", content)})

    assert upload.status_code == 200, upload.text
    data = upload.json()
    assert {name: column["dtype"] for name, column in data["columns_info"].items()} == {"w": "VARCHAR"}
    assert data["preview_rows"] == [{"w": 129600.0}, {"w": 43200.0}]


def test_upload_xls_treats_a_literal_hour_format_as_a_number(client, monkeypatch):
    from app import data_loader

    monkeypatch.setattr(data_loader, "_sessions", {})
    content = _XLS_BIFF4.replace(b"[h]:mm", b'"[h]" ')

    upload = client.post("/api/upload", files={"file": ("literal.xls", content)})

    assert upload.status_code == 200, upload.text
    data = upload.json()
    assert {name: column["dtype"] for name, column in data["columns_info"].items()} == {
        "worked": "FLOAT", "day": "DATE",
    }
    assert data["preview_rows"] == [
        {"worked": 1.5, "day": "2026-01-02T00:00:00"},
        {"worked": 0.5, "day": ""},
    ]


def test_upload_rejects_an_xls_with_an_unreadable_cell_format(client, monkeypatch):
    from app import data_loader

    monkeypatch.setattr(data_loader, "_sessions", {})
    real_open = xlrd.open_workbook

    def open_with_broken_cell(*args, **kwargs):
        book = real_open(*args, **kwargs)
        if kwargs.get("formatting_info"):
            sheet = book.sheet_by_index(0)
            original = sheet.cell_xf_index

            def cell_xf_index(row, column):
                if (row, column) == (2, 0):
                    raise IndexError("broken format")
                return original(row, column)

            sheet.cell_xf_index = cell_xf_index
        return book

    monkeypatch.setattr(xlrd, "open_workbook", open_with_broken_cell)

    upload = client.post("/api/upload", files={"file": ("shifts.xls", _XLS_SHIFTS)})

    assert upload.status_code == 422, upload.text
    assert upload.json()["detail"] == (
        "Could not parse Excel file: Could not read .xls formats to distinguish durations from dates."
    )
    assert data_loader._sessions == {}


def _xls_durations_with_text():
    # _XLS_BIFF4 with its second data row moved down, and a text cell in its place.
    content = _XLS_BIFF4.replace(b"\x03\x00\x0f\x00\x02\x00", b"\x03\x00\x0f\x00\x03\x00")
    label = b"\x04\x00\x0b\x00\x02\x00\x00\x00\x00\x00\x00\x03N/D"
    return content[:-4] + label + content[-4:]


def _xlsx_durations_with_text():
    workbook, buffer = Workbook(), io.BytesIO()
    for value in ["worked", 1.5, "N/D", 0.5]:
        workbook.active.append([value])
    for cell in ("A2", "A4"):
        workbook.active[cell].number_format = "[h]:mm"
    workbook.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("content", [_xls_durations_with_text(), _xlsx_durations_with_text()], ids=["xls", "xlsx"])
def test_upload_excel_durations_next_to_text(client, monkeypatch, test_engine, tmp_path, content):
    from app import data_loader

    _use_default_source(monkeypatch, test_engine)
    monkeypatch.setattr(data_loader, "_sessions", {})
    monkeypatch.setattr(data_loader, "gettempdir", lambda: str(tmp_path))

    upload = client.post("/api/upload", files={"file": ("shifts.xls", content)})

    assert upload.status_code == 200, upload.text
    data = upload.json()
    assert [row["worked"] for row in data["preview_rows"]] == [129600.0, "N/D", 43200.0]
    confirmed = client.post("/api/upload/confirm", json={"source_id": data["session_id"]})
    assert confirmed.status_code == 200, confirmed.text
    schema = client.get("/api/schema")
    assert schema.status_code == 200, schema.text
    # Durations are stored in the same unit as in a column without text.
    rows, _ = _ask_rows(client, monkeypatch, "/api/ask", "SELECT CAST(worked AS TEXT) FROM shifts")
    assert rows == [["129600000000"], ["N/D"], ["43200000000"]]


@pytest.mark.parametrize("content", [_XLS_INFINITE_DATE, _XLS_INFINITE_DURATION], ids=["date", "duration"])
def test_upload_rejects_an_xls_with_an_infinite_date_or_duration(client, content):
    response = client.post("/api/upload", files={"file": ("broken.xls", content)})

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Excel column 'amount' has an infinite number, which cannot be loaded."


def test_upload_rejects_an_xls_with_an_infinite_number(client):
    # Made like _XLS_SALES: "amount" / 1.5 / infinity, which a damaged file can hold and JSON cannot.
    content = zlib.decompress(base64.b64decode(
        "eNrtWE9IVEEY/83srvsHXd+zVdBAFkEr9RJduuhLoTwl1qWowNbcQ2i7sdkhD2rZHoPAU9FF8NLF8pJGHerWITDqEATBbh27FCh00H198715ta4d"
        "XCixmN9jvvn2m++bmcf3Z9/Mm1W7ML/UUkQFehFAyY2ipkwmqEX9HxZo3HUV6/cRaq7BP4VohBxZE8Kzutdh5UPl7yIkHgdfEgU+UbuAqxjMZtLJ"
        "XUQ/7yEl1B56iAo8IEkczbyrBqaXmO5j+og1nzM9xpI7THtItyDOYdUZ7Dyqo/isbOOxONS8y2zzgSWH0YhXKoqn7wpPN4S+3OXU+N4caA3WYgHk"
        "t4F0Jp1LjReQIAcuYN1NAmt+pr5IGvnuygVI/n2rPPwb+ZwMAjNwL3KA56m4LgU8B1/bgM31Vng5mbqSvZ6ZiKkCzAlrbUnYOg7kWqKjqGfe5nC2"
        "qCRvPPz29uTIkDPMkhku0t607Wp1uLipLMg4ziOBn+OdbNHF9BbPup/5FqYJCkLqO4YaNXNilnVu82gHrXOE8c45UMYfJD7/5dRKa/6zc4j4xYHi"
        "ZGLxvTOPNnr7UbJXzyy6Rbe4f0/hqeP3Qqf9R6bN20pARFp6767+v6rHJmLM2kyVhqjQmJIxltk4Lz0NWaERkHGW2dpvX6d7ZQOeKBGVml+IwcDA"
        "wMDAwMDAwGCPQ336Sv3Zr44DIX2kCOt7nU1qJXNN8t/iNLL0TNDB9Dgy1Odwo6r4aUJI+HOJHdr494UKZ2j1HMYwwvsYqzp+6Ugoyt9nx4bWn0uh"
        "atcvVbPPv7z+DzJ3vSU="
    ))

    response = client.post("/api/upload", files={"file": ("broken.xls", content)})

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Excel column 'amount' has an infinite number, which cannot be loaded."
