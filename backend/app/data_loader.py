"""Data loader: handles CSV, Excel and SQLite file uploads, validation, analysis, and correction."""
from __future__ import annotations

import csv
import io
import os
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from string import ascii_lowercase, ascii_uppercase
from tempfile import gettempdir
from typing import Any, Literal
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

_SQLITE_CASE_MAP = str.maketrans(ascii_uppercase, ascii_lowercase)


def _column_key(name: str) -> str:
    return name.translate(_SQLITE_CASE_MAP)


def _normalize_column_names(df: pd.DataFrame) -> None:
    names = [str(column) for column in df.columns]
    # Reserve all names first so a generated suffix cannot take a later column's name.
    reserved = {_column_key(name) for name in names}
    seen = set()
    for index, name in enumerate(names):
        key = _column_key(name)
        if key in seen:
            suffix = 1
            while f"{key}.{suffix}" in reserved:
                suffix += 1
            names[index] = f"{name}.{suffix}"
            reserved.add(f"{key}.{suffix}")
        seen.add(key)
    df.columns = names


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

CsvSeparator = Literal["comma", "semicolon", "tab"]
_CSV_SEPARATORS = {"comma": ",", "semicolon": ";", "tab": "\t"}
_CSV_SAMPLE_ROWS = 32
_CSV_SAMPLE_RECORD_CHARS = 256 * 1024
# '7', '7,5', '1.234,56' or '1,25E+08'; '1.5' is not one of them.
_EUROPEAN_NUMBER = r"[+-]?(?:(?:[1-9]\d{0,2}(?:\.\d{3})+|\d+)(?:,\d+)?|\d+,\d+[eE][+-]?\d+)"
# Any digits with dots or commas, whichever of the two marks the decimals.
_ANY_NUMBER = r"[+-]?\d[\d.,]*(?:[eE][+-]?\d+)?"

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


def _line_start(text: str, offset: int) -> int:
    return max(text.rfind("\r", 0, offset), text.rfind("\n", 0, offset)) + 1


class _SampleLimit(Exception):
    pass


def _sample_records(stream: io.StringIO, separator: str, start: int, *, header: bool = False) -> Iterator[tuple[int, list[str]]]:
    """Bound what a speculative reader can consume before it returns a record."""
    stream.seek(start)
    remaining: int | None = None
    reached_eof = False

    def read_line() -> str:
        nonlocal remaining, reached_eof
        if remaining is None:
            # A single physical line can be a valid large record.
            line = stream.readline()
            remaining = max(0, _CSV_SAMPLE_RECORD_CHARS - len(line))
        else:
            continuation = stream.tell()
            line = stream.readline(remaining + 1)
            remaining -= len(line)
            if remaining < 0:
                raise _SampleLimit(continuation)
        reached_eof = not line
        return line

    rows = csv.reader(iter(read_line, ""), delimiter=separator)
    for _ in range(_CSV_SAMPLE_ROWS):
        try:
            while True:
                offset = stream.tell()
                remaining = None
                row = next(rows, None)
                if row is None or reached_eof:
                    return
                # A header written as "" is a column, not a blank line.
                if row and (len(row) > 1 or row[0].strip() or (header and row == [""])):
                    break
        except _SampleLimit:
            if header:
                raise
            return
        yield offset, row


