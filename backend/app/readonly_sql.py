"""Extraction and lexical checks for model queries, and connection-scoped read barriers."""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

_INITIAL = r"[a-zA-Z_\x80-\U0010ffff]"
_WORD = re.compile(rf"{_INITIAL}(?:{_INITIAL}|[0-9$])*")
_DOLLAR = re.compile(rf"\$(?:{_INITIAL}(?:{_INITIAL}|[0-9])*)?\$")
_MYSQL_VARIABLE = re.compile(r"@[a-zA-Z0-9_.$\x80-\U0010ffff]+")
_LINE_END = re.compile(r"[\r\n]")
_PG_CONTINUATION = re.compile(r"(?:[ \t\f\v]*(?:--[^\r\n]*)?[\r\n])+[ \t\f\v]*'")
_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
_SCHEMA_PRAGMAS = {"table_info", "table_xinfo", "foreign_key_list", "index_list", "index_info"}
_CLOSING_LINE = re.compile(r"```[ \t\r]*(?:\n|\Z)")
_FENCE_LINE = re.compile(r"```[ \t]*[\w+.-]*[ \t\r]*(?:\n|\Z)")
_QUOTED = "<quoted>"
_FENCE = "```"
_BLOCKED = "Only a single read-only SELECT or WITH query is allowed."


def _quoted_end(sql: str, start: int, escapes: bool) -> int:
    quote = sql[start]
    i = start + 1
    while i < len(sql):
        if escapes and sql[i] == "\\":
            i += 2
        elif sql[i] != quote:
            i += 1
        elif sql.startswith(quote * 2, i):
            i += 2
        else:
            return i + 1
    raise PermissionError(_BLOCKED)


def _line_comment(sql: str, i: int, mysql: bool) -> bool:
    return (mysql and sql[i] == "#") or sql.startswith("--", i) and (
        not mysql or i + 2 == len(sql) or sql[i + 2] <= " " or sql[i + 2] == "\x7f"
    )


def _comment_end(sql: str, i: int, mysql: bool) -> int:
    end = sql.find("*/", i + 2)
    if end == -1 or (mysql and sql.startswith(("/*!", "/*M!"), i)) or sql.find("/*", i + 2, end + 1) != -1:
        raise PermissionError(_BLOCKED)
    return end + 2


def _skip_ignored(sql: str, i: int, dialect: str, *, inline_close: bool = False) -> int:
    """Return the position after any whitespace and comments starting at i."""
    mysql = dialect == "mysql"
    postgres = dialect == "postgresql"
    while i < len(sql):
        char = sql[i]
        if char in " \t\r\n\f":
            i += 1
            continue
        if _line_comment(sql, i, mysql):
            newline = _LINE_END.search(sql, i) if postgres else None
            end = newline.start() if newline else sql.find("\n", i)
            if end == -1:
                end = len(sql)
            if inline_close:
                # A single marker attached to the last word closes an inline
                # block. A detached marker or a marked-up example is content.
                line = sql[i:end].rstrip()
                marker = line.find(_FENCE)
                if marker > 0 and marker + len(_FENCE) == len(line) and not line[marker - 1].isspace():
                    return i + marker
            i = end
            continue
        if sql.startswith("/*", i):
            i = _comment_end(sql, i, mysql)
            continue
        break
    return i


