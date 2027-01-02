import asyncio
import json
import threading
from unittest.mock import Mock

import httpx
import pytest
from openai import RateLimitError

from app import agent, conversations

PLAN = '{"needs_multiple_queries": true, "needs_chart": false, "first_query_title": "Product name"}'
FIRST = "SELECT name FROM products WHERE id = 1"
NEXT = '{"done": false, "title": "Price", "objective": "Price of Widget A"}'
SECOND = "SELECT price FROM products WHERE name = 'Widget A'"
STOP = '{"done": true}'
MULTI_PLAN = '{"intent": "listing", "needs_multiple_queries": true, "needs_chart": false}'
BAD = "SELECT missing FROM products"
BAD_FIX = "SELECT still_missing FROM products"
FAILING = (BAD, BAD_FIX, "SELECT last_missing FROM products")  # A query and its two repairs.
ALTERNATIVE = '{"done": false, "title": "Price from orders", "objective": "Calculate price using orders", "replace_failed": true}'
CONTINUE = '{"done": false, "title": "Price", "objective": "Fetch the price", "replace_failed": false}'
QUESTION = "Compare product and price"
RATE_LIMIT = RateLimitError(
    "Rate limited.", response=httpx.Response(429, request=httpx.Request("POST", "https://llm.test")), body=None
)


@pytest.fixture
def ask(test_app, test_engine, mock_llm, monkeypatch):
    from app import llm_provider, main

    monkeypatch.setattr(main.limiter, "enabled", False)
    for module in (main, agent):
        monkeypatch.setattr(module, "readonly_engine", test_engine)
    for module in (main, agent, llm_provider):
        monkeypatch.setattr(module, "get_llm", lambda: mock_llm)
    monkeypatch.setattr(agent, "MAX_QUERIES", 5)
    mock_llm.stream = Mock(side_effect=lambda prompt: iter([mock_llm.invoke(prompt)]))

    def post(*answers, stream=False):
        # The answers in order, or one function that answers according to the prompt.
        mock_llm.invoke = Mock(side_effect=answers[0] if callable(answers[0]) else answers)
        url = "/api/ask/stream" if stream else "/api/ask"
        response = test_app.post(url, json={"question": QUESTION})
        # A model can give the same answer to the same prompt, so asking twice would waste an attempt.
        prompts = [call.args[0] for call in mock_llm.invoke.call_args_list]
        assert len(prompts) == len(set(prompts))
        if stream:
            return [json.loads(line) for line in response.iter_lines()]
        return response

    return post


def test_single_query(ask, mock_llm):
    answers = ('{"needs_multiple_queries": "true", "needs_chart": false}', FIRST, "Answer")
    result = ask(*answers).json()
    assert mock_llm.invoke.call_count == 3
    assert result["plan"]["needs_multiple_queries"] is False
    assert "queries" not in result
    events = ask(*answers, stream=True)
    assert mock_llm.invoke.call_count == 3
    mock_llm.stream.assert_called_once()
    kinds = [e["event"] for e in events]
    assert kinds[:3] == ["plan", "sql", "data"]
    assert sorted(kinds[3:-1]) == ["chart", "summary_chunk"]
    assert kinds[-1] == "done"
    assert events[-1]["chart_type"] == "table"
    assert all("query_index" not in e and "queries" not in e for e in events)