def _detect_separator(text: str, stream: io.StringIO, start: int) -> tuple[str, bool]:
    """Compare widths on data records and use header quotes to resolve ties."""
    headers: dict[str, tuple[int, int, set[str]]] = {}
    spaced: dict[str, set[str]] = {}
    for separator in _CSV_SEPARATORS.values():
        try:
            _, header = next(_sample_records(stream, separator, start, header=True), (start, []))
        except _SampleLimit as exc:
            # A dialect that cannot close its quote is not a candidate. If it might
            # close beyond the sample, require an explicit separator instead of guessing.
            if text.find('"', exc.args[0]) != -1:
                raise ValidationError(
                    "Ambiguous CSV separator: a multiline header exceeds the sampling limit. "
                    "Retry with separator=comma, separator=semicolon, or separator=tab."
                ) from None
            continue
        if len(header) < 2:
            continue
        end = stream.tell()
        raw = text[start:end]
        sep = re.escape(separator)
        unquoted = re.sub(rf'(?:^|(?<={sep})) *"(?:[^"]|"")*+"', "", raw)
        hidden = {other for other in _CSV_SEPARATORS.values() if other in raw and other not in unquoted}
        headers[separator] = (len(header), end, hidden)
        # A comma or semicolon always followed by a space reads as part of a column name.
        spaced[separator] = {
            other for other in ",;" if other in unquoted and not re.search(f"{other}(?! )", unquoted)
        }

    if not headers:
        return ",", False

    exact: dict[str, set[int]] = {}
    partial: dict[str, set[int]] = {}
    excess: dict[str, dict[int, set[str]]] = {}
    decimal_comma: set[int] = set()
    numeric_comma: set[int] = set()
    numbered_comma: set[int] = set()
    for separator, (width, end, _) in headers.items():
        exact[separator], partial[separator], excess[separator] = set(), set(), {}
        for offset, row in _sample_records(stream, separator, end):
            surplus = row[width:]
            if any(surplus):
                excess[separator][offset] = {
                    other for other in headers if any(other in field for field in surplus)
                }
            elif len(row) >= width:
                exact[separator].add(offset)
                if separator == "," and re.fullmatch(_EUROPEAN_NUMBER, row[-1].strip()):
                    numeric_comma.add(offset)
                if separator == "," and row[0].strip().isdecimal():
                    numbered_comma.add(offset)
            elif len(row) > 1:
                partial[separator].add(offset)
            if separator == ";" and any(
                "," in cell and re.fullmatch(_EUROPEAN_NUMBER, cell.strip()) for cell in row[:width]
            ):
                decimal_comma.add(offset)

    backed = {sep for sep in headers if exact[sep] or partial[sep] or excess[sep]}
    candidates = backed or set(headers)
    losers = set()
    for separator in candidates:
        for other in candidates - {separator}:
            if other in headers[separator][2]:
                # A quote only explains rival records inside the header when the
                # quoted interpretation also has evidence in its own data.
                end = headers[separator][1]
                rival = {offset for offset in exact[other] if offset >= end or separator not in backed}
                # A full comma row with its own numeric value is evidence
                # independent of the decimal commas shared by both candidates.
                if separator == ";" and other == "," and not (rival - exact[separator]) & numeric_comma:
                    rival -= decimal_comma
                independent_excess = any(other not in delimiters for delimiters in excess[separator].values())
                if (independent_excess and rival <= exact[separator] | excess[separator].keys()) or (
                    len(rival) <= len(exact[separator])
                    and (not excess[other] or excess[other].keys() <= exact[separator])
                ):
                    losers.add(other)
                elif not independent_excess and exact[separator] | partial[separator] | excess[separator].keys() <= rival:
                    losers.add(separator)
            elif not excess[separator] and exact[separator] > exact[other]:
                if separator == "\t" and (
                    not excess[other] or (
                        other == ";" and not exact[other]
                        and all("\t" in delimiters for delimiters in excess[other].values())
                    )
                ) and exact[other] | partial[other] | excess[other].keys() <= exact[separator]:
                    losers.add(other)
                elif separator == ";" and other == "," and (
                    exact[other] <= decimal_comma and not partial[other] and not excess[other]
                ):
                    losers.add(other)
                elif other in spaced[separator] and separator not in spaced[other] and (
                    # Short rows fill a narrower header by chance: it cannot beat a wider one. Only a semicolon
                    # can, if that one has no full row and does not even split some of the semicolon's rows.
                    (headers[separator][0] >= headers[other][0] or (
                        separator == ";" and not exact[other]
                        and exact[separator] - partial[other] - excess[other].keys()
                    ))
                    and partial[other] | excess[other].keys() <= exact[separator]
                    # A comma is common inside a value: it cannot discard a semicolon that has both full and
                    # partial rows, and needs two rows of advantage unless its rows start with a row number.
                    and (separator == ";" or (
                        not (exact[other] and partial[other])
                        and (len(exact[separator] - exact[other]) > 1 or (
                            separator == "," and exact[separator] <= numbered_comma and not decimal_comma
                        ))
                    ))
                ):
                    losers.add(other)

    winners = candidates - losers
    if len(winners) != 1:
        raise ValidationError("Ambiguous CSV separator. Retry with separator=comma, separator=semicolon, or separator=tab.")
    winner = winners.pop()
    return winner, winner in backed


