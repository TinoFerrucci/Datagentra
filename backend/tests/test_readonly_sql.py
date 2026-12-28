import json
import sqlite3
from contextlib import closing
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import DBAPIError, OperationalError

from app.agent import _clean_sql, _execute_sql
from app.database import _make_readonly_engine, get_schema_ddl, get_schema_info
from app.readonly_sql import _skip_ignored, validate_read_query


def _assert_unchanged(engine):
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT * FROM t").all() == [("delete", 1)]
        assert conn.exec_driver_sql("SELECT name FROM sqlite_master").all() == [("t",)]
        assert conn.exec_driver_sql("PRAGMA user_version").scalar() == 0
        assert len(conn.exec_driver_sql("PRAGMA database_list").all()) == 1


@pytest.fixture
def engine(tmp_path):
    path = tmp_path / "data.db"
    db = sqlite3.connect(path)
    try:
        db.execute('CREATE TABLE t (s TEXT, "update" INTEGER)')
        db.execute("INSERT INTO t VALUES ('delete', 1)")
        db.commit()
    finally:
        db.close()
    engine = _make_readonly_engine(f"sqlite:///{path}")
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.mark.parametrize(("sql", "expected"), [
    ("""SELECT "update" FROM t WHERE s = 'delete'""", 1),
    ("SELECT 'it''s; -- drop :name'", "it's; -- drop :name"),
    ("/* INSERT */ -- DELETE\nSELECT [update] FROM t; /* drop */", 1),
    ("WITH x AS (SELECT 1) SELECT * FROM x;", 1),
    ("WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x WHERE n<3) SELECT max(n) FROM x", 3),
    ("SELECT REPLACE(s, 'delete', 'update') FROM t", "update"),
    ("SELECT replace FROM (SELECT 1 AS replace)", 1),
    ("WITH replace AS (SELECT 1 AS n) SELECT replace.n FROM replace", 1),
    ("SELECT 1 AS merge", 1),
    ("WITH merge AS (SELECT 1 AS n) SELECT merge.n FROM merge", 1),
    ("SELECT truncate FROM (SELECT 1 AS truncate)", 1),
])
def test_reads(engine, sql, expected):
    assert _execute_sql(sql, engine)[1] == [[expected]]


@pytest.mark.parametrize("raw", [
    "Aquí está la consulta:\n```sql\nSELECT * FROM t\n```",
    "Sure! Here's the query:\n```sql\nSELECT * FROM t\n```",
    "SELECT * FROM t;\n\nExplanation:\n- Joins both tables",
    "```sql\nSELECT * FROM t;\n```\nThis query sums price * quantity.",
    "SELECT * FROM t;\n\nLos resultados incluyen el precio (EUR) y la cantidad.",
    "SELECT * FROM t;\n\nThis query returns all products.",
    "SELECT * FROM t;\n\nEsta consulta devuelve todos los productos.",
    "SELECT * FROM t;\n\nNote: limited to 10 rows.",
    "SELECT * FROM t;\n\nThis query returns all products.\nIt is limited to 10 rows.",
    "SELECT * FROM t;\n\n**Explicación:** devuelve todos los productos.",
    "SELECT * FROM t;\n\n### Explanation\nIt returns all products.",
    "SELECT * FROM t;\n\n- Devuelve todos los productos",
    "SELECT * FROM t;\n\n1. Lee la tabla",
    "SELECT * FROM t;\n\n(Nota: devuelve todos los productos)",
    "SELECT * FROM t;\n\n`t` isn't filtered.",
    "SELECT * FROM t;\n\n-- done\n* It's the whole table",
    "SELECT * FROM t;\nUse this result as a total.",
    "SELECT * FROM t;\n\nUse `s` as the label; it's the name.",
    "SELECT * FROM t;\nShow this as a total.",
    "SELECT * FROM t;\nShow this as a total",
    "SELECT * FROM t;\nShow `s` as the label; it's the name.",
    "SELECT * FROM t;\n\n**Show this as a total.**",
    "SELECT * FROM t;\nShow totals by region",
    "SELECT * FROM t;\nshow totals by region",
    "SELECT * FROM t;\n\nShow totals by region; then compare them",
    "SELECT * FROM t;\n\nCheck totals by region",
    "SELECT * FROM t;\n\nAnalyze totals by region",
    "SELECT * FROM t;\n\nExplain totals by region",
    "SELECT * FROM t;\n\nSelect totals by region",
    "SELECT * FROM t;\n\nCreate table totals by region",
    "SELECT * FROM t;\n\n**Update**\nI removed the filter",
    "SELECT * FROM t;\n\n- Analyze results\n- Release notes",
    "SELECT * FROM t;\n\nUpdate: I removed the filter.",
    "SELECT * FROM t;\n\nUpdate: I've removed the filter.",
    "SELECT * FROM t;\n\nSelect what's needed from here.",
    "SELECT * FROM t;\n\nValues are sorted by name.",
    "SELECT * FROM t;\n\nCreate a chart from this table.",
    "SELECT * FROM t;\n\nIt returns every product\nwith its price and\nvalues in dollars.",
    "SELECT * FROM t;\n\nHow it works:\n- SELECT picks every column\n- Show all rows",
    "SELECT * FROM t;\n\nYou could run `DELETE FROM t;` to empty it.",
    "Here's the SQL query:\nSELECT * FROM t;\n\nThis query returns all products.",
    "Sure!\n\nHere's the query:\nSELECT * FROM t;",
    "Here is the query.\nSELECT * FROM t;",
    "```sql\nSELECT * FROM t",
    "```sql\nSELECT * FROM t\n```\nExecute this query to see all rows.",
    "Here's the SQL query:\nSELECT * FROM t;\n\n**Note:** it's the whole table.",
    "### SQL\nSELECT * FROM t;",
    "```sql SELECT * FROM t;```",
    "```sql\nSELECT * FROM t;\n```\nThis query returns all products.",
    "### SQL Query\nSELECT * FROM t",
    "## Consulta\nSELECT * FROM t",
    "Use this query; it's the whole table:\nSELECT * FROM t",
    "Show all rows:\nSELECT * FROM t",
    "Update: the corrected query is:\nSELECT * FROM t",
    "Create a table with every row:\nSELECT * FROM t",
    "It doesn't delete from or update anything:\n-- DELETE FROM t;\nSELECT * FROM t",
    "SELECT * FROM t;\n\nHow it works:\n1. SELECT picks every column\n2. FROM t reads the table",
    "SELECT * FROM t;\n\nExplanation: select all columns from t.",
    "SELECT * FROM t;\n\nSELECT picks every column; it's the whole table.",
    "```sql\nSELECT * FROM t\n```\nSelect all rows to see the total.",
    "```sql\nSELECT * FROM t\n```\nExample output:\n```\n| s | n |\n```",
    "```sql\nSELECT * FROM t\n```\nOr sorted:\n```sql\nSELECT * FROM t ORDER BY s\n```",
    "SELECT * FROM t;\n\nExample output:\n```\n| s | n |\n```",
    "SELECT * FROM t\n\n```\n| s | n |\n```",
    "SELECT * FROM t\n\n```\n| s | n |\n```\nOr sorted:\n```sql\nSELECT 2\n```",
    "SELECT * FROM t\n```",
    "```sql\nSELECT * FROM t;\n\nIt's the whole table.",
    "```sql SELECT * FROM t;",
    "The query: ```SELECT * FROM t```",
    "The query: ```sql\nSELECT * FROM t```",
    "```SELECT\n* FROM t\n```",
    "```sql\r\nSELECT * FROM t;\r\n```\r\nIt's done.",
    "With this query you'll see every row:\nSELECT * FROM t;",
    "With this query you'll see every row:\n```sql\nSELECT * FROM t\n```",
])
def test_model_response_cleanup(engine, raw):
    assert _execute_sql(_clean_sql(raw), engine)[1] == [["delete", 1]]


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("raw", [
    "Select the rows:\n```sql\nSELECT * FROM t\n```",
    "Here is the query:\nSelect the rows:\n```sql\nSELECT * FROM t\n```",
    "The query: ```SELECT * FROM t``` reads `t`.",
    "The query: ```SELECT * FROM t```, which reads `t`.",
    "```sql\nSELECT * FROM t\n``` This reads `t`.",
])
def test_cleanup_separates_fenced_sql_from_prose(dialect, raw):
    assert _clean_sql(raw, dialect) == "SELECT * FROM t"


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("prefix", ["", "Here is the query:\n"])
@pytest.mark.parametrize("intro", ["Select the customer's orders:", "Select the rows from `orders`:"])
def test_cleanup_ignores_quotes_in_query_introduction(dialect, prefix, intro):
    raw = f"{prefix}{intro}\n```sql\nSELECT * FROM orders\n```"
    assert _clean_sql(raw, dialect) == "SELECT * FROM orders"


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("sql", [
    "SELECT * FROM orders",
    "SELECT * FROM orders WHERE status = 'paid'",
    "SELECT * FROM orders WHERE status = 'paid' OR status = 'it''s; new'",
    'SELECT "status" FROM orders -- it\'s the state\nWHERE id > 1',
    "WITH x AS (\nSELECT 'a' AS n\n)\nSELECT n FROM x",
])
@pytest.mark.parametrize("intro", [
    "Select the customer's orders:", "Select the customer's and the seller's orders:", "Select the customers' orders:",
    "Select the customer's 'paid' orders:", 'Select the 5" screens:', "Select the customer's rows from `orders`:",
    "Select the customer's orders; it's quick:", "Here it is.\nSelect the customer's orders:", "It's here:",
])
def test_cleanup_finds_the_block_after_any_introduction(dialect, sql, intro):
    for outro in ("", "\nIt's sorted.", "\n\nIt reads `orders`, the customer's table.", "—it's `orders`."):
        assert _clean_sql(f"{intro}\n```sql\n{sql}\n```{outro}", dialect) == sql
        assert _clean_sql(f"{intro} ```{sql}```{outro}", dialect) == sql


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("sql", ["SELECT * FROM t", "SELECT * FROM t WHERE s = 'a```b'"])
@pytest.mark.parametrize("prose", [
    "—it reads `t`.", "—it reads `t` and `s`.", ", which reads `t`.", "(reads `t`)", "it reads `t`", "**`t`**", "`t` isn't big",
    ", see `it's` for the customer's `t`.", " or ```SELECT 2```", " or ```sql\nSELECT 2\n```", " reads `t`:\n```\n| s |\n```", " reads `the\ntable`.",
])
def test_cleanup_closes_the_block_before_any_text(dialect, sql, prose):
    assert _clean_sql(f"The query: ```{sql}```{prose}", dialect) == sql
    assert _clean_sql(f"```sql\n{sql}\n```{prose}", dialect) == sql


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
def test_cleanup_closes_the_block_after_a_comment(dialect):
    raw = "```sql\nSELECT * FROM t -- all rows```\nIt's done."
    assert _clean_sql(raw, dialect) == "SELECT * FROM t -- all rows"


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
def test_cleanup_discards_an_unfenced_introduction_with_an_apostrophe(dialect):
    raw = "Select the customer's orders:\nSELECT * FROM orders WHERE s = 'paid';\n\nThis reads one table."
    assert _clean_sql(raw, dialect) == "SELECT * FROM orders WHERE s = 'paid';"