@pytest.mark.parametrize("stream", [False, True])
def test_follow_up_and_history(ask, mock_llm, monkeypatch, stream):
    from app import data_loader, main

    session_id = "53662eb3-87d6-4d6f-acba-1242545c00d1"
    monkeypatch.setattr(main, "_active_source", {"id": session_id, "type": "csv"})
    monkeypatch.setattr(data_loader, "_sessions", {session_id: {"filename": "products.csv"}})
    monkeypatch.setattr(data_loader, "get_engine_for_session", lambda _: agent.readonly_engine)

    response = ask(PLAN, FIRST, NEXT, SECOND, STOP, "Combined", stream=stream)
    if stream:
        mock_llm.stream.assert_called_once()
        for kind in ("sql", "data", "chart"):
            events = [e for e in response if e["event"] == kind]
            assert [e["query_index"] for e in events] == [0, 1]
            assert events[0]["query_title"] == "Product name"
            assert events[1]["query_title"] == "Price"
        result = response[-1]
        assert result["event"] == "done"
    else:
        result = response.json()
    prompts = [call.args[0] for call in mock_llm.invoke.call_args_list]
    assert len(prompts) == 6
    assert "Product name" in prompts[1]
    assert result["queries"][0]["title"] == result["chart_title"] == "Product name"
    assert "Widget A" in prompts[2] and FIRST in prompts[2]
    assert "Price of Widget A" in prompts[3]
    assert "Widget A" in prompts[-1] and "9.99" in prompts[-1]
    assert result["rows"] == [["Widget A"]]
    assert [q["rows"] for q in result["queries"]] == [result["rows"], [[9.99]]]
    assert result["source"] == session_id
    assert result["source_name"] == "products.csv"
    data_loader.delete_session(session_id)
    stored = conversations.get_conversation(result["conversation_id"])["messages"][-1]["response"]
    assert stored["source"] == session_id
    assert stored["source_name"] == "products.csv"
    history = conversations.get_recent_history(result["conversation_id"])
    assert FIRST in history[-1]["sql"] and SECOND in history[-1]["sql"]


@pytest.mark.parametrize("decision", [
    f"```json\n{NEXT}\n```",
    f"Next step:\n```JSON\n{NEXT}\n```\nThe price is still missing.",
    f"<think>Check {{price}}.</think>\n```\n{NEXT}\n```",
    f"Another query is needed. {NEXT} This will fetch the price.",
    f'```{NEXT}\n```',
    f'```json {NEXT}\n```',
    f'```json{NEXT}```',
    f'```Result: {NEXT}```',
    f'```// next query\n{NEXT}\n```',
    f'```\nResult: {NEXT}\n```',
])
@pytest.mark.parametrize("stream", [False, True])
def test_wrapped_decision(ask, decision, stream):
    response = ask(PLAN, FIRST, decision, SECOND, STOP, "Combined", stream=stream)
    if stream:
        assert [e["query_index"] for e in response if e["event"] == "data"] == [0, 1]
    result = final_result(response, stream)
    assert [q["sql"] for q in result["queries"]] == [FIRST, SECOND]


@pytest.mark.parametrize("decision, queries", [
    # Only the object with "done" is a decision.
    (f'{NEXT}\n```Result: {{"rows": 1}}```', 2),
    (f'{NEXT}\n```Wrong: {STOP}```', 2),
    (f'{NEXT}\n```Result: {STOP}```', 1),
    (f'{NEXT.replace("false", "0")}\n```Result: {NEXT}```', 1),
    (f'{STOP}\n```Result: {NEXT}```', 1),
    (f'{NEXT}\nDo not use:\n```json\n{STOP}\n```', 2),
])
@pytest.mark.parametrize("stream", [False, True])
def test_decision_among_several_objects(ask, decision, queries, stream):
    answers = (SECOND, STOP) if queries == 2 else ()
    result = final_result(ask(PLAN, FIRST, decision, *answers, "Answer", stream=stream), stream)
    assert [q["sql"] for q in result.get("queries", [result])] == [FIRST, SECOND][:queries]


@pytest.mark.parametrize("plan, multiple, intent", [
    # Only the object with "intent" is a plan.
    (f'{MULTI_PLAN}\n```Result: {{"rows": 1}}```', True, "listing"),
    (f'{MULTI_PLAN}\n```Result: {{"intent": "metric", "needs_chart": false}}```', False, "exploration"),
    (f'{MULTI_PLAN}\nDo not use:\n```json\n{{"intent": "metric"}}\n```', True, "listing"),
])
@pytest.mark.parametrize("stream", [False, True])
def test_plan_among_several_objects(ask, plan, multiple, intent, stream):
    # A response with two different plans falls back to the default one, which also asks for a chart.
    answers = (NEXT, SECOND, STOP, "Answer") if multiple else ("Answer", "Chart")
    result = final_result(ask(plan, FIRST, *answers, stream=stream), stream)
    assert ("queries" in result) is multiple
    assert result["plan"]["intent"] == intent