def _tokens(sql: str, dialect: str, *, fenced: bool | None = None) -> Iterator[tuple[str, int, int]]:
    """Yield token, start and exclusive end, keeping quoted content opaque.

    None scans SQL only. Response bodies are either bare (False) or fenced (True).
    """
    mysql = dialect == "mysql"
    postgres = dialect == "postgresql"
    i = 0
    while (i := _skip_ignored(sql, i, dialect, inline_close=bool(fenced))) < len(sql):
        start = i
        char = sql[i]
        if fenced is not None and sql.startswith(_FENCE, i):
            # A bare response ends at a Markdown delimiter on its own line, which may
            # open a labeled block, but inline backticks are always SQL there.
            own_line = not sql[sql.rfind("\n", 0, i) + 1:i].strip()
            if (own_line and (_CLOSING_LINE if fenced else _FENCE_LINE).match(sql, i)) or (
                fenced and (postgres or not _identifier_at_marker(sql, i))
            ):
                yield _FENCE, i, i + len(_FENCE)
                return
        if postgres and char in "Ee" and sql.startswith("'", i + 1):
            i = _quoted_end(sql, i + 1, True)
            # PostgreSQL keeps escape mode across newline-separated segments.
            while continuation := _PG_CONTINUATION.match(sql, i):
                i = _quoted_end(sql, continuation.end() - 1, True)
        elif char in "'\"" or (char == "`" and not postgres):
            i = _quoted_end(sql, i, mysql and char != "`")
        elif dialect == "sqlite" and char == "[":
            end = sql.find("]", i + 1)
            if end == -1:
                raise PermissionError(_BLOCKED)
            i = end + 1
        elif postgres and (marker := _DOLLAR.match(sql, i)):
            end = sql.find(marker[0], marker.end())
            if end == -1:
                raise PermissionError(_BLOCKED)
            i = end + len(marker[0])
        elif mysql and (variable := _MYSQL_VARIABLE.match(sql, i)):
            # A trailing dot belongs to the user variable, not a column qualifier.
            i = variable.end()
        elif word := _WORD.match(sql, i):
            yield word[0].upper(), i, word.end()
            i = word.end()
            continue
        else:
            # Characters that open no literal are left for the database to report, so that the query
            # can be repaired. In MySQL, \N is a value that would hide the word written after it.
            if mysql and char == "\\":
                raise PermissionError(_BLOCKED)
            yield char, i, i + 1
            i += 1
            continue
        yield _QUOTED, start, i


def _identifier_at_marker(sql: str, i: int) -> bool:
    """At a name position, consume doubled backticks as SQL, not Markdown."""
    if not i or sql[i - 1] not in " \t(,." or sql[i + 3:i + 4] in ("", "\r", "\n"):
        return False
    try:
        end = _quoted_end(sql, i, False)
    except PermissionError:
        return False
    return "\n" not in sql[i:end] and (end == len(sql) or sql[end] in " \t\r\n,);.")