def _csv_format(text: str, stream: io.StringIO, separator: CsvSeparator | None, skip_blank_header: bool) -> tuple[str, int]:
    first_value = re.search(r"[^ \t\r\n]", text)
    start = _line_start(text, first_value.start()) if first_value else len(text)
    tab = text.rfind("\t", 0, start)
    blank_header = _line_start(text, tab) if tab != -1 else start
    if tab != -1:
        # A blank tab line too narrow for the first row is a data row below the header.
        widest = max((len(row) for _, row in _sample_records(stream, "\t", start)), default=0)
        needed = widest - 1
        for line in re.compile(r"[^\r\n]+").finditer(text, 0, start):
            if line[0].count("\t") >= max(needed, 1):
                blank_header = line.start()

    if separator is not None:
        delimiter = _CSV_SEPARATORS[separator]
        return delimiter, blank_header if delimiter == "\t" and not skip_blank_header else start

    if tab != -1 and start == len(text):
        return "\t", blank_header

    delimiter, supported = _detect_separator(text, stream, start)
    if tab == -1 or (delimiter != "\t" and supported):
        return delimiter, start

    if delimiter == "\t":
        rows = _sample_records(stream, delimiter, start)
        _, first = next(rows)
        _, second = next(rows, (start, []))
        # Numbers may be data below an unnamed header or the column names: only the user can tell.
        first_has_numbers = any(
            re.fullmatch(_ANY_NUMBER, cell.strip()) for cell in first
        )
        if not first_has_numbers and second and len(second) < len(first) and any(
            len(row) == len(first)
            and any(re.fullmatch(_ANY_NUMBER, cell.strip()) for cell in row)
            for _, row in rows
        ):
            return delimiter, start

    raise ValidationError(
        "Ambiguous CSV header: a leading blank line contains tabs. Retry with separator=tab to keep it, "
        "separator=tab&skip_blank_header=true to skip it in TSV, or separator=comma or separator=semicolon for CSV."
    )


def _reject_extra_fields(stream: io.StringIO, separator: str, expected: int, skipped: int) -> None:
    """Reject rows with more values than the header: pandas would drop them or use them as index."""
    rows = csv.reader(stream, delimiter=separator)
    next(rows, None)  # header
    number = skipped + rows.line_num + 1
    for row in rows:
        if any(row[expected:]):
            raise ValidationError(
                f"CSV row {number} has {len(row)} fields but the header has {expected}; "
                "check the separator and the quotes."
            )
        number = skipped + rows.line_num + 1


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


def load_csv(
    content: bytes, filename: str, *, separator: CsvSeparator | None = None, skip_blank_header: bool = False
) -> dict:
    """Load, validate, and analyze a CSV file. Returns session data."""
    size_mb = len(content) / (1024 * 1024)
    logger.info("CSV upload | filename=%s | size=%.2fMB", filename, size_mb)
    if size_mb > MAX_FILE_SIZE_MB:
        logger.warning("CSV rejected: size %.2fMB exceeds limit %dMB", size_mb, MAX_FILE_SIZE_MB)
        raise ValidationError(f"File exceeds maximum size of {MAX_FILE_SIZE_MB}MB (got {size_mb:.1f}MB).")
    if separator is not None and separator not in _CSV_SEPARATORS:
        raise ValidationError("Choose separator=comma, separator=semicolon, or separator=tab.")
    if skip_blank_header and separator != "tab":
        raise ValidationError("skip_blank_header requires separator=tab.")

    try:
        text = _decode_csv(content)
        with io.StringIO(text, newline="") as stream:
            delimiter, start = _csv_format(text, stream, separator, skip_blank_header)
            skipped = text.count("\n", 0, start) + text.count("\r", 0, start) - text.count("\r\n", 0, start)
            # index_col=False: no column of the file ever becomes the index, which is not persisted.
            options: dict[str, Any] = {"sep": delimiter, "index_col": False}
            stream.seek(start)
            header = pd.read_csv(stream, nrows=0, **options)  # the header as pandas reads it
            stream.seek(start)
            _reject_extra_fields(stream, delimiter, len(header.columns), skipped)
            stream.seek(start)
            df = pd.read_csv(stream, **options)
            if delimiter == ";":
                stream.seek(start)
                _apply_decimal_comma(df, pd.read_csv(stream, dtype=str, **options))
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

    _normalize_column_names(df)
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

    _normalize_column_names(df)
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