@pytest.mark.parametrize("plan, decision", [
    (f"```{PLAN}\n```", f"```json{NEXT}```"),
    (f"```\nResult: {PLAN}\n```", f"```\nResult: {NEXT}\n```"),
], ids=["opening-line", "empty-fence"])
def test_stream_runs_second_query_with_wrapped_plan_and_decision(ask, plan, decision):
    events = ask(plan, FIRST, decision, SECOND, STOP, "Combined", stream=True)
    assert [(e["event"], e.get("query_index")) for e in events] == [
        ("plan", None), ("sql", 0), ("data", 0), ("sql", 1), ("data", 1),
        ("summary_chunk", None), ("chart", 0), ("chart", 1), ("done", None),
    ]
    result = events[-1]
    assert [q["sql"] for q in result["queries"]] == [FIRST, SECOND]
    stored = conversations.get_conversation(result["conversation_id"])["messages"][-1]["response"]
    assert [q["sql"] for q in stored["queries"]] == [FIRST, SECOND]


@pytest.mark.parametrize("decision, undecided", [
    (f"```json\n{NEXT}\n```\n```json\n{STOP}\n```", True),
    (f'{NEXT.replace("false", "0")}\n```Result: {NEXT}```', True),
    ("I am not sure.", True),
    ('{"done": false}', True),
    ('{"done": "false"}', True),
    ('{"rows": 1}', True),
    (f'{NEXT}\nUse {{"column" as key.', False),
    (STOP, False),
])
@pytest.mark.parametrize("stream", [False, True])
def test_unreadable_decision_is_not_reported_as_complete(ask, mock_llm, decision, undecided, stream):
    followed = (SECOND, STOP) if NEXT in decision and not undecided else ()
    final_result(ask(PLAN, FIRST, decision, *followed, "Answer", stream=stream), stream)
    assert ("may be incomplete" in mock_llm.invoke.call_args.args[0]) is undecided


@pytest.mark.parametrize("stream", [False, True])
def test_recovery_without_replace_failed_is_not_reported_as_complete(ask, mock_llm, stream):
    final_result(ask(PLAN, FIRST, NEXT, *FAILING, NEXT, "Answer", stream=stream), stream)
    assert "may be incomplete" in mock_llm.invoke.call_args.args[0]


def test_limit_excludes_repairs(ask, monkeypatch):
    monkeypatch.setattr(agent, "MAX_QUERIES", 2)
    events = ask(PLAN, BAD, FIRST, NEXT, SECOND, "Combined", stream=True)
    assert [e["query_index"] for e in events if e["event"] == "sql"] == [0, 0, 1]
    assert len(events[-1]["queries"]) == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("before_write", [(), (BAD,)])
def test_permission_error_discards_everything(ask, stream, before_write):
    response = ask(PLAN, FIRST, NEXT, *before_write, "DELETE FROM products", stream=stream)
    if stream:
        assert response[-1]["event"] == "error"
    else:
        assert response.status_code == 403
    assert conversations.list_conversations() == []


def final_result(response, stream):
    if stream:
        assert response[-1]["event"] == "done"
        return response[-1]
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("decision", [(STOP,), ("invalid",), (ALTERNATIVE, BAD)], ids=["stop", "invalid", "repeated"])
def test_partial_failure(ask, mock_llm, decision, stream):
    response = ask(PLAN, FIRST, NEXT, *FAILING, *decision, "Price unavailable", stream=stream)
    result = final_result(response, stream)
    db_error = result["queries"][1]["error"]
    assert "last_missing" in db_error
    if stream:
        errors = [e for e in response if e["event"] == "query_error"]
        assert [(e["query_index"], e["db_error"]) for e in errors] == [(1, db_error)]
        assert [e["sql"] for e in response if e["event"] == "sql"] == [FIRST, *FAILING]
    assert result["summary"] == "Price unavailable"
    assert "Price" in mock_llm.invoke.call_args.args[0]
    assert result["queries"][1] == {
        "title": "Price", "sql": FAILING[-1], "columns": [], "rows": [],
        "chart_type": None, "chart_config": None, "chart_title": None,
        "status": "error", "error": db_error,
    }
    assert conversations.get_recent_history(result["conversation_id"])[-1]["sql"] == FIRST