_THINKING = re.compile(r"<think>.*?</think>", re.I | re.S)
_LEADING_DRAFT = re.compile(r"\s*(?:(?:--[ \t]*)?<think>.*?</think>\s*)*", re.I | re.S)
_NAME = r"""(?:[\w$]+|"[^"\n]*"|`[^`\n]*`|\[[^\]\n]*\])(?:\.(?:[\w$]+|"[^"\n]*"|`[^`\n]*`))*"""
# One character of a SELECT ... INTO. "select and split customers into..." is a sentence, unless SELECT is written as
# SQL. AND and OR also join columns, as in "a AND b IS NULL" or "a OR NOT b".
_INTO_CHAR = (
    r"(?(sql_select)|(?!\b(?:and|or)\s+(?!not\b)[a-z]+\s+"
    r"(?!(?:is|in|as|not|like|ilike|between|glob|regexp|then|else|end|into)\b)[a-z]+\b))[^;]"
)
# What a SELECT ... INTO is read through without looking inside: apostrophes, comments and quoted values. Comments
# follow _line_comment: # opens one only in MySQL, which in turn needs a space after --.
_APOSTROPHE = r"(?<=\w)['’](?=(?:s|t|re|ve|ll)\b)"
_COMMENT = r"--[^\n]*|/\*(?s:.*?)\*/"
_MYSQL_COMMENT = r"(?:--(?=\s)|\#)[^\n]*|/\*(?s:.*?)\*/"
_POSTGRESQL_COMMENT = r"--[^\r\n]*|/\*(?s:.*?)\*/"
# A PostgreSQL value such as $$...$$ or $tag$...$tag$. The number keeps the group name unique in a pattern.
_DOLLAR_QUOTED = r"(?<![\w$])\$(?P<tag{0}>(?:[^\W\d]\w*)?)\$(?s:.*?)\$(?-i:(?P=tag{0}))\$"
_INTO_BOUNDARY = r"(?<![\w$.])"
# The shape of a statement that is not a read, not just its verb, which prose also uses.
_WRITE = rf"""\b(?:
    (?:create|drop|alter|rename|reindex)\s+(?:(?:or\s+replace|temp|temporary|unique|materialized|virtual|unlogged|global
        |local|recursive|fulltext|spatial|foreign|(?:algorithm|definer)\s*=\s*\S+)\s+)*
        (?:tables?|view|index|database|schema|user|role|procedure|function|trigger|type|sequence|extension|policy|event
        |server|tablespace|domain|publication|subscription|group|system)\b
    |delete\s+(?:(?:low_priority|quick|ignore)\s+)*(?:{_NAME}(?:\.\*)?(?:\s*,\s*{_NAME}(?:\.\*)?)*\s+)?from\b
    |insert\s+(?:(?:or\s+\w+|low_priority|delayed|high_priority|ignore)\s+)*(?:into\b|{_NAME}\s*(?:\(|(?:values|select|set)\b))
    |upsert\s+into\b
    |replace\s+(?:(?:low_priority|delayed)\s+)?(?:into\b|{_NAME}\s+(?:values|select|set)\b)
    |update\s+(?:(?:or\s+\w+|only|low_priority|ignore)\s+)*{_NAME}(?:\s+(?:as\s+)?\w+)?\s+set\b
    |merge\s+(?:into\b|{_NAME}(?:\s+(?:as\s+)?\w+)?\s+using\b)
    |truncate\s+(?:(?:table|only)\b|{_NAME}(?:\s*,\s*{_NAME})*\s+(?:cascade|restart|continue)\b
        |{_NAME}(?:\s*,\s*{_NAME})+\s*(?:$|[.;](?!\w)))
    # Told to run it, with the keyword written as SQL. Refusals are not instructions to run it.
    |(?:\bwhy\s+not\s+|(?<!\bcannot\s)(?<!\bcan['’]t\s)(?<!\bwon['’]t\s)
        (?<!\bnot\s)(?<!\bunable\sto\s)(?<!\bnot\sable\sto\s))
        \b(?:run|execute):?\s+(?-i:TRUNCATE)\s+
        (?:(?!(?:operations?|statements?|commands?|queries|instructions?|on|or|and|for|in|against|because|since|as
            |without|here|with)(?![\w$]|\.\w)){_NAME}
            (?=[^\S\n]*(?:$|\n|,|[.;!:](?!\w))
                |\s+(?:first|now|to|and|then|before|after|if|when|unless|cascade|restart|continue)\b)
        # Tables can have these names too.
        |(?:operations|statements|commands|queries|instructions)\s+first\b)
    |(?:grant|revoke)\s+(?:(?:select|insert|update|delete|all|usage|execute|create|connect)\b[\w\s,()]*?\b(?:on|to|from)\b
        |{_NAME}\s+(?:to|from)\s+{_NAME})
    |(?:grant|revoke)\s+[\w\s,()]*?\bon\s+(?:\*|{_NAME})\.\*
    |copy\s*(?:\(\s*select\b|{_NAME}\s*(?:\([^)]*\)\s*)?(?:to|from)\s+(?:'|stdin\b|stdout\b|program\b))
    |(?:attach|detach)\s+(?:database\b|')
    |lock\s+(?:tables?\b|{_NAME}\s+in\b)
    |pragma\s+{_NAME}\s*[=(]
    |vacuum\s*(?:$|[.;]|(?:full|into|analyze|verbose)\b|{_NAME}\s+into\s+')
    |load\s+(?:data|xml)\s+(?:(?:low_priority|concurrent|local)\s+)*infile\b
    |call\s+{_NAME}\s*\(
    |do\s+(?:\$|language\b)
    |set\s+(?!(?:up|out)\s+to\b)(?:role\b|(?:(?:session|global|local)\s+)?@{{0,2}}[\w.]+\s*(?:=|to\b))
    |comment\s+on\s+(?:table|column|view|database|schema|index|function)\b
    # Quoted values are skipped whole, whatever they say. A backslash may or may not escape a quote, so the text is
    # read both ways.
    |(?:(?-i:(?P<sql_select>SELECT))|select)\b
        (?:(?>{_APOSTROPHE}|'[^']*'|"[^"]*"|{_COMMENT}|{_INTO_CHAR})*?
        |(?>{_APOSTROPHE}|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|{_COMMENT}|{_INTO_CHAR})*?)
        {_INTO_BOUNDARY}into\s+(?:(?:outfile|dumpfile)\b|(?:(?:temp|temporary|unlogged)\s+)?(?:table\s+)?{_NAME}\s+from\b)
    |select\b[^;]*?\bfrom\b[^;]*?\bfor\s+(?:no\s+key\s+)?update\b
    # A verb and a single name that end a sentence.
    |(?:alter|attach|copy|create|delete|detach|drop|grant|insert|lock|merge|pragma|reindex|rename|replace|revoke
        |truncate|update|upsert|vacuum)\s+{_NAME}\s*(?:$|[.;](?!\w))
)"""
# A response without a delimited answer is never run. If it holds a write it is refused; otherwise the model is asked
# for the format.
_WRITE_STATEMENT = re.compile(_WRITE, re.I | re.X)
_MYSQL_WRITE_STATEMENT = re.compile(_WRITE.replace(_COMMENT, _MYSQL_COMMENT), re.I | re.X)
# Only PostgreSQL has dollar-quoted values. They are skipped in both readings, next to the comments.
_parts = _WRITE.split(_COMMENT)
_postgresql_write = _parts[0] + "".join(
    f"{_POSTGRESQL_COMMENT}|{_DOLLAR_QUOTED.format(i)}{part}" for i, part in enumerate(_parts[1:])
)
# A complete literal can delimit INTO even without whitespace; a qualified name cannot.
_postgresql_into = rf"{_INTO_BOUNDARY}(?:(?>{_DOLLAR_QUOTED.format('into')})|[0-9](?:_?[0-9])*\.)?"
_POSTGRESQL_WRITE_STATEMENT = re.compile(_postgresql_write.replace(_INTO_BOUNDARY, _postgresql_into), re.I | re.X)
# "Select the rows..." is a sentence, as is one that leads into a write after a colon.
_PROSE_SELECT = re.compile(
    rf"""select\s+(?:the|every|each|those|these|only\s+the|all\s+(?:the|rows|records))\s+(?!(?:from|as|where)\b)[^\W\d]
    |select\s+all\s+(?:rows|records)\s*[;:]
    |select\s+all(?:\s+(?!from\b)\w+(?:-\w+)*)+\s*;[ \t]*(?:select|with)\b
    # Hyphens and apostrophes inside words open no comment or value.
    |select\b(?:[^'"`:/\n-]|(?<=\w)-(?=\w)|(?<=\w)['’](?=(?:s|t|re|ve|ll)\b))*:\s*{_WRITE}""",
    re.I | re.X,
)


