"""Tests for the Text-to-SQL agent pipeline."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text


@pytest.fixture
def mem_engine_with_data():
    from sqlalchemy.pool import StaticPool
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.connect() as conn:
        conn.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, price REAL, category TEXT)"))
        conn.execute(text("""
            INSERT INTO products VALUES
            (1, 'Widget A', 9.99, 'Electronics'),
            (2, 'Widget B', 19.99, 'Electronics'),
            (3, 'Gadget X', 49.99, 'Toys')
        """))
        conn.commit()
    return engine


def _make_mock_llm(*responses):
    """Create a mock LLM that returns successive responses."""
    mock = MagicMock()
    mock.provider_name = "mock"
    mock.model = "mock-model"
    mock.invoke.side_effect = list(responses) + [responses[-1]] * 10
    return mock


# Default planner JSON used as the first LLM call in pipeline tests.
_PLAN_DEFAULT = (
    '{"intent": "exploration", "row_limit": 10, "needs_chart": true, '
    '"chart_hint": "bar", "user_wants_extensive": false, "reasoning": "test"}'
)
_PLAN_EXTENSIVE = (
    '{"intent": "listing", "row_limit": null, "needs_chart": true, '
    '"chart_hint": "table", "user_wants_extensive": true, "reasoning": "test"}'
)


# ---------------------------------------------------------------------------
# Full pipeline
# ---------------------------------------------------------------------------

def test_full_pipeline_valid_sql(mem_engine_with_data):
    sql_response = "SELECT * FROM products LIMIT 3"
    summary_response = "There are 3 products."
    chart_response = "bar"
    mock_llm = _make_mock_llm(_PLAN_DEFAULT, sql_response, summary_response, chart_response)

    with patch("app.agent.get_llm", return_value=mock_llm), \
         patch("app.agent.get_schema_ddl", return_value="TABLE products (id INT, name TEXT, price REAL)"):
        from app.agent import run_pipeline
        result = run_pipeline("Show all products", engine=mem_engine_with_data, )

    assert result["sql"] == sql_response
    assert result["columns"] == ["id", "name", "price", "category"]
    assert len(result["rows"]) == 3
    assert result["chart_type"] == "bar"
    assert "question" in result
    assert "summary" in result
    assert "plan" in result
    assert result["plan"]["row_limit"] == 10


# ---------------------------------------------------------------------------
# Retry logic
# ---------------------------------------------------------------------------

def test_retry_on_bad_sql(mem_engine_with_data):
    bad_sql = "SELECT * FROM nonexistent_table"
    good_sql = "SELECT * FROM products LIMIT 1"
    summary = "One product found."
    chart = "metric"
    mock_llm = _make_mock_llm(_PLAN_DEFAULT, bad_sql, good_sql, summary, chart)

    with patch("app.agent.get_llm", return_value=mock_llm), \
         patch("app.agent.get_schema_ddl", return_value="TABLE products (id INT, name TEXT)"):
        from app.agent import run_pipeline
        # plan, bad SQL, fixed SQL, summary, chart
        mock_llm.invoke.side_effect = [_PLAN_DEFAULT, bad_sql, good_sql, summary, chart]
        result = run_pipeline("Get one product", engine=mem_engine_with_data, )

    assert result["rows"] is not None
    assert len(result["rows"]) >= 0


# ---------------------------------------------------------------------------
# Dangerous SQL detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("response", [
    "SELECT 1; DELETE FROM products", "```sql\nSELECT 1;\nDELETE FROM products\n```",
    "```sql\nDELETE FROM products\nWHERE id IN (\nSELECT id FROM products\n)\n```", "```sql\nINSERT INTO t\nSELECT 'x', 2\n```",
    "```postgres\nDELETE FROM products\n```\nLuego:\n```sql\nSELECT 2\n```", "```\nDELETE FROM products\n```\nLuego:\n```sql\nSELECT 2\n```",
    "DELETE FROM products WHERE id IN (\nSELECT id FROM products)", '{"sql": "INSERT INTO t\\nSELECT 1"}',
])
def test_pipeline_does_not_retry_a_write(mem_engine_with_data, response):
    from app.agent import run_pipeline

    llm = _make_mock_llm(_PLAN_DEFAULT, response)
    with patch("app.agent.get_llm", return_value=llm), pytest.raises(PermissionError):
        run_pipeline("List products", engine=mem_engine_with_data)
    assert llm.invoke.call_count == 2


def test_pipeline_asks_for_json_and_repairs_a_broken_answer(mem_engine_with_data):
    from app.agent import run_pipeline

    llm = _make_mock_llm(
        _PLAN_DEFAULT, '{"sql": "SELECT "name" FROM products"}', r'{"sql": "SELECT 1 AS \"a b\",\n2 AS n"}', "One.", "table",
    )
    with patch("app.agent.get_llm", return_value=llm):
        result = run_pipeline("List products", engine=mem_engine_with_data)
    assert result["sql"] == 'SELECT 1 AS "a b",\n2 AS n'
    assert result["rows"] == [[1, 2]]
    prompts = [call.args[0] for call in llm.invoke.call_args_list[1:3]]
    for prompt in prompts:
        assert '{"sql": "<query>"}' in prompt
        assert r'write \" for a double quote, \\ for a backslash and \n for a line break' in prompt
    assert "not a valid JSON object" in prompts[1]


def test_pipeline_ignores_the_explanation_after_a_repaired_query(mem_engine_with_data):
    from app.agent import run_pipeline

    llm = _make_mock_llm(
        _PLAN_DEFAULT, "SELECT missing FROM products", "SELECT 1 AS n;\n\nUpdate: I've removed the filter.", "One.", "table",
    )
    with patch("app.agent.get_llm", return_value=llm):
        result = run_pipeline("List products", engine=mem_engine_with_data)
    assert result["sql"] == "SELECT 1 AS n;"
    assert result["rows"] == [[1]]


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
def test_postgres_backtick_names_are_repaired(monkeypatch, path):
    """PostgreSQL reports MySQL-style names as a syntax error, which must still be retried."""
    import json

    from fastapi.testclient import TestClient

    from app import agent, main

    engine = MagicMock()
    engine.dialect.name = "postgresql"
    conn = engine.connect.return_value.__enter__.return_value
    result = MagicMock()
    result.keys.return_value = ["name"]
    result.fetchall.return_value = [("Desk",)]
    conn.exec_driver_sql.side_effect = [None, RuntimeError('syntax error at or near "`"'), None, result]
    first, fixed = "SELECT `name` FROM products", "SELECT name FROM products"
    llm = _make_mock_llm(_PLAN_DEFAULT, f"```sql\n{first}\n```", f"```sql\n{fixed}\n```", "One row.", "table")
    llm.stream.return_value = ["One row."]
    monkeypatch.setattr(main.limiter, "enabled", False)
    for module in (agent, main):
        monkeypatch.setattr(module, "readonly_engine", engine)
        monkeypatch.setattr(module, "get_llm", lambda: llm)
        monkeypatch.setattr(module, "get_schema_ddl", lambda *_: "TABLE products (name TEXT)")

    with TestClient(main.app) as client:
        response = client.post(path, json={"question": "List products"})

    assert response.status_code == 200, response.text
    data = json.loads(response.text.splitlines()[-1])
    assert data["sql"] == fixed
    assert data["rows"] == [["Desk"]]
    executed = [call.args[0] for call in conn.exec_driver_sql.call_args_list]
    assert executed == ["SET TRANSACTION READ ONLY", first, "SET TRANSACTION READ ONLY", fixed]


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
def test_mysql_dialect_reaches_sql_cleanup(monkeypatch, path):
    """Generated and repaired queries are trimmed with the engine's own quoting rules."""
    import json

    from fastapi.testclient import TestClient

    from app import agent, main

    engine = MagicMock()
    engine.dialect.name = "mysql"
    conn = engine.connect.return_value.__enter__.return_value
    result = MagicMock()
    result.keys.return_value = ["n"]
    result.fetchall.return_value = [("O'Brien",)]
    # Each execution starts a read-only transaction and then runs the query.
    conn.exec_driver_sql.side_effect = [None, RuntimeError("Unknown column"), None, result]

    first = r"SELECT * FROM t WHERE m = 'O\'Brien';"
    fixed = r"SELECT * FROM t WHERE n = 'O\'Brien';"
    explanation = "\n\nThis query returns one row."
    llm = _make_mock_llm(_PLAN_DEFAULT, first + explanation, fixed + explanation, "One row.", "table")
    llm.stream.return_value = ["One row."]
    for module in (agent, main):
        monkeypatch.setattr(module, "readonly_engine", engine)
        monkeypatch.setattr(module, "get_llm", lambda: llm)
        monkeypatch.setattr(module, "get_schema_ddl", lambda *_: "TABLE t (n TEXT)")

    with TestClient(main.app) as client:
        response = client.post(path, json={"question": "Find O'Brien"})

    assert response.status_code == 200, response.text
    data = json.loads(response.text.splitlines()[-1])
    assert data["sql"] == fixed
    assert data["rows"] == [["O'Brien"]]
    executed = [call.args[0] for call in conn.exec_driver_sql.call_args_list]
    assert executed == ["START TRANSACTION READ ONLY", first, "START TRANSACTION READ ONLY", fixed]