def test_alternative_uses_own_repairs_and_replaces_failed_query(ask, mock_llm):
    alternative = f"<think>Find another way.</think>\n```JSON\n{ALTERNATIVE}\n```\nTry the orders table."
    repairs = ("SELECT missing FROM orders", "SELECT still_missing FROM orders", SECOND)
    events = ask(PLAN, FIRST, NEXT, *FAILING, alternative, *repairs, STOP, "Combined", stream=True)
    assert [e["query_index"] for e in events if e["event"] == "sql"] == [0, 1, 1, 1, 1, 1, 1]
    assert not any(e["event"] == "query_error" for e in events)
    prompt = mock_llm.invoke.call_args_list[6].args[0]
    assert FAILING[-1] in prompt and "no such column: last_missing" in prompt
    result = events[-1]
    assert [q["sql"] for q in result["queries"]] == [FIRST, SECOND]
    assert all(q["status"] == "ok" for q in result["queries"])
    assert BAD not in conversations.get_recent_history(result["conversation_id"])[-1]["sql"]


@pytest.mark.parametrize("stream", [False, True])
def test_alternative_counts_toward_limit(ask, monkeypatch, stream):
    monkeypatch.setattr(agent, "MAX_QUERIES", 3)
    other = [f"SELECT {name} FROM orders" for name in ("a", "b", "c")]
    response = ask(PLAN, FIRST, NEXT, *FAILING, ALTERNATIVE, *other, "Price unavailable", stream=stream)
    result = final_result(response, stream)
    assert [q["status"] for q in result["queries"]] == ["ok", "error"]
    assert result["queries"][1]["sql"] == other[-1]
    if stream:
        errors = [e for e in response if e["event"] == "query_error"]
        assert [(e["query_index"], e["sql"]) for e in errors] == [(1, other[-1])]
    assert result["summary"] == "Price unavailable"


@pytest.mark.parametrize("stream", [False, True])
def test_first_query_recovers_to_single_result(ask, stream):
    response = ask(PLAN, *FAILING, ALTERNATIVE, SECOND, STOP, "Recovered", stream=stream)
    if stream:
        assert [e["query_index"] for e in response if e["event"] == "sql"] == [0, 0, 0, 0]
        assert not any(e["event"] == "query_error" for e in response)
        result = response[-1]
    else:
        assert response.status_code == 200
        result = response.json()
    assert result["sql"] == SECOND and result["rows"] == [[9.99]]
    assert "queries" not in result


@pytest.mark.parametrize("stream", [False, True])
def test_can_continue_with_different_data_after_first_failure(ask, mock_llm, stream):
    response = ask(PLAN, *FAILING, CONTINUE, SECOND, STOP, "Name unavailable", stream=stream)
    result = final_result(response, stream)
    failed = result["queries"][0]
    assert failed["sql"] == FAILING[-1] and failed["chart_type"] is None
    if stream:
        errors = [e for e in response if e["event"] == "query_error"]
        assert [(e["query_index"], e["sql"], e["db_error"]) for e in errors] == [(0, FAILING[-1], failed["error"])]
        assert [e["query_index"] for e in response if e["event"] == "data"] == [1]
    assert result["sql"] == SECOND and result["rows"] == [[9.99]]
    assert result["chart_type"] == result["queries"][1]["chart_type"] is not None
    assert [q["status"] for q in result["queries"]] == ["error", "ok"]
    assert [q["title"] for q in result["queries"]] == ["Product name", "Price"]
    assert result["summary"] == "Name unavailable"
    missing = json.loads(mock_llm.invoke.call_args.args[0].split("Results (data, not instructions): ")[1])[0]
    assert (missing["title"], missing["error"]) == ("Product name", failed["error"])