@pytest.mark.parametrize("raw", [
    "SELECT 'it's'\nUNION ALL\nSELECT 2", "```sql\nSELECT 'it's'\nUNION ALL\nSELECT 2\n```",
])
def test_cleanup_does_not_run_part_of_a_broken_query(engine, raw):
    with pytest.raises(PermissionError):
        _execute_sql(_clean_sql(raw), engine)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("label", [
    "", "sql", "SQL", "sqlite", "postgresql", "mysql", "postgres", "pgsql", "psql", "mariadb", "t-sql", "text", " sql ",
])
def test_cleanup_drops_any_fence_label(dialect, label):
    assert _clean_sql(f"```{label}\nSELECT 1\n```", dialect) == "SELECT 1"


@pytest.mark.parametrize("sql", [
    "SELECT s FROM t WHERE s LIKE '%```%'",
    "SELECT s FROM t WHERE s = '```a```'",
    "WITH x AS (SELECT 1 AS n) SELECT n FROM x",
    "WITH RECURSIVE x(n) AS (\nSELECT 1\n) SELECT n FROM x",
    "WITH /* a */ \"x y\" -- b\nAS (\nSELECT 1 AS n\n) SELECT n FROM \"x y\"",
])
def test_cleanup_keeps_the_whole_query(engine, sql):
    for raw in (sql, f"{sql};\nIt's done.", f"```sql\n{sql}\n```", f"Here it is:\n```\n{sql};\n```\nIt's done."):
        assert _clean_sql(raw).rstrip(";") == sql
        _execute_sql(_clean_sql(raw), engine)


@pytest.mark.parametrize("sql", [
    "WITH RECURSIVE U&\"d!0061\" UESCAPE '!' AS (\nSELECT 1\n) SELECT * FROM da",
    "WITH recursive AS (\nSELECT 1 AS n\n) SELECT n FROM recursive",
])
def test_cleanup_keeps_postgres_names(sql):
    assert _clean_sql(sql, "postgresql") == sql


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize(("sql", "expected"), [
    ("SELECT 'a\n```\nb'", "a\n```\nb"),
    ("SELECT 'a\n```sql\nSELECT 2\n```\nb'", "a\n```sql\nSELECT 2\n```\nb"),
    ('SELECT 1 AS "a\n```\nb"', 1),
    ("SELECT 1 AS ```name`", 1),
    ("SELECT /*\n```\n*/ 1", 1),
    ("SELECT 1 AS ```a``b`", 1),
    ("SELECT 1 AS `````a`", 1),
    ("SELECT 1 AS ```a````b``c`", 1),
    ("SELECT 1 -- ```\n+ 2", 3),
])
def test_cleanup_preserves_sql_fence_content(engine, wrapped, sql, expected):
    raw = f"```sql\n{sql}\n```" if wrapped else sql
    cleaned = _clean_sql(raw)
    assert _execute_sql(cleaned, engine)[1] == [[expected]]
    assert cleaned == sql


@pytest.mark.parametrize(("dialect", "sql"), [
    ("postgresql", "SELECT $tag$a\n```\nb$tag$"),
    ("postgresql", r"SELECT E'a\' ``` b'"),
    ("mysql", "SELECT 1 # ```\n+ 2"),
    ("mysql", r"SELECT 'a\' ``` b'"),
    ("mysql", "SELECT 1 AS `a``b`"),
    ("mysql", "SELECT 1 AS ```name`"),
    ("mysql", "SELECT 1 AS ```a``b`"),
    ("mysql", "SELECT 1 AS ```a`, 2 AS ```b``c`"),
])
def test_cleanup_preserves_server_fence_content(dialect, sql):
    assert _clean_sql(sql, dialect) == sql
    assert _clean_sql(f"```sql\n{sql}\n```", dialect) == sql


@pytest.mark.parametrize("sql", ["SELECT 1 AS ```a`", "SELECT 1 AS ```a``b`", "SELECT 1 AS ```a`, 2 AS ```b`"])
def test_cleanup_keeps_an_escaped_name_before_the_closing_fence(engine, sql):
    assert _clean_sql(f"```sql {sql} ```") == sql
    assert _execute_sql(sql, engine)[1][0][0] == 1


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("sql", [
    """SELECT 1 AS"n", '{}'""", "SELECT 1 AS'n', '{}'", """SELECT 1"n", '{}'""", "SELECT s'n', '{}' FROM t",
    """SELECT 1 AS"n"FROM t WHERE '{}' = 'x'""", "SELECT s LIKE'%{}', 'x' FROM t",
    "SELECT 1 WHERE 'a' IS'{}'", "SELECT 1 WHERE 'a' IS 'it''s\n{}'", "SELECT 1 WHERE 'a' IS'the rows:\n{}\n'AND 1",
    "SELECT s IN('a')AND s IS'{}'FROM t", "SELECT 1 FROM t WHERE s IS'{}' -- it's empty",
])
def test_cleanup_does_not_run_the_content_of_a_value(engine, wrapped, sql):
    sql = sql.format("```sql\nSELECT 2\n```")
    cleaned = _clean_sql(f"```sql\n{sql}\n```" if wrapped else sql)
    assert cleaned == sql
    assert _execute_sql(cleaned, engine)[1] != [[2]]


@pytest.mark.parametrize(("dialect", "sql"), [
    ("postgresql", "SELECT n::text FROM t WHERE s LIKE'{}'"), ("postgresql", "SELECT $$it's$$ WHERE 'a' LIKE'{}'"),
    ("postgresql", r"SELECT E'it\'s' WHERE 'a' LIKE'{}'"), ("mysql", r"SELECT 'it\'s' FROM `t` WHERE s LIKE'{}'"),
    ("mysql", "SELECT 1 # it's one\nFROM t WHERE s LIKE\"{}\""),
])
def test_cleanup_does_not_run_the_content_of_a_server_value(dialect, sql):
    sql = sql.format("```sql\nSELECT 2\n```")
    assert _clean_sql(sql, dialect) == sql
    assert _clean_sql(f"{sql};\n\nIt's done.", dialect) == f"{sql};"


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("outro", ["", "\nIt's empty.", "\nOutput:\n```\n| n |\n```", "\nOr sorted:\n```sql\nSELECT 2\n```"])
@pytest.mark.parametrize("sql", [
    "SELECT 1 -- ```\nWHERE 0 -- end", "SELECT 1 -- ```a```\nWHERE 0 -- end",
    "SELECT 1 -- ```\nWHERE 0 -- ```\nOR 0 -- end", "SELECT 1 -- ```\n-- note\nWHERE 0 -- end",
])
def test_cleanup_keeps_the_filter_after_a_comment_with_a_fence(engine, dialect, sql, outro):
    cleaned = _clean_sql(f"```sql\n{sql}```{outro}", dialect)
    assert cleaned == sql
    assert _execute_sql(cleaned, engine)[1] == []


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("outro", [
    "\nIt's done.", "\nOutput: ```1```", "\nOr sorted:\n```sql\nSELECT 2\n```", "\nFrom here, it's sorted.",
    "\nLIMIT 0", "\nWHERE 0", "\n, 2", "\nFrom here you can plot the result.", "\nOr plot it:\n```\n| n |\n```",
    "\nUnion of all rows.\nOutput:\n```\n1\n```\nIt's one.", "\nOr it's sorted:\n```sql\nSELECT 'a'\n```",
])
def test_cleanup_drops_the_text_after_a_fence_in_a_comment(dialect, outro):
    assert _clean_sql(f"```sql\nSELECT 1 -- all```{outro}", dialect) == "SELECT 1 -- all"
    assert _clean_sql(f"```sql\nSELECT 1; -- all```{outro}", dialect) == "SELECT 1; -- all"


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("intro", [
    "Select the rows;", "Select the rows;\n", "Here it is.\nSelect the rows;\n", "Select the customer's rows;\n",
])
@pytest.mark.parametrize("sql", ["SELECT 1", "SELECT * FROM t WHERE s = 'paid'"])
def test_cleanup_finds_the_block_after_a_sentence_with_a_semicolon(dialect, intro, sql):
    assert _clean_sql(f"{intro}```sql\n{sql}\n```", dialect) == sql


@pytest.mark.parametrize("second", [
    "SELECT '```sql\nSELECT 2\n```'", "SELECT 3 /* ```sql\nSELECT 2\n``` */", "Then:\n```sql\nDELETE FROM t\n```",
])
def test_cleanup_keeps_the_first_query_without_another_block(second):
    assert _clean_sql(f"SELECT 1;\n{second}") == "SELECT 1;"


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("raw", [
    "{think}{query}", "{think}\n{think}\n{query}", "Here it is:\n{think}\n{query}", "{think}\nHere it is:\n{think}\n{query}",
    "Select the rows:\n{think}\n{query}", "Select the customer's rows:\n{think}\n{query}", "{query}\n{think}",
    "{query}\n\nIt's done.\n{think}",
])
@pytest.mark.parametrize("query", ["SELECT 1;", "```sql\nSELECT 1;\n```", "```sql\n<think>SELECT 3;</think>\nSELECT 1;\n```"])
@pytest.mark.parametrize("draft", ["\nSELECT 0;\n", "It's\n```sql\nSELECT 0\n```\n"])
def test_cleanup_drops_every_thinking_block(dialect, raw, query, draft):
    # Without a block, a sentence that starts with "Select" is a candidate too.
    if raw.startswith("Select") and not query.startswith("```"):
        raw = f"It is:\n{raw.partition(chr(10))[2]}"
    assert _clean_sql(raw.format(think=f"<think>{draft}</think>", query=query), dialect) == "SELECT 1;"