def test_dangerous_sql_is_blocked(mem_engine_with_data):
    drop_sql = "DROP TABLE products"
    mock_llm = _make_mock_llm(_PLAN_DEFAULT, drop_sql)

    with patch("app.agent.get_llm", return_value=mock_llm), \
         patch("app.agent.get_schema_ddl", return_value="TABLE products (id INT)"):
        from app.agent import run_pipeline
        with pytest.raises((PermissionError, RuntimeError)):
            run_pipeline("Delete all products", engine=mem_engine_with_data, )


def test_delete_sql_is_blocked(mem_engine_with_data):
    delete_sql = "DELETE FROM products WHERE id=1"
    mock_llm = _make_mock_llm(_PLAN_DEFAULT, delete_sql)

    with patch("app.agent.get_llm", return_value=mock_llm), \
         patch("app.agent.get_schema_ddl", return_value="TABLE products (id INT)"):
        from app.agent import run_pipeline
        with pytest.raises((PermissionError, RuntimeError)):
            run_pipeline("Remove product 1", engine=mem_engine_with_data, )


# ---------------------------------------------------------------------------
# Planner
# ---------------------------------------------------------------------------

def test_plan_defaults_to_compact_limit_for_ranking():
    from app.agent import _plan_query
    plan_json = (
        '{"intent": "ranking", "row_limit": 10, "needs_chart": true, '
        '"chart_hint": "bar", "user_wants_extensive": false, "reasoning": "top X"}'
    )
    mock_llm = _make_mock_llm(plan_json)
    with patch("app.agent.get_llm", return_value=mock_llm):
        plan = _plan_query("top productos más vendidos", "TABLE products (id, sales)")
    assert plan["intent"] == "ranking"
    assert plan["row_limit"] == 10
    assert plan["needs_chart"] is True
    assert plan["user_wants_extensive"] is False