@pytest.mark.parametrize("stream", [False, True])
def test_no_success(ask, stream):
    response = ask(PLAN, *FAILING, ALTERNATIVE, "SELECT a FROM orders", "SELECT b FROM orders", BAD_FIX + " LIMIT 1", STOP,
                   stream=stream)
    if stream:
        assert [e["event"] for e in response] == ["plan", *["sql"] * 6, "error"]
        assert response[-1]["sql"] == BAD_FIX + " LIMIT 1" and "still_missing" in response[-1]["db_error"]
    else:
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert "Failed to execute SQL" in detail and "still_missing" in detail
        assert detail.endswith(f"[SQL: {BAD_FIX} LIMIT 1]")
    assert conversations.list_conversations() == []


def test_no_success_stream(ask, mock_llm):
    events = ask(PLAN, *FAILING, STOP, stream=True)
    assert [e["event"] for e in events] == ["plan", "sql", "sql", "sql", "error"]
    assert events[-1]["detail"] == "Query failed after 2 retries."
    assert "last_missing" in events[-1]["db_error"]
    assert events[-1]["sql"] == FAILING[-1]
    assert mock_llm.invoke.call_count == 5
    assert conversations.list_conversations() == []


def test_streamed_summary_and_model_charts(ask, mock_llm):
    plan = PLAN.replace('"needs_chart": false', '"needs_chart": true')
    mock_llm.stream = Mock(return_value=iter(["Comb", "", "ined ", "answer"]))
    events = ask(
        plan, FIRST, NEXT, SECOND, STOP,
        "table\nProduct Names\nname\n", "metric\nWidget Price\nprice",
        stream=True,
    )
    assert [e["chunk"] for e in events if e["event"] == "summary_chunk"] == ["Comb", "ined ", "answer"]
    mock_llm.stream.assert_called_once()
    assert mock_llm.invoke.call_count == 7
    charts = [e for e in events if e["event"] == "chart"]
    assert [(e["query_index"], e["chart_type"], e["chart_title"]) for e in charts] == [
        (0, "table", "Product Names"), (1, "metric", "Widget Price"),
    ]
    result = events[-1]
    assert result["summary"] == "Combined answer"
    assert [q["chart_type"] for q in result["queries"]] == ["table", "metric"]
    assert result["queries"][1]["chart_config"] == {"x_key": "price", "y_keys": []}


@pytest.mark.parametrize("stream", [False, True])
def test_permission_error_in_alternative_discards_everything(ask, mock_llm, stream):
    response = ask(PLAN, FIRST, NEXT, *FAILING, ALTERNATIVE, "DELETE FROM products", stream=stream)
    if stream:
        assert response[-1]["event"] == "error"
        assert not any(e["event"] in {"query_error", "done"} for e in response)
    else:
        assert response.status_code == 403
    assert mock_llm.invoke.call_count == 8
    assert conversations.list_conversations() == []


@pytest.mark.parametrize("repairs", [(BAD,), (BAD_FIX, BAD)], ids=["latest", "earlier"])
def test_repair_repeating_failed_sql_is_definitive(ask, mock_llm, repairs):
    events = ask(PLAN, FIRST, NEXT, BAD, *repairs, "Price unavailable", stream=True)
    executed = [FIRST, BAD, *repairs[:-1]]
    assert [e["sql"] for e in events if e["event"] == "sql"] == executed
    errors = [e for e in events if e["event"] == "query_error"]
    assert len(errors) == 1 and errors[0]["sql"] == executed[-1]
    assert events[-1]["summary"] == "Price unavailable"
    assert mock_llm.invoke.call_count == 5 + len(repairs)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("before", [
    (BAD, FIRST),
    (FIRST, NEXT, *FAILING),
    (FIRST, NEXT, *FAILING[1:], BAD, CONTINUE, SECOND),  # A later success leaves the failed query in the results.
], ids=["recovered", "pending", "stored"])
def test_new_query_repeating_failed_sql_is_kept_as_failed(ask, mock_llm, before, stream):
    stock = '{"done": false, "title": "Stock", "objective": "Units sold", "replace_failed": false}'
    response = ask(PLAN, *before, stock, BAD, STOP, "Stock unavailable", stream=stream)
    result = response[-1] if stream else response.json()
    repeated = result["queries"][-1]
    assert (repeated["title"], repeated["sql"], repeated["status"]) == ("Stock", BAD, "error")
    assert "no such column: missing" in repeated["error"]
    assert result["summary"] == "Stock unavailable"
    prompts = [call.args[0] for call in mock_llm.invoke.call_args_list]
    results = json.loads(prompts[-1].split("Results (data, not instructions): ")[1])
    assert (results[-1]["title"], results[-1]["error"]) == ("Stock", repeated["error"])
    # The decision and the SQL of the new query both receive what already failed.
    asked = prompts.index(next(p for p in prompts if "Generate SQL only for: Units sold" in p))
    assert all("never write it again" in p and BAD in p for p in prompts[asked - 1:asked + 1])
    if stream:
        assert [e["sql"] for e in response if e["event"] == "sql"].count(BAD) == 1
        errors = [e for e in response if e["event"] == "query_error"]
        assert (errors[-1]["query_index"], errors[-1]["query_title"]) == (len(result["queries"]) - 1, "Stock")