@pytest.mark.parametrize("prefix", ["", "<think>SELECT 0;</think>\n", "Here it is:\n<think>\nSELECT 0;\n</think>\n"])
@pytest.mark.parametrize("sql", [
    "SELECT '<think>\nSELECT 0;\n</think>'", "SELECT 'a <think>b</think> c', '<think>d</think>'", "SELECT 1 AS \"<think>a</think>\"",
    "SELECT 1 WHERE 'a' IS'<think>\nSELECT 0;\n</think>'", "SELECT '<think>', '</think>'",
])
def test_cleanup_keeps_thinking_tags_in_values(engine, prefix, sql):
    for raw in (sql, f"```sql\n{sql}\n```", f"{sql};\n\nIt's done.\n<think>SELECT 0;</think>"):
        cleaned = _clean_sql(prefix + raw)
        assert cleaned.rstrip(";") == sql
        assert _execute_sql(cleaned, engine) == _execute_sql(sql, engine)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("sql", [
    "SELECT X'01'='{}'", "SELECT 'x' ILIKE'{}'", "SELECT 'x' ILIKE'a\n{}'", "SELECT 'x' ILIKE'a\n{}\nb'AND true",
    "SELECT X'01' ILIKE'a {} b' AND true", "SELECT DATE'a {} b'AS n", "SELECT s ILIKE' {} rows' AND n = 1",
    'SELECT 1 AS"n {} b"FROM t', 'SELECT 1"n {} b"FROM t',
])
def test_cleanup_never_replaces_a_query_with_its_value(dialect, sql):
    sql = sql.format("```sql\nSELECT 2\n```")
    assert _clean_sql(sql, dialect) == sql
    assert _clean_sql(f"Here it is:\n{sql};\n\nIt's done.", dialect) == f"{sql};"
    assert _clean_sql(f"```sql\n{sql}\n```\nIt's done.", dialect) == sql
    assert _clean_sql(f"{sql};\n\nIt's done. Or:\n```sql\nSELECT 3\n```", dialect) == f"{sql};"
    assert _clean_sql(f"{sql};\n\nOr:\n```sql\nSELECT 3\n```", dialect) == f"{sql};"


@pytest.mark.parametrize("prose", ["It's done.", "This compares both.", "Or:\n```sql\nSELECT 3\n```"])
def test_cleanup_does_not_run_a_value_of_a_query_without_an_end(engine, prose):
    cleaned = _clean_sql(f"SELECT X'01'='```sql\nSELECT 2\n```'\n\n{prose}")
    with pytest.raises((PermissionError, OperationalError)):
        _execute_sql(cleaned, engine)


def test_binary_value_is_compared_with_a_block(engine):
    assert _execute_sql(_clean_sql("SELECT X'01'='```sql\nSELECT 2\n```'"), engine)[1] == [[0]]


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("sql", [
    "SELECT 1 -- <think>\nWHERE 0 -- </think>", "SELECT 1 /* <think> */\nWHERE 0 /* </think> */",
    "SELECT 1 -- <think>\nWHERE '</think>' = 'a'", "SELECT '<think>'\nWHERE 0 -- </think>",
])
def test_cleanup_keeps_the_filter_between_thinking_tags_in_comments(engine, wrapped, sql):
    cleaned = _clean_sql(f"```sql\n{sql}\n```\nIt's empty." if wrapped else sql)
    assert cleaned == sql
    assert _execute_sql(cleaned, engine)[1] == []


def test_cleanup_drops_a_thinking_block_that_opens_in_a_comment(engine):
    for raw in ("-- <think>\nSELECT 0;\n</think>\nSELECT 1;", "```sql\n-- <think>\nSELECT 0;\n</think>\nSELECT 1;\n```"):
        assert _execute_sql(_clean_sql(raw), engine)[1] == [[1]]


def test_cleanup_keeps_statements_between_thinking_tags_in_comments(engine):
    raw = "```sql\nSELECT 1; -- <think>\nDELETE FROM t; -- </think>\n```"
    with pytest.raises(PermissionError):
        _execute_sql(_clean_sql(raw), engine)
    _assert_unchanged(engine)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("outro", [
    "\n```sql\nSELECT 'a```b'\n```", "\n```sql\nSELECT 'ab'\n```", "\nOr ```SELECT 'a```b'```.", "\nSelect the rows.",
    "\nIt's empty.", "\n```\n| n |\n```\n```sql\nSELECT '```', '```a'\n```",
])
def test_cleanup_closes_the_block_whatever_the_next_one_has(engine, dialect, outro):
    sql = "SELECT 1 -- ```\nWHERE 0"
    cleaned = _clean_sql(f"```sql\n{sql}\n```{outro}", dialect)
    assert cleaned == sql
    assert _execute_sql(cleaned, engine)[1] == []
    assert _clean_sql(f"```sql\nSELECT 1 -- all```{outro}", dialect) == "SELECT 1 -- all"


@pytest.mark.parametrize("sql", [
    "WITH 1x AS (\nSELECT 1 AS id\n) SELECT * FROM 1x", "WITH $a AS (\nSELECT 1\n) SELECT * FROM $a",
    "WITH RECURSIVE 2024_01_ventas_por_mes (id) AS (\nSELECT 1\n) SELECT * FROM 2024_01_ventas_por_mes",
    "WITH 1día$ AS (\nSELECT 1\n) SELECT * FROM 1día$",
])
def test_cleanup_keeps_mysql_names(sql):
    engine = MagicMock()
    engine.dialect.name = "mysql"
    conn = engine.connect.return_value.__enter__.return_value
    for raw in (sql, f"Here it is:\n{sql};\n\nIt's done.", f"```mysql\n{sql}\n```"):
        _execute_sql(_clean_sql(raw, "mysql"), engine)
        assert conn.exec_driver_sql.call_args.args[0].rstrip(";") == sql


@pytest.mark.parametrize(("sql", "rows"), [
    ("SELECT 'x' LIKE'a\n```sql\nSELECT 2\n```'flag", [[0]]),
    ("SELECT 'a' IS'a<think>b</think>'flag", [[0]]),
    ("SELECT 1 -- <think>\nWHERE 0; -- </think>", []),
    ("SELECT 1 ```` WHERE 0", []),
    ("SELECT 1 ```a` WHERE '`' = 'x'", []),
])
def test_response_boundaries_preserve_sql(engine, sql, rows):
    for raw in (sql + "\n", f"```sql\n{sql}\n```"):
        cleaned = _clean_sql(raw)
        assert cleaned == sql
        assert _execute_sql(cleaned, engine)[1] == rows


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("label", ["sql", "postgres", "t-sql", ""])
def test_response_boundaries_ignore_explanation(dialect, label):
    sql = "SELECT 1 -- ```\nWHERE 0"
    for explanation in ("La marca es '```'.", "Shown as ``` here.", "```sql\nSELECT 2\n```"):
        assert _clean_sql(f"```{label}\n{sql}\n```\n{explanation}", dialect) == sql


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
def test_response_boundaries_do_not_restart_inside_broken_block(dialect):
    raw = "```sql\nSELECT 'sin cerrar\n```sql\nSELECT 2\n```\n```"
    engine = MagicMock()
    engine.dialect.name = dialect
    with pytest.raises(PermissionError):
        _execute_sql(_clean_sql(raw, dialect), engine)


@pytest.mark.parametrize("intro", ["Select all rows -- use this:", "Select the records -- example:"])
def test_response_boundaries_inline_introduction(intro):
    assert _clean_sql(f"{intro} ```SELECT 1```") == "SELECT 1"


def test_cleanup_fenced_query_with_date_instructions():
    sql = "SELECT * FROM t WHERE d > '2024-01-01'"
    assert _clean_sql(f"```sql\n{sql}\n```\nReplace the date with the one you need.") == sql


@pytest.mark.parametrize(("sql", "expected"), [
    ("-- Totales;\nSELECT 1;", 1),
    ("-- It's the total;\n-- of t;\nSELECT 1;", 1),
    ("/* Totales;\nde t */ SELECT 1;", 1),
    ("SELECT 'a;\nb';", "a;\nb"),
    ("SELECT 1 -- uno;\nFROM t;", 1),
])
def test_cleanup_finds_the_real_terminator(engine, sql, expected):
    cleaned = _clean_sql(f"{sql}\nEsta consulta devuelve uno.")
    assert cleaned == sql
    assert _execute_sql(cleaned, engine)[1] == [[expected]]
    for second in ("DELETE FROM t", "-- nota;\nDELETE FROM t"):
        raw = f"{sql}\n{second};\nEsta consulta borra."
        assert _clean_sql(raw) == sql
        with pytest.raises(PermissionError):
            _execute_sql(raw, engine)


@pytest.mark.parametrize(("raw", "expected"), [
    ("SELECT 1; -- it's one\nIt's a total.", "SELECT 1; -- it's one"),
    ("SELECT 1; /* it's\none */\nIt's a total.", "SELECT 1; /* it's\none */"),
    ("SELECT 1;\r\nIt's a total.", "SELECT 1;"),
])
def test_cleanup_keeps_comments_after_the_terminator(engine, raw, expected):
    assert _clean_sql(raw) == expected
    assert _execute_sql(_clean_sql(raw), engine)[1] == [[1]]


@pytest.mark.parametrize("raw", [
    "SELECT 1; DELETE FROM t", "SELECT 1; DELETE FROM t;\nThis empties it.",
    "SELECT 1; /* note\n*/ DELETE FROM t;\nThis empties it.", "SELECT 1; /* unclosed\nDELETE FROM t",
    "```sql\nSELECT 1;\nDELETE FROM t;\n```", "```sql\nDELETE FROM t\n```",
    "```sql\nSELECT 1;\nSELECT 2; -- second```", "```sql\nSELECT 1;\nSELECT 2; -- second\n```",
    "```sql\nSELECT 1;\nSELECT 2 -- second```\nIt's done.", "```sql\nSELECT 1;\nSELECT 'oops\n```",
    "```sql\nSELECT 1;\nSELECT 'oops:\nSELECT 2\n```", "```sql\nSELECT 1; -- ```\nDELETE FROM t\n```",
    "```sql\nDELETE FROM t\n```\nWith this, all rows are removed.",
    "WITH d AS (\nDELETE FROM t RETURNING *\n)\nSELECT * FROM d", "```\n```", "",
    "DELETE FROM t;\nWith this, all rows are removed.",
])
def test_cleanup_preserves_statement_sharing_the_query_text(engine, raw):
    with pytest.raises(PermissionError):
        _execute_sql(_clean_sql(raw), engine)
    _assert_unchanged(engine)