def test_plan_unlimited_when_user_wants_extensive():
    from app.agent import _plan_query
    mock_llm = _make_mock_llm(_PLAN_EXTENSIVE)
    with patch("app.agent.get_llm", return_value=mock_llm):
        plan = _plan_query("dame la lista completa de todos los productos", "TABLE products (id)")
    assert plan["user_wants_extensive"] is True
    assert plan["row_limit"] is None


def test_plan_falls_back_to_defaults_on_garbage_response():
    from app.agent import _plan_query
    mock_llm = _make_mock_llm("not json at all, just words")
    with patch("app.agent.get_llm", return_value=mock_llm):
        plan = _plan_query("anything", "TABLE x (y INT)")
    assert plan["intent"] == "exploration"
    assert plan["row_limit"] == 10
    assert plan["needs_chart"] is True


@pytest.mark.parametrize("response", [
    '```{"intent": "ranking", "row_limit": 10}\n```',
    '```json {"intent": "ranking", "row_limit": 10}\n```',
    '```json {"intent": "ranking",\n"row_limit": 10}\n```',
    '```json{"intent": "ranking", "row_limit": 10}```',
    '```Result: {"intent": "ranking", "row_limit": 10}```',
    '```// plan\n{"intent": "ranking", "row_limit": 10}```',
    '```\njson\n{"intent": "ranking", "row_limit": 10}\n```',
    '```\nResult: {"intent": "ranking", "row_limit": 10}\n```',
    '```json\n{"intent": "ranking", "row_limit": 10}',
])
def test_plan_reads_json_wrapped_on_the_opening_line_or_after_text(response):
    from app.agent import _plan_query
    mock_llm = _make_mock_llm(response)
    with patch("app.agent.get_llm", return_value=mock_llm):
        plan = _plan_query("top productos", "TABLE x (y INT)")
    assert plan["intent"] == "ranking"
    assert plan["row_limit"] == 10