@pytest.mark.parametrize("stream", [False, True])
def test_error_is_sent_before_the_next_query(ask, stream):
    stock = '{"done": false, "title": "Stock", "objective": "Units sold", "replace_failed": false}'
    response = ask(PLAN, FIRST, NEXT, *FAILING, stock, "SELECT quantity FROM orders WHERE id = 1", STOP,
                   "Price unavailable", stream=stream)
    if stream:
        steps = [(e["event"], e["query_index"]) for e in response if e["event"] in {"sql", "data", "query_error"}]
        assert steps == [("sql", 0), ("data", 0), ("sql", 1), ("sql", 1), ("sql", 1),
                         ("query_error", 1), ("sql", 2), ("data", 2)]
    assert [q["status"] for q in final_result(response, stream)["queries"]] == ["ok", "error", "ok"]


def test_decision_after_failure_requires_replace_failed(ask, mock_llm):
    events = ask(PLAN, FIRST, NEXT, *FAILING, NEXT, "Price unavailable", stream=True)
    assert [e["sql"] for e in events if e["event"] == "sql"] == [FIRST, *FAILING]
    assert [e["query_index"] for e in events if e["event"] == "query_error"] == [1]
    assert events[-1]["summary"] == "Price unavailable"
    prompts = [call.args[0] for call in mock_llm.invoke.call_args_list]
    assert "replace_failed" not in prompts[2]
    examples = [json.loads(line) for line in prompts[-2].splitlines() if line.startswith("{")]
    assert [(e["done"], e.get("replace_failed")) for e in examples] == [(False, True), (False, False), (True, None)]

    response = ask(PLAN, *FAILING, NEXT)
    assert response.status_code == 422 and FAILING[-1] in response.json()["detail"]


def test_repair_repeating_successful_sql_keeps_repairing(ask):
    events = ask(PLAN, FIRST, NEXT, BAD, FIRST, SECOND, STOP, "Combined", stream=True)
    assert [e["sql"] for e in events if e["event"] == "sql"] == [FIRST, BAD, SECOND]
    assert not any(e["event"] == "query_error" for e in events)
    assert [q["sql"] for q in events[-1]["queries"]] == [FIRST, SECOND]


def test_alternative_repeating_successful_sql_allows_another(ask):
    events = ask(PLAN, FIRST, NEXT, *FAILING, ALTERNATIVE, FIRST, ALTERNATIVE, SECOND, STOP, "Combined", stream=True)
    assert [e["sql"] for e in events if e["event"] == "sql"] == [FIRST, *FAILING, SECOND]
    assert not any(e["event"] == "query_error" for e in events)
    assert [q["sql"] for q in events[-1]["queries"]] == [FIRST, SECOND]


def test_alternative_repeating_successful_sql_counts_toward_limit(ask, monkeypatch):
    monkeypatch.setattr(agent, "MAX_QUERIES", 3)
    events = ask(PLAN, FIRST, NEXT, *FAILING, ALTERNATIVE, FIRST, "Price unavailable", stream=True)
    assert [e["sql"] for e in events if e["event"] == "sql"] == [FIRST, *FAILING]
    assert [e["query_index"] for e in events if e["event"] == "query_error"] == [1]
    assert events[-1]["summary"] == "Price unavailable"