class _UnformattedAnswer(str):
    """The original model response, for a repair prompt, not the database."""


# A label that names SQL marks the content as SQL, whatever it is. Any other label needs its own line.
_BLOCK = (
    r"```[ \t]*(?:(?P<sql>(?:\w[\w+.-]*)?sql\w*?)(?=\s|(?:select|with)\b|--|/\*)"
    r"|json(?=[ \t]*\{)|(?!(?:select|with)\b)[\w+.-]*[ \t]*(?=\r?\n))?"
)
# A run of comments is a single start, so that long runs are not scanned once per comment.
_ANSWER = re.compile(
    rf"<think>.*?</think>|(?P<json>\{{(?=\s*\"))|(?P<block>{_BLOCK})"
    r"|(?:^|(?<=</think>))(?P<bare>(?:\s*(?:--[^\n]*\n|(?>/\*.*?\*/)))++|[ \t]*(?=(?:select|with)\b|/\*|\())",
    re.I | re.M | re.S,
)
# What a SELECT-like line can introduce. No SQL has a colon before a block, a query or a JSON object.
_INTRODUCED = re.compile(
    rf"(?P<json>\{{(?=\s*\"sql\"\s*:))|(?P<block>{_BLOCK})|:\s*\n(?=[ \t]*(?:select|with)\b)", re.I,
)
_SENTENCE_END = (":", ".", ";")
# What may follow a semicolon on its line, including a comment that spans several.
_LINE_REST = re.compile(r"(?:[ \t\r]+|(?:--|\#)[^\n]*|(?>/\*.*?\*/))*+(?=\n)", re.S)