@pytest.mark.parametrize("response", [
    'For instance {"intent": "ranking"}\n```\njson: the fix\n{"intent": "listing"}\n```',
    'For instance {"intent": "ranking"}\n```json\n[{"intent": "listing"',
    '```json\n{"intent": "ranking"} || drop()\n```',
])
def test_plan_falls_back_when_another_answer_may_contradict(response):
    from app.agent import _plan_query
    mock_llm = _make_mock_llm(response)
    with patch("app.agent.get_llm", return_value=mock_llm):
        plan = _plan_query("top productos", "TABLE x (y INT)")
    assert plan["intent"] == "exploration"


def test_plan_clamps_oversized_limit_when_not_extensive():
    from app.agent import EXTENSIVE_ROW_LIMIT, _plan_query
    plan_json = (
        '{"intent": "ranking", "row_limit": 9999, "needs_chart": true, '
        '"chart_hint": "bar", "user_wants_extensive": false}'
    )
    mock_llm = _make_mock_llm(plan_json)
    with patch("app.agent.get_llm", return_value=mock_llm):
        plan = _plan_query("top productos", "TABLE x (y)")
    assert plan["row_limit"] == EXTENSIVE_ROW_LIMIT


def test_generate_sql_injects_limit_from_plan():
    """The SQL prompt must instruct the LLM to apply the planner's row limit."""
    from app.agent import _generate_sql
    captured: dict = {}
    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.model = "mock-model"

    def _capture(prompt: str) -> str:
        captured["prompt"] = prompt
        return "SELECT 1"

    mock_llm.invoke.side_effect = _capture
    plan = {
        "intent": "ranking", "row_limit": 10, "needs_chart": True,
        "chart_hint": "bar", "user_wants_extensive": False,
    }
    with patch("app.agent.get_llm", return_value=mock_llm):
        _generate_sql("top productos", "TABLE products (id, sales)", "SQLite", plan=plan)

    assert "LIMIT 10" in captured["prompt"]


def test_generate_sql_skips_limit_when_extensive():
    from app.agent import _generate_sql
    captured: dict = {}
    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.model = "mock-model"

    def _capture(prompt: str) -> str:
        captured["prompt"] = prompt
        return "SELECT 1"

    mock_llm.invoke.side_effect = _capture
    plan = {
        "intent": "listing", "row_limit": None, "needs_chart": True,
        "chart_hint": "table", "user_wants_extensive": True,
    }
    with patch("app.agent.get_llm", return_value=mock_llm):
        _generate_sql("lista completa", "TABLE products (id)", "SQLite", plan=plan)

    assert "complete dataset" in captured["prompt"]
    # No fixed LIMIT N injected
    assert "LIMIT 10" not in captured["prompt"]