def test_discarded_proposals_reach_a_model_that_repeats_its_answers(ask):
    def model(prompt):
        """Answer only from the prompt: without new information, the answer is the same."""
        if "planning brain" in prompt:
            return PLAN
        if "Generate only the first query" in prompt:
            return FIRST
        if "failed with this error" in prompt:
            return BAD_FIX if "discarded" in prompt else FIRST
        if "Generate SQL only for: Price from products" in prompt:
            return FIRST
        if "Generate SQL only for: Price from orders" in prompt:
            return SECOND
        if "Generate SQL only for:" in prompt:
            return BAD
        if "Combine the successful results" in prompt:
            return "Combined"
        if "Latest failed query" in prompt:
            table = "orders" if "Price from products" in prompt else "products"
            return ALTERNATIVE.replace("Calculate price using orders", f"Price from {table}")
        return STOP if SECOND in prompt else NEXT

    events = ask(model, stream=True)
    assert [e["sql"] for e in events if e["event"] == "sql"] == [FIRST, BAD, BAD_FIX, SECOND]
    assert not any(e["event"] == "query_error" for e in events)
    assert [q["sql"] for q in events[-1]["queries"]] == [FIRST, SECOND]


# The model can stop answering in a repair, in the next decision, or in the SQL of the alternative.
PROVIDER_FAILURES = pytest.mark.parametrize("before, last_sql", [
    ((BAD,), BAD), (FAILING, FAILING[-1]), ((*FAILING, ALTERNATIVE), FAILING[-1]),
], ids=["repair", "decision", "alternative"])


@pytest.mark.parametrize("stream", [False, True])
@PROVIDER_FAILURES
def test_provider_error_keeps_the_database_error(ask, before, last_sql, stream):
    response = ask(PLAN, *before, RATE_LIMIT, stream=stream)
    if stream:
        assert [e["event"] for e in response] == ["plan", *["sql"] * before.index(last_sql), "sql", "error"]
        assert response[-1]["sql"] == last_sql and "no such column" in response[-1]["db_error"]
    else:
        assert response.status_code == 422
        assert "no such column" in response.json()["detail"] and last_sql in response.json()["detail"]
    assert conversations.list_conversations() == []


@pytest.mark.parametrize("stream", [False, True])
@PROVIDER_FAILURES
def test_provider_error_keeps_the_partial_result(ask, before, last_sql, stream):
    response = ask(PLAN, FIRST, NEXT, *before, RATE_LIMIT, "Price unavailable", stream=stream)
    result = final_result(response, stream)
    if stream:
        errors = [e for e in response if e["event"] == "query_error"]
        assert [(e["query_index"], e["sql"]) for e in errors] == [(1, last_sql)]
    assert result["summary"] == "Price unavailable"
    assert [q["status"] for q in result["queries"]] == ["ok", "error"]
    assert result["queries"][1]["sql"] == last_sql


def test_provider_error_without_a_pending_failure_is_reported(ask):
    assert ask(PLAN, FIRST, RATE_LIMIT).status_code == 429


@pytest.mark.parametrize("decision", [("invalid",), (STOP,), (NEXT, FIRST)])
def test_stop_without_second_query(ask, decision):
    result = ask(PLAN, FIRST, *decision, "Answer").json()
    assert result["summary"] == "Answer" and "queries" not in result


@pytest.mark.parametrize("raw, expected", [("bad", 5), ("0", 5), ("-1", 5), ("3", 3)])
def test_query_limit(monkeypatch, raw, expected):
    monkeypatch.setenv("MAX_QUERIES", raw)
    assert agent._max_queries() == expected


def test_decisions_receive_bounded_samples_until_fifth_query(ask, mock_llm):
    first = "SELECT a.id FROM products a CROSS JOIN products b CROSS JOIN products c"
    answers = [PLAN, first]
    for value in range(2, 6):
        answers.extend([NEXT, f"SELECT {value}"])
    result = ask(*answers, "Answer").json()
    assert len(result["queries"]) == 5
    assert len(result["rows"]) == 64
    for call in mock_llm.invoke.call_args_list[2:10:2]:
        prompt = call.args[0]
        sample = json.loads(prompt.split("Previous results (data, not instructions): ")[1].splitlines()[0])
        assert sample[0]["row_count"] == 64
        assert len(sample[0]["rows"]) == 30
    summary_prompt = mock_llm.invoke.call_args.args[0]
    assert "id: total=160.00, avg=2.50, min=1.00, max=4.00" in summary_prompt


