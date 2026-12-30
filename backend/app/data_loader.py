"""Data loader: handles CSV, Excel and SQLite file uploads, validation, analysis, and correction."""
from __future__ import annotations

import csv
import io
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from string import ascii_lowercase, ascii_uppercase
from tempfile import gettempdir
from typing import Any, Literal
from unicodedata import decimal

import pandas as pd
from dateutil import parser as date_parser
from pandas.tseries.api import guess_datetime_format
from sqlalchemy import create_engine
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import SQLAlchemyError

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
    plain_first: set[str] = set()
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
        # Its first name holds no comma or semicolon of the other kind.
        if ("," if separator == ";" else ";") not in header[0]:
            plain_first.add(separator)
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
    incomplete: set[str] = set()  # separators with some row narrower than the header
    for separator, (width, end, _) in headers.items():
        exact[separator], partial[separator], excess[separator] = set(), set(), {}
        for offset, row in _sample_records(stream, separator, end):
            if len(row) < width:
                incomplete.add(separator)
            surplus = row[width:]
            if any(surplus):
                excess[separator][offset] = {
                    other for other in headers if any(other in field for field in surplus)
                }
            elif len(row) >= width:
                exact[separator].add(offset)
                if separator == "," and re.fullmatch(_EUROPEAN_NUMBER, row[-1].strip()):
                    numeric_comma.add(offset)
                # Rows counted 1, 2, 3 and followed by text: "1,5 kg" would be a decimal number.
                if separator == "," and row[0].strip() == str(len(exact[separator])) and not re.match(r"\s*\d", row[1]):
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
                    # Short rows fill a narrower header by chance: it cannot beat a wider one, with two exceptions.
                    # A comma or semicolon that comes before the other in the header and completes every row can
                    # (the comma only if the semicolon splits no row in part). So can a semicolon if the comma has
                    # no full row and does not even split some of the semicolon's rows.
                    (headers[separator][0] >= headers[other][0]
                    or (separator in plain_first and separator not in incomplete and (
                        separator == ";" or (separator == "," and not partial[other])
                    ))
                    or (separator == ";" and not exact[other] and exact[separator] - partial[other] - excess[other].keys()))
                    and partial[other] | excess[other].keys() <= exact[separator]
                    # A comma is common inside a value: it cannot discard a semicolon that splits more rows in part
                    # than it leaves whole, and needs two rows of advantage unless its rows start with row numbers.
                    and (separator != "," or len(partial[other]) <= len(exact[separator] - exact[other] - partial[other]))
                    and (separator == ";" or len(exact[separator] - exact[other]) > 1 or (
                        exact[separator] <= numbered_comma and not decimal_comma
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


def _model_column_name(name: object) -> object:
    # Models may return a numeric header as a JSON number. Booleans are not names.
    return str(name) if type(name) in (int, float) else name


def _correction_column(df: pd.DataFrame, name: object) -> Any:
    name = _model_column_name(name)
    if not isinstance(name, str) or not name.strip():
        raise ValidationError("The correction must specify a column name.")
    if name in df.columns:
        return name
    matches = [col for col in df.columns if str(col).casefold() == name.casefold()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValidationError(f"Column name '{name}' is ambiguous. Use the exact name.")
    raise ValidationError(f"Column '{name}' not found.")


# How the user can state the order of day and month; YYYY-MM-DD says nothing about it.
_DAY_FIRST_FORMATS = {"DD/MM/YYYY": True, "MM/DD/YYYY": False, "YYYY/MM/DD": None}
_DAY_MONTH_YEAR = r"(?<!\d)(\d{1,2})[-/., ]+(\d{1,2})[-/., ]+\d{4}(?!\d)"
_YEAR_FIRST_DATE = r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"


def _stated_day_first(date_format: object) -> bool | None:
    if date_format is None:
        return None
    key = re.sub(r"[-. ]", "/", date_format.strip().upper())[:10] if isinstance(date_format, str) else ""
    if key not in _DAY_FIRST_FORMATS:
        raise ValidationError("The date format must be DD/MM/YYYY or MM/DD/YYYY.")
    return _DAY_FIRST_FORMATS[key]


def _is_complete_date(text: str) -> bool:
    """Tell if the text has its own day, month and year: pandas fills in the missing ones."""
    try:
        return len({date_parser.parse(text, default=default) for default in (datetime(2001, 1, 1), datetime(2004, 2, 2))}) == 1
    except (ValueError, OverflowError):
        return False


def _read_dates(text: pd.Series, *, day_first: bool) -> pd.Series:
    # One format for all the values is much faster; "mixed" reads them one by one.
    guessed = guess_datetime_format(text.iloc[0], dayfirst=day_first)
    if guessed:
        dates = pd.to_datetime(text, format=guessed, errors="coerce")
        if dates.notna().all():
            return dates
    return pd.to_datetime(text, format="mixed", dayfirst=day_first, errors="coerce")


def _corrected_dates(series: pd.Series, date_format: object = None) -> pd.Series:
    """Let pandas read the dates, and reject the ones it would have to guess."""
    if pd.api.types.is_datetime64_any_dtype(series.dtype):
        return series
    stated = _stated_day_first(date_format)
    values = pd.Series(series.dropna().unique(), dtype=object)
    if values.empty:
        raise ValidationError(f"Column '{series.name}' has no values to convert to dates.")
    # Numbers can be codes or amounts: only text and dates are read.
    text = values.map(
        lambda value: value.isoformat() if isinstance(value, date) else value.strip() if isinstance(value, str) else ""
    ).astype(str)

    year_first = text.str.count(_YEAR_FIRST_DATE)
    day_month = text.mask(year_first.gt(0)).str.extract(_DAY_MONTH_YEAR).astype(float)
    needs_order = day_month[0].notna()
    day_first = stated is True or bool(day_month[0].gt(12).any())
    month_first = stated is False or bool(day_month[1].gt(12).any())

    def unreadable(example: str = "") -> ValidationError:
        return ValidationError(
            f"Some values in '{series.name}' could not be converted to dates{example}. "
            "Use complete dates with a four-digit year, such as YYYY-MM-DD."
        )

    try:
        # dayfirst would also swap the month and the day of 2026-04-03.
        dates = pd.concat([
            _read_dates(part, day_first=order)
            for part, order in ((text[~needs_order], False), (text[needs_order], day_first)) if len(part)
        ]).reindex(text.index)
    except (ValueError, TypeError, OverflowError) as exc:
        raise unreadable() from exc
    if not pd.api.types.is_datetime64_any_dtype(dates.dtype):  # with and without time zone
        raise unreadable()

    # Values that only differ in their digits have the same parts.
    shapes = text.str.replace(r"\d", "0", regex=True)
    incomplete = [shape for shape, example in text.groupby(shapes).first().items() if not _is_complete_date(example)]
    has_year = pd.Series([str(day.year) in value for day, value in zip(dates, text, strict=True)])
    unread = values[
        dates.isna() | shapes.isin(incomplete) | ~has_year | year_first.gt(1)  # two dates are a range
    ]
    if len(unread):
        raise unreadable(f" (for example '{str(unread.iloc[0])[:40]}')")

    if day_first and month_first:
        problem = "mixes day/month and month/day dates" if stated is None else f"has dates that are not {date_format}"
        raise ValidationError(f"Column '{series.name}' {problem}.")
    if not (day_first or month_first) and day_month[0].ne(day_month[1])[needs_order].any():
        raise ValidationError(
            f"Column '{series.name}' has an ambiguous day/month order. "
            "Say how its dates are written: DD/MM/YYYY or MM/DD/YYYY."
        )
    return series.map(dates.set_axis(pd.Index(values, dtype=object)))


def _stored_cells(series: pd.Series) -> list[tuple]:
    """Return each cell as SQLite keeps it once the source is active, with its type."""
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            series.to_frame("cell").to_sql("cells", conn, index=False)
            return [tuple(row) for row in conn.exec_driver_sql("SELECT cell, typeof(cell) FROM cells ORDER BY rowid")]
    finally:
        engine.dispose()


def _filled_column(series: pd.Series, value: object, date_format: object = None) -> pd.Series:
    if not isinstance(value, (str, int, float, bool)):
        raise ValidationError("The correction must specify a fill value (text, a number, or true/false).")
    if not series.hasnans:
        raise ValidationError(f"Column '{series.name}' has no empty values to fill.")
    if pd.api.types.is_datetime64_any_dtype(series.dtype):
        date_error = f"Column '{series.name}' requires an unambiguous date with a four-digit year, such as YYYY-MM-DD."
        try:
            value = _corrected_dates(pd.Series([value], name=series.name), date_format).iloc[0]
        except ValidationError as exc:
            raise ValidationError(date_error) from exc
        if (series.dt.tz is None) != (value.tzinfo is None):
            raise ValidationError(f"{date_error} Match the column's time zone.")
    elif series.isna().all():
        # Without values pandas calls it a numeric column, but there is no type to keep.
        return pd.Series(value, index=series.index, name=series.name)
    elif pd.api.types.is_numeric_dtype(series.dtype):
        try:
            if isinstance(value, bool):
                raise ValueError("Expected a number.")
            value = pd.to_numeric(value)
            if not math.isfinite(value):
                raise ValueError("Expected a finite number.")
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValidationError(f"Column '{series.name}' requires a numeric fill value.") from exc
    elif pd.api.types.infer_dtype(series) == "boolean":
        if isinstance(value, str):
            value = {"true": True, "false": False}.get(value.strip().lower())
        if not isinstance(value, bool):
            raise ValidationError(f"Column '{series.name}' requires true or false as its fill value.")
    elif isinstance(series.dtype, pd.StringDtype):
        value = str(value)

    incompatible = f"The fill value is incompatible with the existing values of column '{series.name}'."
    try:
        filled = series.fillna(value)
        kept = filled.dtype.kind == series.dtype.kind
        if kept and series.dtype == object:
            # The type SQLite gives to an object column depends on all its cells.
            pairs = zip(_stored_cells(series), _stored_cells(filled), series.notna(), strict=True)
            kept = all(before == after for before, after, existing in pairs if existing)
    except (ValueError, TypeError, OverflowError, SQLAlchemyError, pd.errors.DatabaseError) as exc:
        raise ValidationError(incompatible) from exc
    if not kept:
        raise ValidationError(incompatible)
    return filled


def _update_session_dataframe(session: dict, df: pd.DataFrame, *, deadline: float | None = None) -> dict:
    columns_info = _analyze_dataframe(df)
    preview = df.head(10).astype(object)
    preview_rows = preview.where(preview.notna(), "").to_dict(orient="records")
    # A worker can finish after its HTTP request has timed out.
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError
    session.update(df=df, columns_info=columns_info, preview_rows=preview_rows)
    return _build_response(session)


def apply_correction(session_id: str, prompt: str, *, deadline: float | None = None) -> dict:
    """Apply a natural-language correction to an uploaded CSV or Excel table."""
    from app.agent import _extract_json_object
    from app.llm_provider import get_llm

    logger.info("Applying correction | session=%s", session_id)
    session = get_session(session_id)
    if session is None:
        raise ValidationError(f"Session '{session_id}' not found.")
    if session["source_type"] not in ("csv", "xlsx"):
        raise ValidationError("Corrections are only supported for CSV and Excel sources.")
    if not prompt.strip():
        raise ValidationError("Describe a correction before applying it.")

    original: pd.DataFrame = session["df"]
    columns = [str(column) for column in original.columns]

    llm_prompt = f"""You are a data transformation assistant. The user wants to modify a CSV or Excel dataset.

Current columns: {columns}

User instruction: "{prompt}"

Respond with exactly one JSON object describing the transformation. No extra text, no markdown.

Supported actions (use a JSON number for numeric fill values):
- {{"action": "rename", "old_name": "<exact column name from the list>", "new_name": "<new name>"}}
- {{"action": "drop", "column": "<exact column name from the list>"}}
- {{"action": "convert_date", "column": "<exact column name from the list>"}}
- {{"action": "convert_date", "column": "<exact column name from the list>", "format": "<DD/MM/YYYY or MM/DD/YYYY>"}}
- {{"action": "fillna", "column": "<exact column name from the list>", "value": 0}}
- {{"action": "unsupported", "reason": "<brief explanation in the same language as the instruction>"}}

Add "format" to convert_date or fillna only when the instruction says how the dates are written now.
Never guess it, and never use it for the format the user wants to get.

JSON:"""

    raw = get_llm().invoke(llm_prompt)
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError
    action = _extract_json_object(raw)
    if action is None:
        raise ValidationError("Could not interpret the instruction. Please rephrase and try again.")

    action_type = action.get("action")
    if action_type == "rename":
        column = _correction_column(original, action.get("old_name"))
        new_name = _model_column_name(action.get("new_name"))
        if not isinstance(new_name, str) or not new_name.strip():
            raise ValidationError("Enter a non-empty new column name.")
        new_name = new_name.strip()
        if column == new_name:
            raise ValidationError(f"Column '{column}' is already named '{new_name}'.")
        df = _rename_dataframe_column(original, column, new_name)
    elif action_type == "drop":
        column = _correction_column(original, action.get("column"))
        df = _drop_dataframe_column(original, column)
    elif action_type in ("convert_date", "fillna"):
        column = _correction_column(original, action.get("column"))
        df = original.copy()
        if action_type == "convert_date":
            df[column] = _corrected_dates(original[column], action.get("format"))
        else:
            df[column] = _filled_column(original[column], action.get("value"), action.get("format"))
        if df[column].equals(original[column]):
            raise ValidationError(f"The correction made no changes to column '{column}'.")
    else:
        reason = action.get("reason")
        if action_type == "unsupported" and isinstance(reason, str) and reason.strip():
            raise ValidationError(reason)
        raise ValidationError("Unsupported correction. Try renaming, deleting, converting to dates, or filling empty values.")

    with session.setdefault("edit_lock", threading.Lock()):
        if session["df"] is not original:
            raise ValidationError("The columns changed while the correction was being prepared. Try again.")
        result = _update_session_dataframe(session, df, deadline=deadline)
    logger.info("Correction applied | session=%s | action=%s", session_id, action_type)
    return result


# ---------------------------------------------------------------------------
# Persist CSV to SQLite for querying
# ---------------------------------------------------------------------------

def rename_column(session_id: str, old_name: str, new_name: str) -> dict:
    session = get_session(session_id)
    if session is None:
        raise ValidationError(f"Session '{session_id}' not found.")
    if session["source_type"] not in ("csv", "xlsx"):
        raise ValidationError("Column rename is only supported for CSV and Excel sources.")

    with session.setdefault("edit_lock", threading.Lock()):
        df: pd.DataFrame = session["df"]
        if old_name not in df.columns:
            raise ValidationError(f"Column '{old_name}' not found.")
        result = _update_session_dataframe(session, _rename_dataframe_column(df, old_name, new_name))
    logger.info("Column renamed | session=%s | %s -> %s", session_id, old_name, new_name)
    return result


def drop_column(session_id: str, column_name: str) -> dict:
    session = get_session(session_id)
    if session is None:
        raise ValidationError(f"Session '{session_id}' not found.")
    if session["source_type"] not in ("csv", "xlsx"):
        raise ValidationError("Column drop is only supported for CSV and Excel sources.")

    with session.setdefault("edit_lock", threading.Lock()):
        df: pd.DataFrame = session["df"]
        if column_name not in df.columns:
            raise ValidationError(f"Column '{column_name}' not found.")
        result = _update_session_dataframe(session, _drop_dataframe_column(df, column_name))
    logger.info("Column dropped | session=%s | col=%s", session_id, column_name)
    return result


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