def test_cleanup_reads_a_long_run_of_comments_quickly():
    sql = f"SELECT 1; {'/* a */ ' * 5000}x"
    assert _clean_sql(f"{sql}\ny") == f"{sql}\ny"
    comments = "-- a\n" * 5000
    with patch("app.readonly_sql._skip_ignored", wraps=_skip_ignored) as skip:
        assert _clean_sql(f"{comments}Nothing to read") == f"{comments}Nothing to read"
    assert skip.call_count < 20


@pytest.mark.parametrize("line", ["-- a\n/* b */\n", "with a(\n", "with a b\n", "Select a:\n", "Select a's:\n", "```\n", "(select\n"])
def test_cleanup_reads_a_repetitive_response_quickly(line):
    with patch("app.readonly_sql._skip_ignored", wraps=_skip_ignored) as skip:
        _clean_sql(line * 500, "mysql")
    assert skip.call_count < 20_000


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("explanation", [
    "**Note:** all rows", "### Explanation\nIt returns all rows", "- All rows", "1. Reads t", "(Note: all rows)",
    "`t` isn't filtered", "$5 is the minimum", "'t' is the table", "Use this result as a total.",
    "Show this as a total.", "Get total by region", "Move on to the next question.",
    "Show totals by region", "show totals by region", "Check totals by region", "Set totals by region",
    "Select totals by region", "Copy totals to Excel", "Load data into a chart", "Lock it in place",
    "Create table totals by region", "Describe totals by region", "Values (in dollars) by region",
    "Update: I've removed the filter.", "Select what's needed from here.",
    "Drop the LIMIT to see every row.", "Replace the date with the one you need.",
    "Execute this query to see all rows.", "Delete the filter if needed.", "Insert your date here.",
    "Call this query again.", "Reset the filter first.", "Begin with the first row.",
])
def test_cleanup_drops_prose_in_every_dialect(dialect, explanation):
    assert _clean_sql(f"SELECT * FROM t;\n\n{explanation}", dialect) == "SELECT * FROM t;"


@pytest.mark.parametrize("second", [
    "DELETE FROM t", "-- explanation\n/* note */ DELETE FROM t", "SELECT 2",
    "REPLACE INTO t VALUES ('x', 2)", "INSERT INTO t VALUES ('x', 2)", "BEGIN TRANSACTION",
    "CALL p()", "EXECUTE stmt", "RESET ALL",
    "(SELECT 2)", "( /* note */ (SELECT 2))", ";DELETE FROM t", "/* unclosed DELETE FROM t",
    "Here is another query:\nDELETE FROM t;", "Here is another query:\nDELETE FROM t",
    "Here is another query:\n\n```\nDELETE FROM t;", "Here is another query: DELETE FROM t",
    "Here is another query:\nselect 2", "This returns one.\nPRAGMA user_version = 5",
    "This returns one\nVACUUM", "It has two steps:\n1. Read t\n2. DELETE FROM t",
    "- Another one: VACUUM;", "Show this as a total.\nDELETE FROM t;", "Show this as a total. DELETE FROM t;",
    "SELECT t.*\nFROM t", "SELECT 2.", "SELECT s FROM t WHERE s = 'the total'", "SELECT s FROM t WHERE s = ?",
    "Another one:\n/* unclosed DELETE FROM t", "UNKNOWN COMMAND;",
    "CREATE TABLE la AS SELECT 2", "create table la as select 2", "CREATE TABLE la\n(n INTEGER)",
    "1. CREATE TABLE la AS SELECT 2", "CREATE VIEW los AS SELECT 2", "DROP VIEW la", "SELECT la x FROM t",
    "ALTER TABLE la RENAME TO los", "SELECT 2 AS el, 3 AS la", "SELECT 'a\nb', la x FROM t",
    "This returns one\nvacuum", "This returns one\nselect 2", "This returns one\nvacuum\nIt compacts",
    "This returns one\nwith x as (\nselect 2)\nselect * from x", "Another one: select 2", "**vacuum**",
    "`select 2`", "(select 2)", "explain select 2", "This returns one\npragma hard_heap_limit = 1",
    "select s from t where s = '--x'", "\ufeffDELETE FROM t", "select 'oops",
    "This query returns one row.\n/* note */ DELETE FROM t", "Note: DELETE FROM t", "SELECT picks FROM t",
    "WITH its AS (SELECT 2) SELECT * FROM its", "ANALYZE results", "RELEASE notes",
])
def test_statement_after_the_query_is_not_executed(engine, second):
    raw = f"SELECT 1;\n{second}"
    with pytest.raises(PermissionError):
        _execute_sql(raw, engine)
    assert _clean_sql(raw) == "SELECT 1;"
    assert _clean_sql(f"```sql\nSELECT 1;\n```\n{second}") == "SELECT 1;"
    assert _execute_sql(_clean_sql(raw), engine)[1] == [[1]]
    _assert_unchanged(engine)


@pytest.mark.parametrize("raw", [
    "DELETE FROM t;\nSELECT 1", "DELETE FROM t;\r\nSELECT 1;\r\n", "delete from t\nselect 1",
    "Here's the SQL:\nDELETE FROM t;\n\nThen read:\nSELECT 1", "Here's the SQL: DELETE FROM t;\nSELECT 1",
    "1. DELETE FROM t;\nSELECT 1", "Borrar:\n-- nota\nDELETE FROM t; -- todo\nSELECT 1",
    "BEGIN; DELETE FROM t;\nSELECT 1", "UPDATE t SET s = 'a;b';\nSELECT 1", "DROP TABLE t;\nSELECT 1",
    "PRAGMA user_version = 5;\nSELECT 1", "VACUUM;\nWITH x AS (SELECT 1) SELECT * FROM x",
    "INSERT INTO t\nSELECT 'x', 2", "REPLACE INTO t\nSELECT 'x', 2", "CREATE TABLE other AS\nSELECT 1",
])
def test_statement_before_the_query_is_not_executed(engine, raw):
    with pytest.raises(PermissionError):
        _execute_sql(raw, engine)
    assert _execute_sql(_clean_sql(raw), engine)[1] in ([[1]], [["x", 2]])
    _assert_unchanged(engine)


@pytest.mark.parametrize("raw", [
    "DELETE FROM t WHERE s IN (\nSELECT s FROM t)", "UPDATE t SET s = (\nSELECT 'x')",
])
def test_subquery_of_a_write_does_not_execute_it(engine, raw):
    for response in (raw, _clean_sql(raw), _clean_sql(f"Here it is:\n{raw};\n\nIt's done.")):
        with pytest.raises(PermissionError):
            _execute_sql(response, engine)
    _assert_unchanged(engine)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("raw", [
    "```{label}\n{sql}\n```", "Here it is:\n```{label}\n{sql}\n```\nIt's done.", "```{label}\n{sql}",
    "Select the customer's rows:\n```{label}\n{sql}\n```", "<think>SELECT 0;</think>\n```{label}\n{sql}\n```",
])
@pytest.mark.parametrize("sql", [
    "DELETE FROM products\nWHERE id IN (\nSELECT id FROM products\n)", "INSERT INTO t\nSELECT 'x', 2",
    "CREATE TABLE other AS\nSELECT 1", "DELETE FROM t; SELECT 1", "EXPLAIN\nSELECT 1", "-- note\nUPDATE t SET s = (\nSELECT 'x')",
])
def test_block_reaches_validation_whole(dialect, raw, sql):
    engine = MagicMock()
    engine.dialect.name = dialect
    for label in ("sql", "SQL", "postgresql", "t-sql"):
        cleaned = _clean_sql(raw.format(label=label, sql=sql), dialect)
        assert cleaned == sql
        with pytest.raises(PermissionError):
            _execute_sql(cleaned, engine)
    for label in ("", "postgres", "text"):
        with pytest.raises(PermissionError):
            _execute_sql(_clean_sql(raw.format(label=label, sql=sql), dialect), engine)
    with pytest.raises(PermissionError):
        _execute_sql(_clean_sql(f"```sql\n{sql}\n```\nThen read:\n```sql\nSELECT 1\n```", dialect), engine)
    with pytest.raises(PermissionError):
        _execute_sql(_clean_sql(f"```sql {sql}```", dialect), engine)
    engine.connect.assert_not_called()


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("label", ["", "sql", "postgres", "mariadb", "text"])
@pytest.mark.parametrize("intro", ["", "Primero:\n", "Select the rows to remove:\n", "Select the customer's rows:\n", "<think>SELECT 0;</think>\n"])
@pytest.mark.parametrize("content", [
    "DELETE FROM products", "DELETE FROM products WHERE s = 'it''s'", "INSERT INTO t\nSELECT 'x', 2", "PRAGMA user_version = 5",
    # A description cannot be told from a statement, so it is rejected too.
    "t(s, update)",
])
def test_first_block_is_not_skipped_for_a_later_query(dialect, label, intro, content):
    engine = MagicMock()
    engine.dialect.name = dialect
    for later in ("```sql\nSELECT 2\n```", "```\nSELECT 2\n```", "SELECT 2;", '{"sql": "SELECT 2"}'):
        cleaned = _clean_sql(f"{intro}```{label}\n{content}\n```\nLuego:\n{later}", dialect)
        assert cleaned == content
        with pytest.raises(PermissionError):
            _execute_sql(cleaned, engine)
    engine.connect.assert_not_called()