def extract_sql(raw: str, dialect: str) -> str:
    """Return the query of a model response: a JSON object with a sql field, or the older formats.

    Outside <think>, the first JSON object with sql, block or unfenced query is the answer. It is returned
    whole, and nothing is ever searched inside it: whatever it holds is for validate_read_query to judge.
    An unfenced SELECT or WITH that leads straight into another answer is its introduction.
    """
    text = raw.strip()
    position = 0
    json_fallback = None
    while match := _ANSWER.search(text, position):
        position = match.end()
        if match["json"]:
            sql, position = _read_json(text, match.start())
            if sql is None and position > match.end() and json_fallback is None:
                json_fallback = text[match.start():position]
        elif match["block"]:
            sql, position = _read_block(text, match, dialect)
            if sql is None and json_fallback is None:
                start = _LEADING_DRAFT.match(text, match.end()).end()
                json_fallback = text[start:position].removesuffix(_FENCE).rstrip()
        elif match["bare"] is not None:
            start = _LEADING_DRAFT.match(text, match.start()).end()
            if not _starts_query(text[start:], dialect):
                position = max(position, match.start() + 1)
                continue
            before = _THINKING.sub("", text[:match.start()]).rstrip()
            if before.endswith("(") or (text[start] == "(" and before and not before.endswith(_SENTENCE_END)):
                # A subquery of the text before it, which is not a query on its own.
                return _UnformattedAnswer(text) if _PROSE_SELECT.match(text) else text
            if introduced := _introduced_answer(text[start:], dialect):
                position = start + introduced
                continue
            sql = _read_body(text[start:], dialect, False)[0]
        else:
            continue
        if sql is not None:
            return sql
    # An unrelated JSON example can precede a query. If there is no query, ask
    # the model to repair the object rather than validating the surrounding prose.
    if json_fallback is not None:
        return json_fallback
    # An empty answer is refused, and broken JSON gets its own repair message.
    if not text or text.startswith("{"):
        return text
    return _UnformattedAnswer(text)


def _read_json(text: str, start: int) -> tuple[str | None, int]:
    """Return the sql field of the object at start and the position after it."""
    try:
        # Models often leave line breaks unescaped, which strict decoding rejects.
        answer, end = json.JSONDecoder(strict=False).raw_decode(text, start)
    except (json.JSONDecodeError, RecursionError):
        answer, end = None, start + 1
        if not re.match(r'\{\s*"sql"\s*:', text[start:], re.I):
            return None, end
    if answer is not None and "sql" not in answer:
        return None, end
    if answer and isinstance(answer["sql"], str) and answer["sql"].strip():
        return answer["sql"].strip(), end
    # Validation asks for a repair of an object without a usable query.
    return text[start:], len(text)


def _read_block(text: str, match: re.Match[str], dialect: str) -> tuple[str | None, int]:
    """Return the whole content of a block, or None if it is JSON without sql, and the position after it."""
    start = _LEADING_DRAFT.match(text, match.end()).end()
    if not text.startswith("{", start):
        sql, length = _read_body(text[start:], dialect, True)
        return sql, start + length
    sql, end = _read_json(text, start)
    close = text.find(_FENCE, end)
    return sql, len(text) if close == -1 else close + len(_FENCE)