def _rename_dataframe_column(df: pd.DataFrame, old_name: str, new_name: str) -> pd.DataFrame:
    if not isinstance(new_name, str) or not new_name or "\0" in new_name:
        raise ValidationError("Choose a non-empty column name without null characters.")
    key = _column_key(new_name)
    if any(_column_key(column) == key for column in df.columns if column != old_name):
        raise ValidationError(f"A column named '{new_name}' already exists. Choose a different name.")
    return df.rename(columns={old_name: new_name})


def _drop_dataframe_column(df: pd.DataFrame, column_name: str) -> pd.DataFrame:
    if len(df.columns) == 1:
        raise ValidationError("Cannot drop the last column. The source must have at least one column.")
    return df.drop(columns=[column_name])


def _update_session_dataframe(session: dict, df: pd.DataFrame) -> None:
    columns_info = _analyze_dataframe(df)
    preview_rows = df.head(10).fillna("").to_dict(orient="records")
    session.update(df=df, columns_info=columns_info, preview_rows=preview_rows)


def apply_correction(session_id: str, prompt: str) -> dict:
    """Apply a natural-language correction to a CSV dataframe using the LLM."""
    logger.info("Applying correction | session=%s | prompt=%s", session_id, prompt[:120])
    session = get_session(session_id)
    if session is None:
        logger.warning("Correction failed: session not found | session=%s", session_id)
        raise ValidationError(f"Session '{session_id}' not found.")
    if session["source_type"] not in ("csv", "xlsx"):
        raise ValidationError("Corrections are only supported for CSV and Excel sources.")

    df: pd.DataFrame = session["df"].copy()
    columns = list(df.columns)

    from app.agent import _extract_json_object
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

    action = _extract_json_object(llm.invoke(llm_prompt))
    if action is None:
        raise ValidationError("Could not interpret the instruction. Please rephrase and try again.")

    action_type = action.get("action")
    if action_type == "unsupported":
        raise ValidationError(action.get("reason", "Unsupported operation."))

    requested_name = action.get("old_name" if action_type == "rename" else "column")
    if isinstance(requested_name, (int, float)) and not isinstance(requested_name, bool):
        requested_name = str(requested_name)
    column = None
    if isinstance(requested_name, str):
        if requested_name in df.columns:
            column = requested_name
        else:
            name_lower = requested_name.lower()
            column = next((c for c in columns if c.lower() == name_lower), None)
    if column is not None:
        if action_type == "rename":
            new_name = action.get("new_name", "")
            if isinstance(new_name, (int, float)) and not isinstance(new_name, bool):
                new_name = str(new_name)
            df = _rename_dataframe_column(df, column, new_name)
        elif action_type == "drop":
            df = _drop_dataframe_column(df, column)
        elif action_type == "convert_date":
            try:
                df[column] = pd.to_datetime(df[column], errors="coerce")
            except Exception:
                pass
        elif action_type == "fillna":
            try:
                df[column] = df[column].fillna(action.get("value", ""))
            except Exception:
                pass

    _update_session_dataframe(session, df)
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
    if old_name not in df.columns:
        raise ValidationError(f"Column '{old_name}' not found.")
    _update_session_dataframe(session, _rename_dataframe_column(df, old_name, new_name))
    logger.info("Column renamed | session=%s | %s -> %s", session_id, old_name, new_name)
    return _build_response(session)


def drop_column(session_id: str, column_name: str) -> dict:
    session = get_session(session_id)
    if session is None:
        raise ValidationError(f"Session '{session_id}' not found.")
    if session["source_type"] not in ("csv", "xlsx"):
        raise ValidationError("Column drop is only supported for CSV and Excel sources.")

    df: pd.DataFrame = session["df"]
    if column_name not in df.columns:
        raise ValidationError(f"Column '{column_name}' not found.")
    _update_session_dataframe(session, _drop_dataframe_column(df, column_name))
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
