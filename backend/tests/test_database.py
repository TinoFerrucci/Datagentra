"""Tests for database engines and DDL helpers."""
from __future__ import annotations

import logging
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects.mysql import pymysql
from sqlalchemy.dialects.postgresql import psycopg2

from app.database import (
    _make_readonly_engine,
    build_db_url,
    get_external_engine,
    get_schema_ddl,
    get_schema_info,
    register_external_connection,
    remove_external_connection,
)


@pytest.fixture
def mem_engine():
    """Writable in-memory SQLite with sample data."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    with engine.connect() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE)"))
        conn.execute(text("INSERT INTO users VALUES (1, 'Alice', 'alice@test.com')"))
        conn.execute(text("INSERT INTO users VALUES (2, 'Bob', 'bob@test.com')"))
        conn.commit()
    return engine


def _make_preloaded_readonly() -> tuple:
    """Return (rw_engine, ro_engine) sharing same in-memory file via URI."""
    import tempfile
    # Use file-based SQLite so both engines share the same data
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    path = tmp.name

    rw = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    ro = _make_readonly_engine(f"sqlite:///{path}")
    return rw, ro, path


def test_readonly_engine_blocks_insert():
    rw, ro, _ = _make_preloaded_readonly()
    with rw.connect() as conn:
        conn.execute(text("CREATE TABLE t (id INTEGER)"))
        conn.commit()
    with pytest.raises(PermissionError, match="INSERT"):
        with ro.connect() as conn:
            conn.execute(text("INSERT INTO t VALUES (1)"))


def test_readonly_engine_blocks_update():
    rw, ro, _ = _make_preloaded_readonly()
    with rw.connect() as conn:
        conn.execute(text("CREATE TABLE t2 (id INTEGER, val TEXT)"))
        conn.commit()
    with pytest.raises(PermissionError, match="UPDATE"):
        with ro.connect() as conn:
            conn.execute(text("UPDATE t2 SET val='x' WHERE id=1"))


def test_readonly_engine_blocks_delete():
    rw, ro, _ = _make_preloaded_readonly()
    with rw.connect() as conn:
        conn.execute(text("CREATE TABLE t3 (id INTEGER)"))
        conn.commit()
    with pytest.raises(PermissionError, match="DELETE"):
        with ro.connect() as conn:
            conn.execute(text("DELETE FROM t3 WHERE id=1"))


def test_readonly_engine_blocks_drop():
    rw, ro, _ = _make_preloaded_readonly()
    with rw.connect() as conn:
        conn.execute(text("CREATE TABLE t4 (id INTEGER)"))
        conn.commit()
    with pytest.raises(PermissionError, match="DROP"):
        with ro.connect() as conn:
            conn.execute(text("DROP TABLE t4"))


def test_readonly_engine_allows_select():
    rw, ro, _ = _make_preloaded_readonly()
    with rw.connect() as conn:
        conn.execute(text("CREATE TABLE t5 (id INTEGER, name TEXT)"))
        conn.execute(text("INSERT INTO t5 VALUES (1, 'hello')"))
        conn.commit()
    with ro.connect() as conn:
        result = conn.execute(text("SELECT * FROM t5"))
        rows = result.fetchall()
    assert len(rows) == 1


def test_get_schema_ddl_returns_table_info(mem_engine):
    ddl = get_schema_ddl(mem_engine)
    assert "users" in ddl


def test_get_schema_info_returns_row_count(mem_engine):
    info = get_schema_info(mem_engine)
    assert "users" in info
    assert info["users"]["row_count"] == 2
    assert len(info["users"]["columns"]) == 3


def _add_table_with_two_rows(engine, name: str) -> None:
    quoted = '"' + name.replace('"', '""') + '"'
    with engine.connect() as conn:
        conn.exec_driver_sql(f"CREATE TABLE {quoted} (id INTEGER)")
        conn.exec_driver_sql(f"INSERT INTO {quoted} VALUES (1), (2)")
        conn.commit()


@pytest.mark.parametrize(
    "name",
    ['say "hi"', 'x"; COMMIT; DROP TABLE users; --', "Orders", "order items", "100% done", "%s", "a:b", "select", "returning"],
)
def test_get_schema_info_counts_rows_whatever_the_table_name(mem_engine, name):
    _add_table_with_two_rows(mem_engine, name)

    info = get_schema_info(mem_engine)

    assert info[name]["row_count"] == 2
    assert info["users"]["row_count"] == 2


def test_get_schema_info_escapes_table_name_as_one_identifier(mem_engine):
    _add_table_with_two_rows(mem_engine, 'x"; COMMIT; DROP TABLE users; --')
    statements = []

    @event.listens_for(mem_engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    get_schema_info(mem_engine)

    counts = [s for s in statements if s.lower().startswith("select count(*)")]
    assert len(counts) == 2
    assert any(s.endswith('FROM "x""; COMMIT; DROP TABLE users; --"') for s in counts)


@pytest.mark.parametrize(
    ("dialect", "name", "identifier"),
    [
        (psycopg2.dialect(), 'x"; COMMIT; --', '"x""; COMMIT; --"'),
        (psycopg2.dialect(), "lateral", '"lateral"'),
        (pymysql.dialect(), "x`; COMMIT; --", "`x``; COMMIT; --`"),
        (pymysql.dialect(), 'say "hi"', '`say "hi"`'),
    ],
)
def test_get_schema_info_quotes_table_name_for_each_dialect(mem_engine, dialect, name, identifier):
    _add_table_with_two_rows(mem_engine, name)
    compiled = []

    @event.listens_for(mem_engine, "before_execute")
    def _capture(conn, clauseelement, multiparams, params, execution_options):
        if not isinstance(clauseelement, str):
            compiled.append(str(clauseelement.compile(dialect=dialect)))

    get_schema_info(mem_engine)

    assert any(s.endswith(f"FROM {identifier}") for s in compiled)


@pytest.mark.parametrize(
    ("db_type", "driver", "port", "database_key"),
    [("postgres", "psycopg2", 15432, "dbname"), ("mysql", "pymysql", 13306, "database")],
)
@pytest.mark.parametrize(
    ("user", "password"),
    [
        pytest.param("analyst", "plain-password", id="plain"),
        pytest.param("analyst", "literal%40password", id="literal-percent-escape"),
        pytest.param("analyst", "p@ss/word", id="password-delimiters"),
        pytest.param("josé @/:?#%+", "contraseña :?#%+", id="special-credentials"),
    ],
)
@pytest.mark.parametrize(
    ("host", "driver_host"),
    [
        pytest.param("db.example.test", "db.example.test", id="hostname"),
        pytest.param("[::1]", "::1", id="bracketed-ipv6"),
    ],
)
def test_external_connection_passes_credentials_to_driver(
    db_type, driver, port, database_key, user, password, host, driver_host
):
    conn_id = "test-external-db"
    database = "analytics"
    try:
        # Only schema inspection needs a live connection.
        with patch("sqlalchemy.inspect") as inspect:
            inspect.return_value.get_table_names.return_value = []
            connection = register_external_connection(conn_id, db_type, host, port, database, user, password, "Analytics")

        assert connection["host"] == host

        engine = get_external_engine(conn_id)
        assert engine is not None
        assert engine.dialect.driver == driver
        args, kwargs = engine.dialect.create_connect_args(engine.url)
        assert not args
        assert kwargs["host"] == driver_host
        assert kwargs["port"] == port
        assert kwargs[database_key] == database
        assert kwargs["user"] == user
        assert kwargs["password"] == password
    finally:
        remove_external_connection(conn_id)


def test_build_db_url_rejects_unsupported_db_type():
    with pytest.raises(ValueError, match="Unsupported db_type: oracle"):
        build_db_url("oracle", "db.example.test", 1521, "analytics", "analyst", "password")


@pytest.mark.parametrize("url_kind", ["built", "string"])
def test_readonly_engine_redacts_password_in_logs(caplog, monkeypatch, url_kind):
    password = "private-test-password"
    if url_kind == "built":
        url = build_db_url("postgres", "db.example.test", 5432, "analytics", "analyst", password)
    else:
        url = f"postgresql+psycopg2://analyst:{password}@db.example.test:5432/analytics"

    monkeypatch.setattr(logging.getLogger("datagentra"), "propagate", True)
    with caplog.at_level(logging.DEBUG, logger="datagentra.database"):
        engine = _make_readonly_engine(url)
        try:
            with pytest.raises(PermissionError, match="DELETE"):
                engine.dispatch.before_cursor_execute(None, None, "DELETE FROM users", (), None, False)
        finally:
            engine.dispose()

    redacted_url = "postgresql+psycopg2://analyst:***@db.example.test:5432/analytics"
    assert f"Read-only engine created | url={redacted_url}" in caplog.messages
    assert f"Write blocked on read-only engine | op=DELETE | url={redacted_url}" in caplog.messages
    assert password not in caplog.text