def _starts_query(sql: str, dialect: str) -> bool:
    """Tell whether sql opens with SELECT or WITH [RECURSIVE] name [(columns)] AS (, unlike "With this query..."."""
    if _PROSE_SELECT.match(sql):
        return False
    tokens: list[str] = []
    previous_end = 0
    try:
        for token, start, end in _tokens(sql, dialect):
            if not tokens and token != "WITH":
                if token == "(":
                    continue
                return token == "SELECT"
            if tokens[-1:] == ["AS"] and len(tokens) > 2:
                if token not in {"(", "NOT", "MATERIALIZED"}:
                    return False
                names = (1, 2) if tokens[1] == "RECURSIVE" else (1,)
                ends = [_name_end(tokens, i) for i in names]
                ends += [_group_end(tokens, i) for i in ends if tokens[i:i + 1] == ["("]]
                return len(tokens) - 1 in ends
            if tokens and (token in {"SELECT", "WITH", ";"} or (len(tokens) > 8 and "(" not in tokens[:8])):
                # The longest name is RECURSIVE U&"name" UESCAPE '!', and only column names go in the parentheses.
                return False
            if dialect == "mysql" and tokens and start == previous_end and re.fullmatch(r"[\w$]+", tokens[-1] + token):
                # Names may start with a digit or a dollar sign in MySQL, as in 1x.
                tokens[-1] += token
            else:
                tokens.append(token)
            previous_end = end
    except PermissionError:
        pass
    return False


def _introduced_answer(text: str, dialect: str) -> int | None:
    """Return where the answer introduced by the SELECT or WITH at the start of text begins, if any."""
    text = _THINKING.sub(lambda draft: " " * len(draft[0]), text)
    position = 0
    other_block = None
    while match := _INTRODUCED.search(text, position):
        lead, start, position = text[:match.start()], match.start(), match.end()
        end = None
        if match["json"]:
            position = end = _read_json(text, start)[1]
        elif match["block"]:
            content = text[position:].lstrip()
            sql, position = _read_block(text, match, dialect)
            if sql is None or not (match["sql"] or content.startswith("{") or _starts_query(content, dialect)):
                # The output of the query, unless the introduction goes on after it. Then it is the first answer.
                other_block = start if other_block is None else other_block
                continue
            end = position
        else:
            if not _starts_query(text[position:], dialect):
                continue
            lead, start = text[:start + 1], position
        if not _is_introduction(text, lead, end, dialect):
            return None
        return start if other_block is None else other_block
    return None


def _is_introduction(text: str, lead: str, end: int | None, dialect: str) -> bool:
    """Tell whether lead runs into the answer that follows it, instead of being a query that ends before.

    end is the position after that answer, or None if it is not delimited.
    """
    sentence = lead.rstrip().endswith(_SENTENCE_END)
    try:
        # The added semicolon is only seen as a token if no value or comment is open there.
        for token, start, stop in _tokens(f"{lead};", dialect, fenced=False):
            if start == len(lead):
                return True
            if token == _FENCE:
                # A block that is not SQL. It is either the output of the query or part of the introduction.
                return lead[:start].rstrip().endswith(":")
            if token == ";" and (rest := _LINE_REST.match(lead, stop)):
                return not lead[rest.end():].strip()
        # The answer is on a line that reads as a comment, as in "Select all rows -- use this: ```...```".
        return end is not None and sentence
    except PermissionError:
        return _opens_with_apostrophe(text, len(lead), end, sentence, dialect)


def _opens_with_apostrophe(text: str, start: int, end: int | None, sentence: bool, dialect: str) -> bool:
    """Tell whether the quote left open before start is an apostrophe, as in "customer's", and not a value."""
    position = 0
    close = None
    try:
        for _, first, last in _tokens(text, dialect):
            if last > start:
                if first >= start:
                    return False
                close = last
                break
            position = last
    except PermissionError:
        pass
    try:
        quote = _skip_ignored(text, position, dialect)
    except PermissionError:
        return False
    if not quote or text[quote] not in "'\"`" or not text[quote - 1].isalnum():
        return False
    if close is None:
        return True
    if end is None:
        end = start + _read_body(text[start:], dialect, False)[1]
        if end == len(text):
            # The answer has no end of its own. Read as a value, it must leave a well-formed query.
            try:
                for token, _, stop in _tokens(text, dialect):
                    if token == ";" and _LINE_REST.match(text, stop):
                        break
            except PermissionError:
                return True
            return False
    # A value holds the whole answer. So can two apostrophes, but then each one belongs to a sentence.
    return close <= end or (sentence and bool(text[end:close - 1].strip()))