@pytest.mark.parametrize("dialect", ["postgresql", "mysql"])
@pytest.mark.parametrize("sql", [
    "(SELECT name FROM a LIMIT 5)\nUNION ALL\nSELECT name FROM b",
    "(\nSELECT name FROM a LIMIT 5\n)\nUNION ALL\n(\nSELECT name FROM b\n)",
])
def test_parenthesized_union_runs_whole(dialect, sql):
    engine = MagicMock()
    engine.dialect.name = dialect
    conn = engine.connect.return_value.__enter__.return_value
    for raw in (
        "{}", "```sql\n{}\n```", "```\n{}\n```", "```{}```", "Here it is:\n{};\n\nIt's done.", "<think>a</think>\n{}",
        "Select the names:\n```sql\n{}\n```\nIt's done.",
    ):
        cleaned = _clean_sql(raw.format(sql), dialect)
        assert cleaned.rstrip(";") == sql
        _execute_sql(cleaned, engine)
        assert conn.exec_driver_sql.call_args.args[0] == cleaned
    with pytest.raises(PermissionError):
        _execute_sql(_clean_sql(f"Here is the query\n{sql}", dialect), engine)


def test_parentheses_do_not_hide_a_write():
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    for sql in (
        "(DELETE FROM t)", "(WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d)", "(SELECT 1 INTO other)",
        "(SELECT 1); DELETE FROM t", "(SELECT * FROM t FOR UPDATE)", "((WITH x AS (SELECT 1) UPDATE t SET n = 1))", "(", "()",
    ):
        with pytest.raises(PermissionError):
            _execute_sql(sql, engine)
    engine.connect.assert_not_called()


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("sql", [
    "SELECT name FROM products LIMIT 10;", "SELECT name FROM products;", "select name from products;", "SELECT 1;",
    "SELECT name FROM products WHERE s = 'a: b';", "WITH x AS (\nSELECT name FROM products\n)\nSELECT name FROM x;",
])
@pytest.mark.parametrize("rest", [
    "\n```", "\n\nExample output:\n```\n| name |\n```", "\n\nExample output:\n```text\n| name |\n```", "\n```\n| name |\n```",
    "\n\nExample output:\n```\n| name |\n```\nOr sorted:\n```sql\nSELECT name FROM products ORDER BY name\n```",
    "\n\nOr sorted:\n```sql\nSELECT name FROM products ORDER BY name\n```",
    "\n\nExample output:\n```json\n{\"name\": \"x\"}\n```\nOr:\n{\"sql\": \"SELECT 2\"}",
])
def test_finished_query_is_not_an_introduction(dialect, sql, rest):
    assert _clean_sql(f"{sql}{rest}", dialect) == sql
    assert _clean_sql(f"Here it is:\n{sql}{rest}", dialect) == sql


@pytest.mark.parametrize("label", ["", "text", "json", "markdown"])
def test_unfinished_query_ends_at_a_block_that_is_not_sql(label):
    raw = f"SELECT s FROM t\n\n```{label}\n| s |\n```\nOr sorted:\n```sql\nSELECT 2\n```"
    assert _clean_sql(raw) == "SELECT s FROM t"


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("intro", [
    "Select all products, sorted by price:", "Select all products (active only):", "With orders (paid only) we get:",
    "Select the customer's orders, newest first:", "Select the 5 best products, by price (in USD) - 2024:",
    "With orders (paid only), as you asked:", "With total as the label:", "Select every product/category pair, i.e. all:",
    "Select the customer's orders, newest first.", "Select all products, sorted by price", "Select products where price > 5:",
])
@pytest.mark.parametrize("sql", [
    "SELECT * FROM products", "SELECT * FROM products WHERE s = 'paid'", "WITH x AS (\nSELECT 1\n)\nSELECT * FROM x",
])
def test_introduction_with_any_punctuation(dialect, intro, sql):
    for outro in ("", "\nIt's sorted.", "\nThe 'paid' ones.", "\nOnly 'paid' ones, so it's short.", "\nOutput:\n```\n| n |\n```"):
        for raw in (f"{intro}\n```sql\n{sql}\n```", f"{intro}\n\n```\n{sql}\n```", f"Sure!\n{intro}\n```postgres\n{sql}\n```"):
            assert _clean_sql(raw + outro, dialect) == sql
    if intro.endswith(":"):
        for outro in ("This reads one table.", "It reads one table; that's all."):
            assert _clean_sql(f"{intro}\n{sql};\n\n{outro}", dialect) == f"{sql};"


@pytest.mark.parametrize("sql", [
    "WITH x AS (\n-- base rows:\nSELECT 1 AS n\n) SELECT n FROM x", "SELECT * FROM (\n-- rows:\nSELECT 1)",
    "SELECT 'the rows:\nSELECT 2'", "SELECT 1 WHERE 'a' IS'the rows:\nSELECT 2'", "SELECT '{\"sql\": \"SELECT 2\"}'",
    "SELECT 'a' AS n, '\n{\"sql\": \"SELECT 2\"}' AS s",
])
def test_nested_text_is_not_another_answer(engine, sql):
    for raw in (sql, f"{sql};\n\nIt's done.", f"```sql\n{sql}\n```", json.dumps({"sql": sql})):
        assert _clean_sql(raw).rstrip(";") == sql
        _execute_sql(_clean_sql(raw), engine)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("sql", [
    "SELECT 1", 'SELECT "a b" FROM t\nWHERE s = \'it\'\'s\'', "SELECT '```sql\nSELECT 2\n```'", "SELECT 1 -- <think>\nWHERE 0; -- </think>",
    "SELECT 1; SELECT 2", "DELETE FROM t WHERE s IN (\nSELECT s FROM t)", "SELECT 'oops:\nSELECT 2", r"SELECT 'a\'b'", "SELECT '}{'",
    "(SELECT 1)\nUNION\nSELECT 2", "SELECT X'01'='```sql\nSELECT 2\n```'", "SELECT 1 ```` WHERE 0",
])
def test_json_answer_is_taken_whole(dialect, sql):
    answer = json.dumps({"sql": sql})
    for raw in (
        "{}", "```json\n{}\n```", "```\n{}\n```", "Here's the query:\n{}\nIt's done.", "Here it is: {}", "```json\n{}",
        "<think>SELECT 0; {{\"sql\": \"SELECT 0\"}}</think>\n{}", "Select the customer's rows:\n{}", "Select all rows: {}",
        "Select all rows, sorted:\n```json\n{}\n```\nOr:\n```sql\nSELECT 3\n```", "{}\n```sql\nSELECT 3\n```",
    ):
        assert _clean_sql(raw.format(answer), dialect) == sql
    assert _clean_sql(json.dumps({"reasoning": "SELECT:\nSELECT 0", "sql": sql}, indent=2), dialect) == sql


def test_json_answer_with_raw_line_breaks(engine):
    assert _execute_sql(_clean_sql('{"sql": "SELECT 1\n+ 2"}'), engine)[1] == [[3]]


@pytest.mark.parametrize("raw", [
    '{"sql": "SELECT "update" FROM t"}', '{"sql": "SELECT 1', '{"sql": null}', '{"sql": ["SELECT 1", "SELECT 2"]}', '{"sql": ""}',
    '```json\n{"sql": "DELETE FROM "t"\nSELECT 1"}\n```', 'Here it is:\n{"sql": "SELECT "s"\nSELECT 2"}',
    '{"reason": "a "b"", "sql": "SELECT 1"}',
])
def test_broken_json_answer_can_be_repaired(engine, raw):
    with pytest.raises(ValueError, match="valid JSON"):
        _execute_sql(_clean_sql(raw), engine)


@pytest.mark.parametrize("raw", [
    "The SQL is SELECT * FROM t", "Sure! SELECT 1", "The SQL is: SELECT * FROM t",
    "The SQL is `SELECT * FROM products`",
    "The top-10 query is SELECT * FROM products",
    "Here is the query - SELECT * FROM products",
    "The products_table query is SELECT * FROM products",
    "Sure!! SELECT * FROM products",
    "Here is the query (top 10) SELECT * FROM products",
    "The query for customers' orders is SELECT * FROM orders",
])
def test_inline_read_introduction_can_be_repaired(engine, raw):
    with pytest.raises(ValueError, match="requested format"):
        _execute_sql(_clean_sql(raw), engine)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