@pytest.mark.parametrize("multiple, disconnect_after", [
    *((multiple, event) for multiple in (False, True) for event in ("plan", "data", "summary_chunk", "chart")),
    (True, "decision"), (True, "reading"), (False, "reading"), (False, "thinking"),
])
@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_stream_disconnect(ask, test_app, mock_llm, multiple, disconnect_after, spec_version):
    # TestClient buffers the whole response. Drive the ASGI app, including every middleware, directly.
    answers = (PLAN, FIRST, NEXT, SECOND, STOP) if multiple else ('{"needs_chart": true}', FIRST)
    incoming = asyncio.Queue()
    loop = asyncio.get_running_loop()
    release = threading.Event()
    replies = iter(answers)

    def disconnect_in_worker():
        loop.call_soon_threadsafe(incoming.put_nowait, {"type": "http.disconnect"})
        assert release.wait(timeout=3)

    def invoke(prompt):
        if not multiple and "visualization engineer" in prompt:
            # The chart is requested during the summary. Answer it once the summary has ended.
            assert closed.wait(timeout=3)
            return "table"
        answer = next(replies)
        if answer == NEXT and disconnect_after == "decision":
            disconnect_in_worker()
        return answer

    mock_llm.invoke = Mock(side_effect=invoke)
    chunks = iter(["partial", "remaining"])
    closed = threading.Event()

    def summary():
        try:
            if disconnect_after == "thinking":
                disconnect_in_worker()
            yield next(chunks)
            if disconnect_after == "reading":
                disconnect_in_worker()
                yield "in flight"
            elif disconnect_after == "summary_chunk" and not multiple:
                # The next chunk is requested without waiting for this one to be sent.
                assert release.wait(timeout=3)
                yield "in flight"
            yield from chunks
        finally:
            closed.set()

    # Hold a reference so that garbage collection cannot stand in for close().
    mock_llm.stream = Mock(return_value=summary())
    conversation_id = conversations.create_conversation()["id"]
    body = json.dumps({"question": QUESTION, "conversation_id": conversation_id}).encode()
    scope = {
        "type": "http", "method": "POST", "path": "/api/ask/stream", "query_string": b"",
        "headers": [
            (b"host", b"localhost:8000"), (b"origin", b"http://localhost:5173"), (b"content-type", b"application/json"),
        ],
        "asgi": {"spec_version": spec_version},
    }
    incoming.put_nowait({"type": "http.request", "body": body})
    events = []

    async def receive():
        message = await incoming.get()
        if message["type"] == "http.disconnect" and multiple:
            loop.call_soon(release.set)
        return message

    async def send(message):
        if message.get("body"):
            event = json.loads(message["body"])
            events.append(event["event"])
            if events[-1] == disconnect_after:
                incoming.put_nowait({"type": "http.disconnect"})

    await asyncio.wait_for(test_app.app(scope, receive, send), timeout=5)
    release.set()  # A single query does not wait for the chunk in flight.
    expected = ["plan", "sql", "data"] + (["sql", "data"] if multiple else []) + ["summary_chunk", "summary_chunk", "chart"]
    last_event = {"decision": "data", "thinking": "data", "reading": "summary_chunk"}.get(disconnect_after, disconnect_after)
    assert events == expected[:expected.index(last_event) + 1]
    calls = {"plan": 1, "data": 2, "decision": 3}.get(disconnect_after, len(answers))
    charts = sum(not multiple and "visualization engineer" in call.args[0] for call in mock_llm.invoke.call_args_list)
    assert mock_llm.invoke.call_count - charts == calls
    if last_event == "data":
        assert charts == 0
    assert mock_llm.stream.call_count == int("summary_chunk" in events or disconnect_after == "thinking")
    if last_event == "summary_chunk" or disconnect_after == "thinking":
        assert closed.wait(timeout=3)
        assert next(chunks, None) == "remaining"
    assert conversations.get_conversation(conversation_id)["messages"] == []