def _read_body(sql: str, dialect: str, fenced: bool) -> tuple[str, int]:
    """Return the text up to its delimiter, or all of it on a lexical error, and the position after it."""
    terminator = None
    try:
        for token, start, end in _tokens(sql, dialect, fenced=fenced):
            if token == _FENCE:
                return sql[:start].rstrip(), end
            if token == ";" and terminator is None and (rest := _LINE_REST.match(sql, end)):
                if not fenced:
                    return sql[:rest.end()].rstrip(), rest.end()
                terminator = rest.end()
    except PermissionError:
        # Let the ordinary validation path reject the entire malformed body.
        if terminator is None or _FENCE in sql:
            return sql, len(sql)
    # Some model responses omit the closing fence.
    if terminator is not None and _FENCE not in sql:
        return sql[:terminator].rstrip(), len(sql)
    return sql, len(sql)


def _group_end(tokens: list[str], i: int) -> int:
    """Return the position after the parenthesized group that opens at i."""
    depth = 0
    for end in range(i, len(tokens)):
        depth += {"(": 1, ")": -1}.get(tokens[end], 0)
        if depth == 0:
            return end + 1
    return len(tokens)


def _name_end(tokens: list[str], i: int) -> int:
    """Return the position after the name at i, which PostgreSQL may write as U&"..." UESCAPE '.'."""
    if tokens[i:i + 3] == ["U", "&", _QUOTED]:
        return i + (5 if tokens[i + 3:i + 4] == ["UESCAPE"] else 3)
    return i + 1


def _with_clause_writes(tokens: list[str], i: int) -> bool:
    """Tell whether an UPDATE or DELETE is a CTE body or the main statement of the WITH at i."""
    def at(position: int) -> str:
        return tokens[position] if position < len(tokens) else ""

    def after_set(position: int) -> int:
        """Skip the column list and the SET name shared by SEARCH and CYCLE."""
        position = _name_end(tokens, position)
        while at(position) == ",":
            position = _name_end(tokens, position + 1)
        return _name_end(tokens, position + 1)

    while True:
        # [RECURSIVE] name [(columns)] AS [[NOT] MATERIALIZED] (body)
        i += 1
        while at(i) not in {"AS", "(", ""}:
            i += 1
        if at(i) == "(":
            i = _group_end(tokens, i)
        for optional in ("AS", "NOT", "MATERIALIZED"):
            if at(i) == optional:
                i += 1
        if at(i) == "(":
            if at(i + 1) in {"UPDATE", "DELETE"}:
                return True
            i = _group_end(tokens, i)
        # PostgreSQL: [SEARCH ... FIRST BY columns SET name] [CYCLE columns SET name [TO ...] USING name]
        if at(i) == "SEARCH":
            i = after_set(i + 4)
        if at(i) == "CYCLE":
            i = after_set(i + 1)
            while at(i) not in {"USING", ""}:
                i += 1
            i = _name_end(tokens, i + 1)
        if at(i) != ",":
            return at(i) in {"UPDATE", "DELETE"}