@pytest.mark.parametrize("raw", [
    "Sure!\nThe command is: DELETE FROM products",
    "To drop the 'products' table, run: DROP TABLE products.",
    "Use `products`; then: drop table products",
    "DROP TEMPORARY TABLE t.",
    "CREATE UNIQUE INDEX i ON products (name).",
    "DELETE IGNORE FROM products.",
    "LOCK TABLES products WRITE.",
    "CREATE OR REPLACE VIEW v AS SELECT * FROM products",
    "CREATE TEMP TABLE b AS SELECT * FROM products",
    "INSERT IGNORE INTO a SELECT * FROM b",
    "INSERT a SELECT * FROM b",
    "The words 'grant', 'vacuum', and 'delete from' are examples.",
    "Select the obsolete products, then run: DELETE FROM products",
    "Select the rows to remove:\nDELETE FROM products",
    "Sure!\nSelect the obsolete products, then run: DELETE FROM products",
    "Select obsolete products, then run: DELETE FROM products",
    "Select the rows, then run:\nDELETE FROM products WHERE id IN (\nSELECT id FROM products)",
    "LOAD DATA INFILE '/tmp/products.csv' INTO TABLE products",
    "DELETE t1, t2 FROM t1 JOIN t2 ON t1.id = t2.id",
    "Sure!\nDELETE t1.*, t2.* FROM t1 JOIN t2 ON t1.id = t2.id",
    "TRUNCATE products, orders;",
    "The command is: TRUNCATE products, orders",
    "GRANT FILE ON *.* TO app",
    "REVOKE PROCESS ON shop.* FROM app",
    "UPSERT INTO products (id) VALUES (1)",
    "VACUUM main INTO '/tmp/copy.db'",
    "Run TRUNCATE products to clear it",
    "Select all out-of-stock products, then run: DELETE FROM products",
    "Select the customer's out-of-stock products, then run: DELETE FROM products",
    # Only the apostrophe exception reads this one as prose: no article follows Select.
    "Select customer's out-of-stock products, then run: DELETE FROM products",
    "Here is the query: SELECT id, active AND stock IS NULL AS ok INTO backup FROM products",
    "Here is the query: select id, active and not archived as ok into backup from products",
    "Here is the query: SELECT a OR b INTO backup FROM products",
    "Here is the query: SELECT CASE WHEN a AND b THEN 1 END AS ok INTO backup FROM products",
    "Here is the query: SELECT 'Black and White Edition' AS name INTO backup FROM products",
    "Here is the query: SELECT \"salt or pepper mill\", 'a;b' INTO backup FROM products",
    "Run TRUNCATE products first",
    "Execute: TRUNCATE products\nThis clears the table.",
    "Execute TRUNCATE products now.",
    "Run TRUNCATE products and reload the data.",
    "Run TRUNCATE operations.events now",
    # Quotes that pair wrongly must not hide INTO.
    r"Here is the query: SELECT 'it\'s' AS n INTO backup FROM products WHERE x = 'a'",
    r"Here is the query: select 'it\'s' as n into backup from products where x = 'a'",
    "Here is the query: SELECT id -- customers' ids\nINTO backup FROM products WHERE s = 'a'",
    "Here is the query: SELECT id -- customer's id\nINTO backup FROM products WHERE s = 'a'",
    # Only the apostrophe inside a word lets these two be read: the ; in a value stops the other reading.
    "Here is the query: SELECT id -- customer's id\n, 'a;b' INTO backup FROM products WHERE s = 'x'",
    "Here is the query: select id -- customer's id\n, 'a;b' into backup from products where s = 'x'",
    "Here is the query: SELECT id, active AND visible shown INTO backup FROM products",
    "Here is the query: SELECT CASE WHEN x THEN a AND b ELSE 0 END AS ok INTO backup FROM products",
    "Here is the query: select case when x then a and b else 0 end as ok into backup from products",
    r"Here is the query: SELECT 'C:\' AS p INTO backup FROM products WHERE x = 'a'",
    "Here is the query: SELECT id # customer's id\nINTO backup FROM products WHERE s = 'a'",
    "Here is the query: SELECT id /* customer's\nid */ INTO backup FROM products WHERE s = 'a'",
    "Run TRUNCATE queries first",
    "Why not run TRUNCATE products, then reload.",
    "Run TRUNCATE products, then reload.",
    "Run TRUNCATE products: this empties it.",
    "Run TRUNCATE products if you want to empty it.",
    "Execute TRUNCATE products when the import ends.",
    "Run TRUNCATE products unless you need the rows.",
    # Only skipping the comment finds INTO: its apostrophe would open a value that holds it.
    "Here is the query: SELECT id /* customers' ids */ INTO backup FROM products WHERE s = 'a'",
    "Execute TRUNCATE operations first, then reload.",
    "CALL purge_products()",
    "DO $$ BEGIN PERFORM purge_products(); END $$",
    "SET search_path = public",
    "COMMENT ON TABLE products IS 'obsolete'",
    "The SQL is SELECT * INTO backup_products FROM products",
    "Sure! SELECT * FROM products INTO OUTFILE '/tmp/x'",
    "The SQL is SELECT * FROM products FOR UPDATE",
    *(f"Run this: {verb} t." for verb in (
        "ALTER", "ATTACH", "COPY", "CREATE", "DELETE", "DETACH", "DROP", "GRANT", "INSERT", "LOCK", "MERGE",
        "PRAGMA", "REINDEX", "RENAME", "REPLACE", "REVOKE", "TRUNCATE", "UPDATE", "UPSERT", "VACUUM",
    )),
])
def test_response_without_a_query_that_mentions_a_write_is_refused(dialect, raw):
    engine = MagicMock()
    engine.dialect.name = dialect
    with pytest.raises(PermissionError, match="mentioned a write command"):
        _execute_sql(_clean_sql(raw, dialect), engine)
    engine.connect.assert_not_called()


@pytest.mark.parametrize("raw", [
    "The query for the 'products' table is SELECT * FROM products",
    "The query for the `products` table is SELECT * FROM products",
    "Read it all; SELECT * FROM products",
    "The query, i.e. the one for all rows, is SELECT * FROM products",
    "EXPLAIN SELECT * FROM t",
    "NOT VALID SQL $$$$$$$$$",
    "I cannot tell when the rows were updated or created_at was set.",
    "<think>Never DROP anything.</think>\nI cannot answer that.",
    "Select the customer's orders: SELECT * FROM orders",
    "Select the customer's orders is SELECT * FROM orders",
    "Select all rows; SELECT * FROM products",
    "Select all products; SELECT * FROM products",
    "Select all out-of-stock products; SELECT * FROM products",
    "I am not set up to answer that.",
    "I was not set out to do that.",
    "I cannot select and split customers into segments from this data.",
    "I cannot select customers and split them into segments from this data.",
    "I cannot run truncate operations on this data.",
    "I cannot run TRUNCATE operations on this data.",
    "I won't run TRUNCATE products, but I can list them.",
    "I won’t run TRUNCATE products, but I can list them.",
    "I'm unable to run TRUNCATE products, but I can list them.",
    "I'm not able to run TRUNCATE products, but I can list them.",
    "I can’t run TRUNCATE products, but I can list them.",
    "I will not run TRUNCATE products, but I can list them.",
    "I cannot run TRUNCATE products, but I can list them.",
    "I can't run TRUNCATE directly, but I can preview the rows.",
    "I will not execute TRUNCATE on this data.",
    "I cannot run TRUNCATE operations, as this connection is read-only.",
    "I cannot run TRUNCATE operations to remove rows.",
    "I cannot run TRUNCATE statements here.",
    "I cannot run TRUNCATE for you.",
    "I cannot run TRUNCATE with this read-only connection.",
    "I cannot execute TRUNCATE instructions here.",
    "Here is the query: SELECT name FROM products WHERE note = 'moved into stock from supplier'",
    "Here is the query: select name from products where note = 'moved into stock from supplier'",
    'Here is the query: SELECT name FROM products WHERE note = "moved into stock from supplier"',
    "Here is the query: SELECT name -- moved into stock from supplier\nFROM products",
    "Here is the query: SELECT name /* moved into stock from supplier */ FROM products",
    'Here is the query: SELECT REPLACE(name, "-", " ") FROM products',
    "Here is the query: SELECT TRUNCATE(AVG(price), 2) FROM products",
    "To create the ranking: SELECT * FROM products",
    'The SQL is SELECT REPLACE(name, "-", " ") FROM products',
    "The query to list grant amounts is SELECT * FROM grants",
    "I cannot create a query because there is no sales table.",
    "Please update your question to specify a date.",
    "I could not find vacuum cleaners in the schema.",
    "Sure!\nI cannot create a query without a date.",
])
def test_response_without_a_query_or_a_write_can_be_repaired(engine, raw):
    with pytest.raises(ValueError, match="requested format"):
        _execute_sql(_clean_sql(raw), engine)


@pytest.mark.parametrize(("dialect", "raw"), [
    # # is an operator in PostgreSQL, and only MySQL needs a space after --.
    ("postgresql", "Here is the query: SELECT id # 1 INTO backup FROM products"),
    ("postgresql", "Here is the query: SELECT id --customers' ids\nINTO backup FROM products WHERE s = 'a'"),
    ("postgresql", "Here is the query: SELECT id --customers' ids\rINTO backup FROM products WHERE s = 'a'"),
    ("sqlite", "Here is the query: SELECT id --customers' ids\nINTO backup FROM products WHERE s = 'a'"),
    ("mysql", "Here is the query: SELECT id # customers' ids\nINTO backup FROM products WHERE s = 'a'"),
    ("postgresql", "Here is the query: SELECT $$customers' ids$$ AS n INTO backup FROM products WHERE s = 'a'"),
    ("postgresql", "Here is the query: SELECT $$x$$INTO backup FROM products"),
    ("postgresql", "Here is the query: SELECT $tag$x$tag$INTO backup FROM products"),
    ("postgresql", "Here is the query: SELECT 1.INTO backup FROM products"),
    ("postgresql", "Here is the query: SELECT 10.INTO backup FROM products"),
    # A $ inside a name opens no value.
    ("postgresql", "Here is the query: SELECT a$$ INTO backup FROM products WHERE s = $$x$$"),
])
def test_select_into_around_dialect_syntax_is_refused(dialect, raw):
    with pytest.raises(PermissionError, match="mentioned a write command"):
        validate_read_query(_clean_sql(raw, dialect), dialect)


@pytest.mark.parametrize(("dialect", "raw"), [
    ("mysql", "Here is the query: SELECT name # moved into stock from supplier\nFROM products"),
    ("postgresql", "Here is the query: SELECT name --moved into stock from supplier\nFROM products"),
    ("postgresql", "Here is the query: SELECT id # 1, $$moved into stock from supplier$$ FROM products"),
    ("postgresql", "Here is the query: SELECT id # p.into stock FROM products p"),
    ("postgresql", "Here is the query: SELECT $tag$' $TAG$ into stock from supplier '$tag$ FROM products"),
    ("postgresql", "Here is the query: select $note$it's $$ moved into stock from supplier$note$ from products"),
])
def test_into_inside_dialect_syntax_can_be_repaired(dialect, raw):
    with pytest.raises(ValueError, match="requested format"):
        validate_read_query(_clean_sql(raw, dialect), dialect)


def test_other_json_is_not_an_answer(engine):
    for raw in (
        'A row is:\n{"s": "delete"}\nThe query:\n```sql\nSELECT 1\n```', '```json\n{"s": 1}\n```\nThe query:\nSELECT 1;',
        'A row is:\n{"s": oops}\nThe query:\nSELECT 1;',
    ):
        assert _execute_sql(_clean_sql(raw), engine)[1] == [[1]]


@pytest.mark.parametrize(("dialect", "raw"), [
    ("postgresql", "ABORT;\nSELECT 1;"), ("postgresql", "abort;\nSELECT 1"), ("mysql", "USE other;\nSELECT 1;"),
    ("mysql", "USE other; # note\nSELECT 1"), ("mysql", "USE other;# it's; a note\r\nSELECT 1"),
    ("mysql", "Here's the SQL:\nUSE other; /* a */ # note\nSELECT 1"), ("mysql", "SHUTDOWN;\nSELECT 1"),
    ("postgresql", "MOVE NEXT FROM c;\nSELECT 1"),
])
def test_server_statement_before_the_query_is_not_executed(dialect, raw):
    engine = MagicMock()
    engine.dialect.name = dialect
    with pytest.raises(PermissionError):
        _execute_sql(raw, engine)
    engine.connect.assert_not_called()
    assert _clean_sql(raw, dialect).rstrip(";") == "SELECT 1"