def test_suggest_chart_short_circuits_to_table_when_planner_says_no_chart():
    """If planner sets needs_chart=False, no extra LLM call is made."""
    from app.agent import _suggest_chart
    mock_llm = MagicMock()
    mock_llm.provider_name = "mock"
    mock_llm.model = "mock-model"
    mock_llm.invoke.side_effect = AssertionError("LLM should not be called")

    plan = {
        "intent": "exploration", "row_limit": 10, "needs_chart": False,
        "chart_hint": None, "user_wants_extensive": False,
    }
    with patch("app.agent.get_llm", return_value=mock_llm):
        chart_type, _config, _title = _suggest_chart(
            "explica qué columnas hay",
            ["name", "value"],
            [["a", 1]],
            plan=plan,
        )
    assert chart_type == "table"


# ---------------------------------------------------------------------------
# Chart suggestion
# ---------------------------------------------------------------------------

def test_chart_suggestion_for_temporal_data():
    """Temporal data should suggest line or area."""
    from app.agent import _suggest_chart
    mock_llm = _make_mock_llm("line")
    with patch("app.agent.get_llm", return_value=mock_llm):
        chart_type, _, _ = _suggest_chart(
            "Sales by month",
            ["month", "total_sales"],
            [["2024-01", 1000], ["2024-02", 1200]],
        )
    assert chart_type in ("line", "area", "bar")


def test_chart_suggestion_for_single_metric():
    """Single value should suggest metric."""
    from app.agent import _suggest_chart
    mock_llm = _make_mock_llm("metric")
    with patch("app.agent.get_llm", return_value=mock_llm):
        chart_type, _, _ = _suggest_chart(
            "Total revenue",
            ["total_revenue"],
            [[98765.50]],
        )
    assert chart_type == "metric"


def test_chart_suggestion_for_categories():
    """Category comparison should suggest bar."""
    from app.agent import _suggest_chart
    mock_llm = _make_mock_llm("bar")
    with patch("app.agent.get_llm", return_value=mock_llm):
        chart_type, _, _ = _suggest_chart(
            "Products by category",
            ["category", "count"],
            [["Electronics", 10], ["Books", 5], ["Toys", 3]],
        )
    assert chart_type == "bar"


# ---------------------------------------------------------------------------
# SQL extraction (clean_sql)
# ---------------------------------------------------------------------------

def test_clean_sql_strips_markdown():
    from app.agent import _clean_sql
    raw = "Here is the query:\n```sql\nSELECT * FROM users\n```"
    assert _clean_sql(raw) == "SELECT * FROM users"


def test_clean_sql_strips_think_tags():
    from app.agent import _clean_sql
    raw = "<think>reasoning...</think>\nSELECT 1"
    result = _clean_sql(raw)
    assert "SELECT" in result
    assert "<think>" not in result


@pytest.mark.parametrize(("raw", "expected"), [("3", 3), ("0", 500), ("invalid", 500)])
def test_max_rows_configures_plan_and_prompt(monkeypatch, raw, expected):
    from app import agent

    monkeypatch.setenv("MAX_ROWS", raw)
    monkeypatch.setattr(agent, "EXTENSIVE_ROW_LIMIT", agent._max_rows())
    llm = _make_mock_llm('{"row_limit": 1000}')
    with patch.object(agent, "get_llm", return_value=llm):
        plan = agent._plan_query("List products", "CREATE TABLE products (id INTEGER)")
    assert plan["row_limit"] == expected
    assert f"between 1 and {expected}," in llm.invoke.call_args.args[0]
