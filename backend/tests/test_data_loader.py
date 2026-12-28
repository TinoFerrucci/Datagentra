"""Tests for data loader: CSV and SQLite upload, validation, correction."""
from __future__ import annotations

import io
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

from app.data_loader import (
    ValidationError,
    apply_correction,
    drop_column,
    get_engine_for_session,
    get_session,
    load_csv,
    load_sqlite,
    rename_column,
)

# ---------------------------------------------------------------------------
# CSV tests
# ---------------------------------------------------------------------------

def test_load_valid_csv(simple_csv_bytes):
    result = load_csv(simple_csv_bytes, "test.csv")
    assert result["source_type"] == "csv"
    assert "schema_analysis" in result
    assert "preview_rows" in result
    assert "columns_info" in result
    assert len(result["preview_rows"]) > 0


def test_csv_columns_info_has_dtype(simple_csv_bytes):
    result = load_csv(simple_csv_bytes, "test.csv")
    cols = result["columns_info"]
    assert "price" in cols
    assert cols["price"]["dtype"] in ("INT", "FLOAT", "VARCHAR")


def test_csv_too_many_columns_raises(wide_csv_bytes):
    with pytest.raises(ValidationError, match="30"):
        load_csv(wide_csv_bytes, "wide.csv")


def test_csv_preview_has_10_or_fewer_rows(simple_csv_bytes):
    result = load_csv(simple_csv_bytes, "test.csv")
    assert len(result["preview_rows"]) <= 10


def test_csv_session_stored(simple_csv_bytes):
    result = load_csv(simple_csv_bytes, "s.csv")
    session_id = result["session_id"]
    assert get_session(session_id) is not None


def test_csv_dtype_inference():
    df = pd.DataFrame({
        "age": [25, 30, 35],
        "score": [1.5, 2.5, 3.5],
        "date": pd.to_datetime(["2024-01-01", "2024-02-01", "2024-03-01"]),
        "name": ["Alice", "Bob", "Carol"],
    })
    buf = io.BytesIO()
    df.to_csv(buf, index=False)
    result = load_csv(buf.getvalue(), "types.csv")
    cols = result["columns_info"]
    assert cols["age"]["dtype"] in ("INT", "FLOAT")
    assert cols["score"]["dtype"] == "FLOAT"
    assert cols["name"]["dtype"] == "VARCHAR"


# ---------------------------------------------------------------------------
# SQLite tests
# ---------------------------------------------------------------------------

def test_load_valid_sqlite(simple_sqlite_bytes):
    result = load_sqlite(simple_sqlite_bytes, "test.db")
    assert result["source_type"] == "sqlite"
    assert result["table_count"] >= 1
    assert "columns_info" in result


def test_sqlite_too_many_tables_raises(many_tables_sqlite_bytes):
    with pytest.raises(ValidationError, match="20"):
        load_sqlite(many_tables_sqlite_bytes, "many.db")


def test_sqlite_too_many_columns_raises(tmp_path):
    db_path = tmp_path / "wide.db"
    conn = sqlite3.connect(str(db_path))
    cols = ", ".join(f"col_{i} TEXT" for i in range(35))
    conn.execute(f"CREATE TABLE wide_table ({cols})")
    conn.commit()
    conn.close()
    with pytest.raises(ValidationError, match="30"):
        load_sqlite(db_path.read_bytes(), "wide.db")


# ---------------------------------------------------------------------------
# Correction tests
# ---------------------------------------------------------------------------

def _make_rename_session():
    df = pd.DataFrame({"col1": [1, 2], "col2": ["a", "b"]})
    buf = io.BytesIO()
    df.to_csv(buf, index=False)
    result = load_csv(buf.getvalue(), "rename_test.csv")
    return result["session_id"]


def _mock_llm(response: str) -> MagicMock:
    mock = MagicMock()
    mock.invoke.return_value = response
    return mock


def test_correction_rename_column():
    session_id = _make_rename_session()
    llm = _mock_llm('{"action": "rename", "old_name": "col1", "new_name": "revenue"}')
    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "rename col1 to revenue")
    assert "revenue" in result["columns_info"]
    assert "col1" not in result["columns_info"]


def test_correction_rename_spanish():
    session_id = _make_rename_session()
    llm = _mock_llm('{"action": "rename", "old_name": "col1", "new_name": "ingresos"}')
    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "renombra col1 a ingresos")
    assert "ingresos" in result["columns_info"]