@pytest.mark.parametrize(("dialect", "raw"), [
    ("postgresql", "SELECT 1;\nABORT;"), ("postgresql", "SELECT 1;\nABORT"), ("mysql", "SELECT 1;\nUSE other;"),
    ("mysql", "SELECT 1;\nuse other"), ("mysql", "SELECT 1;\nUSE `other db`;"),
    ("mysql", "SELECT 1;\nUSE /* note */ other # note"),
    ("mysql", "SELECT 1;\nUSE other\nThis selects the database."), ("mysql", "SELECT 1;\nUSE other; DELETE FROM t;"),
    ("mysql", "SELECT 1;\nUse this statement to clean up:\nDELETE FROM t;"), ("mysql", "SELECT 1;\nUSE `other"),
    ("mysql", "SELECT 1;\nSHOW TABLES # lists the tables."), ("mysql", "SELECT 1;\nSHUTDOWN;"),
    ("mysql", "SELECT 1;\nSHUTDOWN"), ("mysql", "SELECT 1;\nQuery #2: DELETE FROM t;"),
    ("mysql", "SELECT 1;\nSTOP REPLICA"), ("mysql", "SELECT 1;\nAnother one:\n/*!50000 DELETE FROM t */"),
    ("postgresql", "SELECT 1;\nMOVE NEXT FROM c;"), ("postgresql", "SELECT 1;\nMOVE NEXT FROM c"),
    ("postgresql", "SELECT 1;\nThen:\nSECURITY LABEL ON TABLE t IS 'x'"),
    ("postgresql", "SELECT 1;\nCREATE TABLE la AS SELECT 2"), ("mysql", "SELECT 1;\nCREATE TABLE la AS SELECT 2"),
    ("postgresql", "SELECT 1;\nThis returns one\nvacuum"),
    ("postgresql", "SELECT 1;\nThis returns one\nvacuum full t"),
    ("postgresql", "SELECT 1;\nGRANT SELECT ON la TO bob"), ("postgresql", "SELECT 1;\nDROP SCHEMA la CASCADE"),
    ("postgresql", "SELECT 1;\nTRUNCATE la CASCADE"), ("postgresql", "SELECT 1;\ncopy la to '/tmp/x'"),
    ("postgresql", "SELECT 1;\nSELECT la::int, los x FROM t"), ("postgresql", "SELECT 1;\nselect n::int from t"),
    ("postgresql", "SELECT 1;\nshow search_path"), ("postgresql", "SELECT 1;\nset role admin"),
    ("mysql", "SELECT 1;\nThis returns one\nshutdown"), ("mysql", "SELECT 1;\nThis returns one\nuse other"),
    ("mysql", "SELECT 1;\nshow full columns from la"), ("mysql", "SELECT 1;\nShow tables"),
    ("mysql", "SELECT 1;\nstop replica"), ("mysql", "SELECT 1;\nLOCK TABLES la READ"),
    ("postgresql", "SELECT 1;\nalter system set x = 1"), ("postgresql", "SELECT 1;\nCREATE POLICY la ON t"),
    ("mysql", "SELECT 1;\nstart replica"), ("mysql", "SELECT 1;\nHANDLER la OPEN"),
])
def test_server_statement_after_the_query_is_not_executed(dialect, raw):
    engine = MagicMock()
    engine.dialect.name = dialect
    with pytest.raises(PermissionError):
        _execute_sql(raw, engine)
    engine.connect.assert_not_called()
    assert _clean_sql(raw, dialect) == "SELECT 1;"


def test_cleanup_does_not_run_the_second_statement(engine, tmp_path):
    target = tmp_path / "other.db"
    limit = "PRAGMA hard_heap_limit"
    db = sqlite3.connect(":memory:")
    try:
        before = db.execute(limit).fetchone()
        for second in (f"{limit} = 1000000000", f"ATTACH '{target.as_posix()}' AS la", f"VACUUM INTO '{target.as_posix()}'"):
            raw = f"SELECT 1;\n{second}"
            with pytest.raises(PermissionError):
                _execute_sql(raw, engine)
            assert _execute_sql(_clean_sql(raw), engine)[1] == [[1]]
        assert db.execute(limit).fetchone() == before
    finally:
        db.close()
    assert not target.exists()


def test_rejection_does_not_log_the_query(engine):
    with patch("app.agent.logger.error") as log, pytest.raises(PermissionError):
        _execute_sql(f"DELETE FROM t WHERE s = 'secret-start{' ' * 200}secret-end'", engine)
    log.assert_called_once()
    assert "secret" not in str(log.call_args)


@pytest.mark.parametrize("sql", [
    "INSERT INTO t VALUES ('a', 2)", "UPDATE t SET s = 'a'", "DELETE FROM t", "DROP TABLE t",
    "REPLACE INTO t VALUES ('b', 3)", "PRAGMA user_version = 5", "PRAGMA journal_mode",
    "ATTACH DATABASE '{file}' AS other", "DETACH other", "VACUUM INTO '{file}'",
    "WITH x AS (SELECT 1) DELETE FROM t", "WITH x AS (SELECT 1) UPDATE t SET s='x'",
    "WITH x AS (SELECT 1) INSERT INTO t SELECT 'x', 2", "SELECT 1; SELECT 2", "SELECT 1;;",
    "WITH x AS (SELECT 1) REPLACE INTO t SELECT 'x', 2", "SELECT 1; REPLACE INTO t VALUES ('b', 3)",
    "/* SELECT */ -- ok\nDELETE FROM t", "SELECT 'oops", 'SELECT "oops', "SELECT 1 /*",
    "SELECT 1 INTO other", "SELECT 1; DELETE FROM t", "SELECT 1; /* x */ SELECT 2",
])
def test_rejected_without_side_effects(engine, tmp_path, sql):
    target = tmp_path / "other.db"
    with pytest.raises(PermissionError):
        _execute_sql(sql.format(file=target.as_posix().replace("'", "''")), engine)
    _assert_unchanged(engine)
    assert not target.exists()


@pytest.mark.parametrize(("sql", "expected"), [
    ("SELECT name, type FROM pragma_table_info('t')", [["s", "TEXT"], ["update", "INTEGER"]]),
    ("SELECT name FROM pragma_table_xinfo('t')", [["s"], ["update"]]),
    ("SELECT * FROM pragma_foreign_key_list('t')", []),
    ("SELECT * FROM pragma_index_list('t')", []),
    ("SELECT * FROM pragma_index_info('missing')", []),
])
def test_schema_reads_in_select(engine, sql, expected):
    assert _execute_sql(sql, engine)[1] == expected


def test_fts5_match_is_read_only(tmp_path):
    path = tmp_path / "search.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(body)")
        db.execute("INSERT INTO docs VALUES ('x marks the spot'), ('other')")
    engine = _make_readonly_engine(f"sqlite:///{path}")
    try:
        assert _execute_sql("SELECT * FROM docs WHERE docs MATCH 'x'", engine)[1] == [["x marks the spot"]]
    finally:
        engine.dispose()


@pytest.mark.parametrize("sql", [
    "PRAGMA table_info('t')",
    "PRAGMA data_version",
    "SELECT * FROM pragma_user_version",
    "SELECT * FROM pragma_journal_mode",
])
def test_schema_exception_does_not_allow_other_pragmas(engine, sql):
    with pytest.raises(PermissionError):
        _execute_sql(sql, engine)
    _assert_unchanged(engine)


def test_schema_after_each_outcome(engine, monkeypatch):
    # Exercise the database barrier independently of the lexical check.
    monkeypatch.setattr("app.agent.validate_read_query", lambda *_: None)
    for sql, error in [
        ("SELECT * FROM t", None),
        ("WITH x AS (SELECT 1) DELETE FROM t", PermissionError),
        ("WITH x AS (SELECT 1) UPDATE t SET s = 'changed'", PermissionError),
        ("WITH x AS (SELECT 1) INSERT INTO t SELECT 'added', * FROM x", PermissionError),
        ("SELECT missing FROM t", OperationalError),
    ]:
        if error:
            with pytest.raises(error):
                _execute_sql(sql, engine)
        else:
            _execute_sql(sql, engine)
        assert get_schema_info(engine)["t"]["row_count"] == 1
        assert "TABLE t" in get_schema_ddl(engine)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT * FROM t").all() == [("delete", 1)]
            assert conn.exec_driver_sql("PRAGMA user_version").scalar() == 0


@pytest.mark.parametrize(("dialect", "sql", "begin"), [
    ("postgresql", r"SELECT E'it\'s; DELETE', $$; DROP$$, $tag$' INTO$tag$", "SET TRANSACTION READ ONLY"),
    ("mysql", "SELECT 'it\\'s; DROP', `update` # INTO\n;", "START TRANSACTION READ ONLY"),
])
def test_server_read_transaction(dialect, sql, begin):
    engine = MagicMock()
    engine.dialect.name = dialect
    conn = engine.connect.return_value.__enter__.return_value
    _execute_sql(sql, engine)
    assert [c.args[0] for c in conn.exec_driver_sql.call_args_list] == [begin, sql]
    engine.connect.return_value.__exit__.assert_called_once()


@pytest.mark.parametrize(("dialect", "sql"), [
    ("mysql", "SELECT TRUNCATE(AVG(price), 2) FROM products"),
    ("mysql", "SELECT INSERT(name, 1, 2, 'x'), REPLACE(name, 'a', 'b') FROM products"),
    ("mysql", "SELECT p.update, p.delete FROM p"),
    ("mysql", "SELECT p.into FROM p"),
    ("postgresql", "SELECT 1 AS into"),
    ("postgresql", "SELECT $día$delete; -- drop$día$"),
    ("postgresql", "SELECT p.into FROM p"),
    ("postgresql", "SELECT delete, count(update) AS drop FROM p WHERE (delete = true)"),
    ("postgresql", "WITH delete AS (SELECT 1 AS update) SELECT update FROM delete"),
    ("postgresql", "SELECT * FROM p WHERE (delete IS NULL)"),
    ("postgresql", "SELECT * FROM p WHERE (update IN (1, 2))"),
    ("postgresql", "SELECT CAST(update AS TEXT) FROM p"),
    ("postgresql", "SELECT (a + b) update FROM p"),
    ("postgresql", 'SELECT (a + b) delete, key update FROM "p"'),
    ("postgresql", "SELECT * FROM json_to_record('{}') AS (update text, delete text)"),
    ("postgresql", "SELECT * FROM unnest(ARRAY[1]) WITH ORDINALITY update"),
    ("postgresql", "WITH x(update, delete) AS (SELECT 1, 2) SELECT (update) delete FROM x WHERE (delete IS NULL)"),
    ("postgresql", "WITH recursive AS NOT MATERIALIZED (SELECT 1 AS n), delete AS (SELECT 2) (SELECT n FROM recursive)"),
    ("postgresql", "WITH RECURSIVE x(delete) AS (SELECT 1) SEARCH BREADTH FIRST BY delete SET update SELECT * FROM x"),
    ("postgresql", "WITH RECURSIVE x(delete) AS (SELECT 1) CYCLE delete SET update USING delete SELECT * FROM x"),
])
def test_server_reads_with_statement_words(dialect, sql):
    engine = MagicMock()
    engine.dialect.name = dialect
    conn = engine.connect.return_value.__enter__.return_value
    _execute_sql(sql, engine)
    assert conn.exec_driver_sql.call_args.args[0] == sql