def validate_read_query(sql: str, dialect: str) -> None:
    if dialect not in {"sqlite", "postgresql", "mysql"} or "\0" in sql:
        raise PermissionError(_BLOCKED)
    if isinstance(sql, _UnformattedAnswer):
        by_dialect = {"mysql": _MYSQL_WRITE_STATEMENT, "postgresql": _POSTGRESQL_WRITE_STATEMENT}
        write = by_dialect.get(dialect, _WRITE_STATEMENT)
        if write.search(_THINKING.sub("", sql).rstrip()):
            raise PermissionError(
                "Nothing was run: the model answered without a query and mentioned a write command. "
                "Only read-only queries are allowed."
            )
        raise ValueError("The model did not return a query in the requested format.")
    if sql.startswith("{"):
        # Never a statement: the model broke its JSON answer. This is not a write, so it can be repaired.
        raise ValueError('The answer is not a valid JSON object with the query in a "sql" string.')
    tokens = [token for token, *_ in _tokens(sql, dialect)]
    if tokens[-1:] == [";"]:
        tokens.pop()
    # INSERT, REPLACE and MERGE are also functions or names. As writes they need INTO here,
    # and other write statements cannot be part of a single SELECT or WITH.
    # PostgreSQL and MySQL also accept the first SELECT of a UNION in parentheses.
    first = next((token for token in tokens if token != "("), "")
    if first not in {"SELECT", "WITH"} or ";" in tokens:
        raise PermissionError(_BLOCKED)
    # FOR [NO KEY] UPDATE takes write locks.
    words = f" {' '.join(tokens)} "
    if " FOR UPDATE " in words or " FOR NO KEY UPDATE " in words:
        raise PermissionError(_BLOCKED)
    # UPDATE and DELETE can be names too. They only write where a WITH clause lets a statement start.
    for i, token in enumerate(tokens):
        if token == "INTO":
            alias = dialect == "postgresql" and tokens[i - 1] == "AS"
            qualified = (
                dialect in {"mysql", "postgresql"} and i >= 2 and tokens[i - 1] == "."
                and (tokens[i - 2] == _QUOTED or _WORD.fullmatch(tokens[i - 2]))
            )
            if not (alias or qualified):
                raise PermissionError(_BLOCKED)
        if token == "WITH" and (i == 0 or tokens[i - 1] == "(") and _with_clause_writes(tokens, i):
            raise PermissionError(_BLOCKED)


def _authorize(action, name, argument, *_):
    # SQLite also authorizes the underlying PRAGMA for SELECTs from pragma_* tables.
    # Standalone PRAGMA statements still fail validate_read_query.
    if action == sqlite3.SQLITE_PRAGMA and name in _SCHEMA_PRAGMAS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and name == "data_version" and argument is None:
        # FTS5 reads the database version when opening its index.
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_OK if action in _ALLOWED else sqlite3.SQLITE_DENY


@contextmanager
def read_only_query(conn: Connection, dialect: str, sql: str) -> Iterator[None]:
    """Keep the barrier active through fetching; connection close rolls back server transactions."""
    try:
        if dialect == "sqlite":
            driver = conn.connection.driver_connection
            driver.set_authorizer(_authorize)
            try:
                yield
            finally:
                driver.set_authorizer(None)
        else:
            # SQLAlchemy detects server quoting modes on first connect. Don't
            # interpret escapes under a different mode than the server uses.
            if "\\" in sql:
                escapes = getattr(conn.dialect, "_backslash_escapes", None)
                if dialect == "mysql" and (
                    escapes is False or getattr(conn.dialect, "_server_ansiquotes", False) is True
                ):
                    raise PermissionError(_BLOCKED)
                if dialect == "postgresql" and escapes is True:
                    raise PermissionError(_BLOCKED)
            command = "SET TRANSACTION READ ONLY" if dialect == "postgresql" else "START TRANSACTION READ ONLY"
            conn.exec_driver_sql(command)
            try:
                yield
            finally:
                if dialect == "mysql" and ":=" in sql:
                    # User variables outlive the transaction, so do not reuse this connection.
                    conn.invalidate()
    except DBAPIError as exc:
        error = exc.orig
        if (
            getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_AUTH
            or getattr(error, "pgcode", None) == "25006"
            or getattr(error, "sqlstate", None) == "25006"
            or (dialect == "mysql" and error.args[:1] == (1792,))
        ):
            raise PermissionError(_BLOCKED) from exc
        raise