def test_correction_invalid_session_raises():
    with pytest.raises(ValidationError, match="not found"):
        apply_correction("nonexistent-session-id", "rename col1 to x")


def test_correction_drop_column():
    df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"], "unnamed_0": [0, 1]})
    buf = io.BytesIO()
    df.to_csv(buf, index=False)
    result = load_csv(buf.getvalue(), "drop_test.csv")
    session_id = result["session_id"]
    llm = _mock_llm('{"action": "drop", "column": "unnamed_0"}')
    with patch("app.llm_provider._llm_instance", llm):
        result2 = apply_correction(session_id, "elimina columna unnamed_0")
    assert "unnamed_0" not in result2["columns_info"]


# ---------------------------------------------------------------------------
# Temporary database reuse
# ---------------------------------------------------------------------------

_TO_SQL = pd.DataFrame.to_sql


@pytest.fixture
def csv_session(tmp_path, monkeypatch):
    monkeypatch.setattr("app.data_loader.gettempdir", lambda: str(tmp_path))
    return _make_rename_session()


def _spy_to_sql(side_effect=_TO_SQL):
    return patch.object(pd.DataFrame, "to_sql", autospec=True, side_effect=side_effect)


def _columns(session_id: str) -> list[str]:
    engine = get_engine_for_session(session_id)
    try:
        return [c["name"] for c in sa_inspect(engine).get_columns("rename_test")]
    finally:
        engine.dispose()


def test_temp_database_is_written_once(csv_session):
    with _spy_to_sql() as to_sql:
        assert _columns(csv_session) == ["col1", "col2"]
        assert _columns(csv_session) == ["col1", "col2"]
    assert to_sql.call_count == 1


@pytest.mark.parametrize(("change", "expected"), [
    (lambda s: rename_column(s, "col1", "revenue"), ["revenue", "col2"]),
    (lambda s: drop_column(s, "col1"), ["col2"]),
    (lambda s: apply_correction(s, "rename col1 to total"), ["total", "col2"]),
], ids=["rename_column", "drop_column", "apply_correction"])
def test_temp_database_is_rewritten_after_a_change(csv_session, change, expected):
    assert _columns(csv_session) == ["col1", "col2"]
    llm = _mock_llm('{"action": "rename", "old_name": "col1", "new_name": "total"}')
    with patch("app.llm_provider._llm_instance", llm):
        change(csv_session)
    assert _columns(csv_session) == expected


def test_temp_database_is_recreated_when_the_file_is_gone(csv_session):
    _columns(csv_session)
    Path(get_session(csv_session)["db_path"]).unlink()
    assert _columns(csv_session) == ["col1", "col2"]


def test_failed_write_is_retried(csv_session):
    _columns(csv_session)
    Path(get_session(csv_session)["db_path"]).unlink()
    with _spy_to_sql(side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            get_engine_for_session(csv_session)
    assert _columns(csv_session) == ["col1", "col2"]


def test_simultaneous_calls_write_once(csv_session):
    writes = []
    overlapped = threading.Event()

    def slow_to_sql(df, *args, **kwargs):
        writes.append(1)
        if len(writes) == 1:
            # Gives the other thread the chance to start a second write.
            overlapped.wait(timeout=0.5)
        else:
            overlapped.set()
        return _TO_SQL(df, *args, **kwargs)

    with _spy_to_sql(side_effect=slow_to_sql), ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_columns, [csv_session, csv_session]))
    assert results == [["col1", "col2"]] * 2
    assert len(writes) == 1


def test_query_during_a_rewrite_sees_the_previous_table(csv_session):
    reader = get_engine_for_session(csv_session)
    seen = []

    def read_then_insert(table, conn, keys, data_iter):
        with reader.connect() as other:
            seen.extend(tuple(r) for r in other.execute(text("SELECT * FROM rename_test")))
        conn.execute(table.table.insert(), [dict(zip(keys, row, strict=True)) for row in data_iter])

    def probing_to_sql(df, *args, **kwargs):
        return _TO_SQL(df, *args, method=read_then_insert, **kwargs)

    rename_column(csv_session, "col1", "revenue")
    with _spy_to_sql(side_effect=probing_to_sql):
        get_engine_for_session(csv_session).dispose()
    reader.dispose()
    assert seen == [(1, "a"), (2, "b")]