_RECURSIVE = "WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM x WHERE n < 2)"


@pytest.mark.parametrize(("dialect", "sql"), [
    ("mysql", "SELECT 1 /*! INTO OUTFILE 'a' */"), ("mysql", "SELECT 1 INTO DUMPFILE 'x'"),
    ("mysql", "SELECT 1 INTO OUTFILE 'x'"), ("mysql", "SELECT 1--2 INTO OUTFILE 'x'"),
    ("mysql", "SELECT p.into INTO OUTFILE 'x' FROM p"),
    ("mysql", "SELECT 1. INTO DUMPFILE 'x'"),
    ("mysql", "SELECT @a. INTO OUTFILE '/tmp/x'"),
    ("mysql", "SELECT @día. INTO OUTFILE '/tmp/x'"),
    ("mysql", "SELECT @í. INTO DUMPFILE '/tmp/x'"),
    ("mysql", "SELECT @a. INTO DUMPFILE '/tmp/x'"),
    ("mysql", "SELECT @a.b. INTO OUTFILE '/tmp/x'"),
    ("postgresql", "SELECT 1 /* /*/ ' */ */; COMMIT; DELETE FROM products; --'"),
    ("postgresql", "SELECT 1 AS into INTO tmp"),
    ("postgresql", "SELECT $día$unclosed$dia$"),
    ("mysql", "SELECT 1 # ignored\n INTO OUTFILE 'a'"), ("mysql", "SELECT `oops"),
    ("mysql", "SELECT 'a' --\v'\nINTO OUTFILE '/tmp/x' #'"),
    ("mysql", "SELECT 'a' --\x01'\nINTO OUTFILE '/tmp/x' #'"),
    ("postgresql", "SELECT E'a'\n'\\' '; COMMIT; DELETE FROM products; --'"),
    ("postgresql", "SELECT E'a' -- continued\n'\\' '; COMMIT; DELETE FROM products; --'"),
    ("postgresql", "SELECT $$oops"), ("postgresql", "SELECT E'unclosed\\'"),
    ("postgresql", "SELECT 1 INTO tmp"), ("postgresql", "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d"),
    ("postgresql", "WITH d AS (UPDATE t SET n = 1 RETURNING *) SELECT * FROM d"),
    ("postgresql", 'WITH d AS (UPDATE "t" SET n = 1 RETURNING *) SELECT * FROM d'),
    ("postgresql", "WITH d AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM d"),
    ("postgresql", "WITH d AS (WITH x AS (SELECT 1) DELETE FROM t RETURNING *) SELECT * FROM d"),
    ("mysql", "WITH x AS (SELECT 1) DELETE t FROM t JOIN x"), ("mysql", "WITH x AS (SELECT 1) UPDATE `t` SET n = 1"),
    ("mysql", "SELECT * FROM t FOR UPDATE"), ("postgresql", "SELECT * FROM t FOR NO KEY UPDATE;"),
    ("postgresql", "WITH d AS (MERGE INTO t USING s ON t.i = s.i WHEN MATCHED THEN DO NOTHING RETURNING *) SELECT * FROM d"),
    ("postgresql", "WITH s AS (SELECT 1) MERGE INTO t USING s ON true WHEN MATCHED THEN DO NOTHING"),
    ("postgresql", f"{_RECURSIVE} SEARCH DEPTH FIRST BY n SET ord DELETE FROM t"),
    ("postgresql", f"{_RECURSIVE} CYCLE n SET looped USING path UPDATE t SET n = 1"),
    ("postgresql", f"{_RECURSIVE} CYCLE n SET looped TO 'Y' DEFAULT 'N' USING path DELETE FROM t"),
    ("postgresql", f"{_RECURSIVE} SEARCH BREADTH FIRST BY n, set SET ord CYCLE n, m SET set USING using_ DELETE FROM t"),
    ("postgresql", f'{_RECURSIVE} SEARCH DEPTH FIRST BY U&"n" SET U&"!006f" UESCAPE \'!\' DELETE FROM t'),
    ("postgresql", f"{_RECURSIVE} SEARCH DEPTH FIRST BY n SET ord, d AS (DELETE FROM t RETURNING *) SELECT * FROM d"),
    ("postgresql", "WITH d AS NOT MATERIALIZED (DELETE FROM t RETURNING *) SELECT * FROM d"),
    ("postgresql", 'WITH U&"d" AS MATERIALIZED (UPDATE t SET n = 1 RETURNING *) SELECT * FROM U&"d"'),
    ("postgresql", "SELECT * FROM (WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d) AS x"),
    ("mysql", "WITH x AS (SELECT 1) UPDATE (t) SET n = 1"),
    ("mysql", "WITH x AS (SELECT 1 AS id) UPDATE (SELECT 1 AS id) AS d JOIN t ON t.id = d.id SET t.n = 1"),
    ("mysql", "WITH 1x AS (SELECT 1), y (id) AS (SELECT (2)) DELETE FROM t"),
])
def test_server_rejection_before_connect(dialect, sql):
    engine = MagicMock()
    engine.dialect.name = dialect
    with patch("app.agent.logger.error") as log, pytest.raises(PermissionError):
        _execute_sql(sql, engine)
    log.assert_called_once()
    engine.connect.assert_not_called()


@pytest.mark.parametrize(("dialect", "sql"), [
    ("postgresql", "SELECT `name` FROM products"), ("postgresql", "SELECT name FROM products WHERE id = $1"),
    ("postgresql", r"SELECT name FROM products WHERE name = \'x\'"),
    ("sqlite", r"SELECT name FROM products WHERE name = \'x\'"),
])
@pytest.mark.parametrize("wrapped", [False, True])
def test_common_syntax_errors_reach_the_database(dialect, sql, wrapped):
    engine = MagicMock()
    engine.dialect.name = dialect
    conn = engine.connect.return_value.__enter__.return_value
    conn.dialect._backslash_escapes = False
    cleaned = _clean_sql(f"```sql\n{sql}\n```" if wrapped else sql, dialect)
    _execute_sql(cleaned, engine)
    assert conn.exec_driver_sql.call_args.args[0] == sql


@pytest.mark.parametrize(("dialect", "sql"), [
    ("postgresql", "SELECT `a`; DELETE FROM t"), ("postgresql", "SELECT `a` INTO tmp"),
    ("postgresql", "SELECT `a'`; DELETE FROM t"), ("postgresql", "SELECT $1; DELETE FROM t"),
    ("postgresql", r"SELECT \'x\'; DELETE FROM t"), ("postgresql", "WITH d AS (DELETE FROM `t` RETURNING *) SELECT 1"),
    ("mysql", r"SELECT \NINTO OUTFILE '/tmp/x'"), ("mysql", "SELECT `a"), ("sqlite", "SELECT `a"),
])
def test_unknown_characters_do_not_hide_a_write(dialect, sql):
    engine = MagicMock()
    engine.dialect.name = dialect
    with pytest.raises(PermissionError):
        _execute_sql(sql, engine)
    engine.connect.assert_not_called()


@pytest.mark.parametrize(("dialect", "escapes", "ansi_quotes"), [
    ("mysql", False, False),
    ("mysql", True, True),
    ("postgresql", True, False),
])
def test_incompatible_quoting_mode(dialect, escapes, ansi_quotes):
    engine = MagicMock()
    engine.dialect.name = dialect
    conn = engine.connect.return_value.__enter__.return_value
    conn.dialect._backslash_escapes = escapes
    conn.dialect._server_ansiquotes = ansi_quotes
    with pytest.raises(PermissionError):
        _execute_sql(r"SELECT 'a\b'", engine)
    conn.exec_driver_sql.assert_not_called()


@pytest.mark.parametrize("dialect", ["mysql", "postgresql"])
def test_user_variables_do_not_return_to_the_pool(dialect):
    engine = MagicMock()
    engine.dialect.name = dialect
    conn = engine.connect.return_value.__enter__.return_value
    sql = "SELECT @n := @n + 1 AS pos, name FROM products, (SELECT @n := 0) AS r"
    _execute_sql(_clean_sql(sql, dialect), engine)
    assert conn.exec_driver_sql.call_args.args[0] == sql
    assert conn.invalidate.called == (dialect == "mysql")
    conn.exec_driver_sql.side_effect = [None, DBAPIError(None, None, Exception(1054, "unknown column"))]
    conn.invalidate.reset_mock()
    with pytest.raises(DBAPIError):
        _execute_sql(sql, engine)
    assert conn.invalidate.called == (dialect == "mysql")
    conn.exec_driver_sql.side_effect = None
    conn.invalidate.reset_mock()
    _execute_sql("SELECT @n FROM products", engine)
    conn.invalidate.assert_not_called()


@pytest.mark.parametrize("dialect", ["mysql", "postgresql"])
def test_database_readonly_denial(dialect):
    engine = MagicMock()
    engine.dialect.name = dialect
    conn = engine.connect.return_value.__enter__.return_value
    original = Exception(1792, "read only")
    if dialect == "postgresql":
        original.pgcode = "25006"
    conn.exec_driver_sql.side_effect = [None, DBAPIError(None, None, original)]
    with patch("app.agent.logger.error") as log, pytest.raises(PermissionError):
        _execute_sql("SELECT f()", engine)
    log.assert_called_once()
    engine.connect.return_value.__exit__.assert_called_once()
