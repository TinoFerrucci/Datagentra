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
import zipfile
from collections.abc import Iterator
from contextlib import closing, suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from string import ascii_lowercase, ascii_uppercase
from tempfile import gettempdir
from typing import Any, Literal, NamedTuple
from unicodedata import decimal

import pandas as pd
import xlrd
from dateutil import parser as date_parser
from openpyxl.styles.numbers import is_date_format, is_timedelta_format
from openpyxl.utils.datetime import from_excel
from pandas.tseries.api import guess_datetime_format
from sqlalchemy import create_engine
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.logger import get_logger

logger = get_logger("data_loader")

MAX_COLUMNS = 30
MAX_TABLES = 20
MAX_FILE_SIZE_MB = int(os.getenv("MAX_UPLOAD_SIZE_MB", "50"))


class ValidationError(Exception):
    pass


class AmbiguousCsvError(ValidationError):
    """The separator is not clear: the options show how the file reads with each one."""

    def __init__(self, message: str, options: list[dict]) -> None:
        super().__init__(message)
        self.options = options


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


def remove_upload(session_id: str) -> bool:
    """Delete the temporary copy of an upload and forget it. False if there is no such upload."""
    session = get_session(session_id)
    if session is None:
        return False
    # The same lock as the writer of the copy, so it is not deleted halfway through.
    with session.setdefault("persist_lock", threading.Lock()):
        # First the file: if it cannot be deleted, the upload stays and can be removed later.
        # Then what SQLite leaves next to a WAL database that is deleted while it is being read.
        for suffix in ("", "-wal", "-shm"):
            (Path(gettempdir()) / f"datagentra_{session_id}.db{suffix}").unlink(missing_ok=True)
        delete_session(session_id)
    return True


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


def _binary_marker(value: Any) -> Any:
    """Bytes, such as a photo in a SQLite BLOB, as text a response can carry."""
    if not isinstance(value, bytes):
        return value
    return f"<binary, {len(value)} {'byte' if len(value) == 1 else 'bytes'}>"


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
        info["top_values"] = [_binary_marker(value) for value in top.index]

    return info


def _analyze_dataframe(df: pd.DataFrame) -> dict:
    return {col: _analyze_column(df[col]) for col in df.columns}


# ---------------------------------------------------------------------------
# CSV loader
# ---------------------------------------------------------------------------

CsvSeparator = Literal["comma", "semicolon", "tab"]
_CSV_SEPARATORS = {"comma": ",", "semicolon": ";", "tab": "\t"}
_SINGLE_COLUMN = "\x1f"
_CSV_SAMPLE_ROWS = 32
_CSV_SAMPLE_RECORD_CHARS = 256 * 1024
_CSV_PREVIEW_ROWS = 5
_CSV_PREVIEW_CHARS = 100
_CSV_CONVERTED_PREVIEW_CHARS = 1024 * 1024  # a larger file is too slow to convert once per separator
# What rules out a column of numbers: a word, a comma, or the leading zero of a code such as '007'.
_NOT_PLAIN_NUMBERS = re.compile(r"[^0-9eE+. \t\n-]|^[ \t]*[+-]?0[0-9]", re.MULTILINE)
_BOOLEANS = ("True", "TRUE", "true", "False", "FALSE", "false")
# '7', '7,5', '1.234,56' or '1,25E+08'; '1.5' is not one of them.
_EUROPEAN_NUMBER = r"[+-]?(?:(?:[1-9]\d{0,2}(?:\.\d{3})+|\d+)(?:,\d+)?|\d+,\d+[eE][+-]?\d+)"

# '1,5', '2,5 kg', '1,5 m2', '1,5 m3/s', '1,5 m^3/s' or '1,5 g/100ml'; not a row number and the value after it, as in '1,30,Ana' or '1,10x20'.
# Before a slash, digits only belong to a unit when they follow its letters: 'm3/s', not '12/100' or 'Calle 3/'.
# A short unit may come first, before a power with a slash or before ' /100': 'Pa m^3/mol', 'kg CO2 /100 km'.
# It is not a word such as 'de' or 'ref'. The term after it is short, maybe after '(' or '·': 'CO2', '(m^3', not 'ver tabla'.
# After a mass or a volume it may be long: 'mg sodio'. 'A' is the ampere, but not in 'A P^3/s' or 'A la venta'.
# The unit after a power's slash is short: not 'P^3/Norte'.
# A '^' or a space before /100 counts in the unit after the number, and a '^' also after a slash ('m/s^2/K'); not 'de cada /100' or 'Cartel P^3/'.
# After several words, ' /100' needs a short unit word and a short unit after it: 'g de sal /100g', not 'de la serie /100 ud'.
_NOT_PROSE_WORD = r"(?!(?i:(?-i:a)|al|and|an|are|as|at|be|but|by|con|de|del|el|en|es|fue|ha|han|has|hay|he|her|his|how|in|is|it|its|la|las|le|les|lo|los|me|mi|mis|más|no|not|o|of|on|or|os|our|out|per|por|que|ref|se|she|si|sin|son|su|sus|te|the|to|tu|tus|un|una|uno|was|we|who|why|y|ya|you)\b)"
_SHORT_PREFIX = _NOT_PROSE_WORD + r"(?![A-Z][a-z]{2}\s|A\sP\^)[^\W\d_]{1,3}\s"
_PREFIXED_TERM = (
    r"(?:(?:[kmµμ]?g|m?[lL])\s[^\d\s,]*[^\W\d_]"
    r"|" + _SHORT_PREFIX + r"(?:[^\d\s,]*[^\w\s,])?[^\W\d_]{1,3})"
)
_SLASH_UNIT = r"\(?[^\W\d_]{1,4}(?![^\W\d_])"
_DECIMAL_COMMA_VALUE = (
    r"\s*\d+,\d+(?:[eE][+-]?\d+)?"
    r"(?:\s*(?:"
    + _PREFIXED_TERM + r"\^[23](?=/" + _SLASH_UNIT + r")"
    r"|[^\d\s,]*[^\W\d_]\^[23](?=/)"
    r"|(?:" + _PREFIXED_TERM + r"|[^\d\s,]*[^\W\d_])(?:\^?[23])?\s/100(?=\s?[^\W\d_])"
    r"|" + _NOT_PROSE_WORD + r"(?!A\s(?i:la|las|los)\s)[^\W\d_]{1,3}(?:\s[^\W\d_]+)+\s/100\s?[^\W\d_]{1,2}(?![^\W\d_])))?"
    r"[^\d,]*"
    r"(?:(?:(?<=[^\W\d_])[23](?=/)|/[^\W\d_]+\^[23](?=/)|(?:(?<=[^\W\d_])|(?<=[^\W\d_][23])|(?<=[^\W\d_]\^[23]))/100(?=\s?[^\W\d_]))[^\d,]*)*"
    r"(?:[23]\s*)?"
)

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


class _UnclosedQuote(Exception):
    pass


def _sample_records(text: str, stream: io.StringIO, separator: str, start: int) -> Iterator[tuple[int, list[str]]]:
    """Yield the records that the load would read; bound what an unclosed quote can consume."""
    stream.seek(start)
    blank = " \t\r\n".replace(separator, "")  # pandas skips unquoted lines made of these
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
                # Past the sample size, only a quote that can still close is worth reading.
                if text.find('"', continuation) == -1:
                    raise _UnclosedQuote
                stream.seek(continuation)
                line, remaining = stream.readline(), len(text)
        reached_eof = not line
        return line

    rows = csv.reader(iter(read_line, ""), delimiter=separator)
    for _ in range(_CSV_SAMPLE_ROWS):
        while True:
            offset = stream.tell()
            remaining = None
            row = next(rows, None)
            if row is None:
                return
            if reached_eof:  # the file ended inside a quoted value
                raise _UnclosedQuote
            if text[offset:stream.tell()].strip(blank):
                break
        yield offset, row


class _Sample(NamedTuple):
    header_text: str  # as written in the file
    header: list[str]
    rows: list[list[str]]
    row_offsets: list[int]  # where each sampled row starts in the file
    unclosed: bool  # a data row has a quote that never closes: the file cannot load this way


def _line_number(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + text.count("\r", 0, offset) - text.count("\r\n", 0, offset) + 1


def _read_sample(text: str, stream: io.StringIO, separator: str, start: int) -> _Sample:
    """Read the sample with one separator. An unclosed quote in the header raises."""
    offset, header = next(_sample_records(text, stream, separator, start), (start, []))
    end = stream.tell()
    rows: list[list[str]] = []
    row_offsets: list[int] = []
    try:
        for row_offset, row in _sample_records(text, stream, separator, end):
            rows.append(row)
            row_offsets.append(row_offset)
    except _UnclosedQuote:
        return _Sample(text[offset:end], header, rows, row_offsets, True)
    return _Sample(text[offset:end], header, rows, row_offsets, False)


def _comma_beats_semicolon(comma: _Sample, semicolon: _Sample) -> bool:
    """Numbered rows that the comma fills, against a semicolon that fills none: it is part of a column name."""
    width = len(semicolon.header)
    return (
        3 <= width <= len(comma.header)  # two names, or a wider header than the comma one, stay a doubt
        and all(len(row) != width for row in semicolon.rows)
        and not any(re.fullmatch(_DECIMAL_COMMA_VALUE, row[0]) for row in semicolon.rows)
        and all(row[0].strip() == str(number) for number, row in enumerate(comma.rows, 1))
    )


def _comma_disputes_semicolon(comma: _Sample, semicolon: _Sample) -> bool:
    """A wider comma header that splits every row and fills some, with no extra values or open quote in the sampled rows."""
    width = len(comma.header)
    return (
        not comma.unclosed
        and not any(any(row[len(comma.header):]) for row in comma.rows)  # extra values would stop the comma load
        and width > len(semicolon.header)
        and all(len(row) > 1 for row in comma.rows)
        and any(len(row) == width for row in comma.rows)
    )


def _has_one_short_row(comma: _Sample, semicolon: _Sample) -> bool:
    """A semicolon that fills all rows but one short one, against a comma that barely splits them."""
    width = len(semicolon.header)
    uneven = [len(row) for row in semicolon.rows if len(row) != width]
    split = [len(row) for row in comma.rows if len(row) > 1]
    return (
        not semicolon.unclosed
        and len(semicolon.rows) > 2
        and len(uneven) == 1
        and uneven[0] < width
        and len(split) <= 1
        and len(comma.header) not in split
    )


def _detect_separator(text: str, stream: io.StringIO, start: int) -> tuple[str | None, bool]:
    """Return the separator only when it is clear, and whether it has data rows that back it.

    Clear: it is the only one with two columns or more and every sampled row as wide as the header.
    The comma is common inside names and values, so it also needs that no other separator splits both
    the header and some row. The helpers above hold the exceptions between comma and semicolon.
    """
    samples: dict[str, _Sample] = {}
    for separator in _CSV_SEPARATORS.values():
        with suppress(_UnclosedQuote):
            samples[separator] = _read_sample(text, stream, separator, start)

    splitting = {separator: sample for separator, sample in samples.items() if len(sample.header) > 1}
    if not splitting:
        # A quote that one separator cannot close in the header is not one column or a title:
        # loading with it reports the error.
        unreadable = [separator for separator in _CSV_SEPARATORS.values() if separator not in samples]
        if unreadable:
            return unreadable[0], False
        # One column, unless a separator splits two rows or more: that may be a table under a title.
        if any(sum(len(row) > 1 for row in sample.rows) + sample.unclosed > 1 for sample in samples.values()):
            return None, False
        return _SINGLE_COLUMN, False

    clear = [
        separator
        for separator, sample in splitting.items()
        if not sample.unclosed and all(len(row) == len(sample.header) for row in sample.rows)
    ]
    if not clear and all(sample.unclosed for sample in splitting.values()):
        return next(iter(splitting)), False  # the load reports the unclosed quote
    comma, semicolon = splitting.get(","), splitting.get(";")
    both = comma is not None and semicolon is not None
    if not clear and both and "\t" not in splitting and _has_one_short_row(comma, semicolon):
        return ";", True
    if len(clear) != 1:
        return None, False
    if clear[0] == "," and any(
        len(row) > 1
        for separator, sample in splitting.items()
        if separator != "," and not (separator == ";" and _comma_beats_semicolon(splitting[","], sample))
        for row in sample.rows
    ):
        return None, False
    if clear[0] == ";" and both and _comma_disputes_semicolon(comma, semicolon):
        return None, False
    return clear[0], bool(splitting[clear[0]].rows)


def _preview_text(value: str) -> str:
    return value if len(value) <= _CSV_PREVIEW_CHARS else value[:_CSV_PREVIEW_CHARS] + "\u2026"


def _preview_cell(value: Any) -> Any:
    """A loaded value as JSON can carry it, with long text cut."""
    if isinstance(value, float) and not math.isfinite(value):
        value = str(value)
    elif isinstance(value, int) and abs(value) > 2**53 - 1:
        value = str(value)  # the browser would round it
    return _preview_text(value) if isinstance(value, str) else value


def _preview_frame(df: pd.DataFrame, rows: int) -> pd.DataFrame:
    """The first rows as plain Python values, with empty cells as text a response can carry."""
    preview = df.head(rows).astype(object)
    return preview.where(preview.notna(), "").map(_binary_marker)


def _sample_problem(text: str, sample: _Sample) -> str | None:
    """What the sample already proves stops the load, without reading the rest of the file."""
    width = len(sample.header)
    if width > MAX_COLUMNS:
        return (
            f"CSV has {width} columns but maximum allowed is {MAX_COLUMNS}. "
            "Please reduce the number of columns before uploading."
        )
    for offset, row in zip(sample.row_offsets, sample.rows, strict=True):
        if any(row[width:]):
            return (
                f"CSV row {_line_number(text, offset)} has {len(row)} fields but the header has {width}; "
                "check the separator and the quotes."
            )
    return None


def _separator_options(text: str, stream: io.StringIO, start: int, blank_header: int) -> list[dict]:
    """How the file would read with each possible separator, the best fit first."""
    readings = [("comma", start, False), ("semicolon", start, False), ("tab", blank_header, False)]
    if blank_header != start:  # a blank tab line on top: TSV can also skip it
        readings.append(("tab", start, True))

    options = []
    for name, offset, skip_blank_header in readings:
        delimiter = _CSV_SEPARATORS[name]
        try:
            sample = _read_sample(text, stream, delimiter, offset)
        except _UnclosedQuote:
            continue
        if sample.unclosed or not sample.header:
            continue
        width = len(sample.header)
        columns = None
        problem = _sample_problem(text, sample)
        if problem is None and len(text) <= _CSV_CONVERTED_PREVIEW_CHARS:
            try:
                # The whole file, as loaded: a value further down can change how the first ones are converted.
                df = _read_csv(text, stream, delimiter, offset)
                columns = list(df.columns)
                rows = _preview_frame(df, _CSV_PREVIEW_ROWS).to_dict(orient="split")["data"]
            except Exception as exc:  # whatever stops the load
                problem = f"Cannot be loaded: {str(exc).strip()}"
        converted = columns is not None
        if columns is None:  # not converted: show how the file splits
            with io.StringIO(sample.header_text, newline="") as header:
                names = pd.read_csv(header, sep=delimiter, index_col=False, nrows=0)
            _normalize_column_names(names)
            columns = list(names.columns)
            # Short rows are filled and empty extra fields dropped. Extra values stay visible.
            rows = [
                row if any(row[width:]) else row[:width] + [""] * (width - len(row))
                for row in sample.rows[:_CSV_PREVIEW_ROWS]
            ]
        options.append({
            "separator": name,
            "skip_blank_header": skip_blank_header,
            "columns": [_preview_text(column) for column in columns[:MAX_COLUMNS]],
            "rows": [[_preview_cell(value) for value in row[:MAX_COLUMNS]] for row in rows],
            "mismatched_rows": sum(len(row) != width for row in sample.rows),
            "problem": problem,
            "converted": converted,
        })
    return sorted(
        options,
        key=lambda o: (o["problem"] is not None, len(o["columns"]) < 2, o["mismatched_rows"], -len(o["columns"])),
    )


def _csv_format(text: str, stream: io.StringIO, separator: CsvSeparator | None, skip_blank_header: bool) -> tuple[str, int]:
    first_value = re.search(r"[^ \t\r\n]", text)
    start = _line_start(text, first_value.start()) if first_value else len(text)
    tab = text.rfind("\t", 0, start)
    blank_header = _line_start(text, tab) if tab != -1 else start
    if tab != -1:
        # A blank tab line too narrow for the first row is a data row below the header.
        widest = 0
        with suppress(_UnclosedQuote):
            for _, row in _sample_records(text, stream, "\t", start):
                widest = max(widest, len(row))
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
    # A blank tab line may be an unnamed TSV header: only comma or semicolon data rules that out.
    if delimiter is not None and (tab == -1 or (delimiter != "\t" and supported)):
        return delimiter, start

    if tab == -1:
        message = "Ambiguous CSV separator. Retry with separator=comma, separator=semicolon, or separator=tab."
    else:
        message = (
            "Ambiguous CSV header: a leading blank line contains tabs. Retry with separator=tab to keep it, "
            "separator=tab&skip_blank_header=true to skip it in TSV, or separator=comma or separator=semicolon for CSV."
        )
    options = _separator_options(text, stream, start, blank_header)
    if not options:
        raise ValidationError("Could not parse CSV: a quoted value is never closed.")
    message += " If there is a title above the table, delete the lines above the column names and upload the file again."
    raise AmbiguousCsvError(message, options)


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
        if numbers.notna().all() and numbers.abs().lt(math.inf).all():
            df[column] = numbers


def _convert_single_column(df: pd.DataFrame) -> None:
    """Turn the text of a single column into numbers or booleans when no value loses anything."""
    column = df.columns[0]
    values = df[column].dropna()
    if df.empty:
        return
    if not values.empty and values.iloc[0] in _BOOLEANS and values.isin(_BOOLEANS).all():
        flags = values.str.lower() == "true"
        if len(values) == len(df):
            df[column] = flags
        else:
            missing = pd.Series(pd.NA, index=df.index, dtype="boolean")
            missing.loc[flags.index] = flags
            df[column] = missing
    # One search over all the values: a check per value is several times slower.
    elif not _NOT_PLAIN_NUMBERS.search("\n".join(values.to_numpy())):
        try:
            numbers = df[column].astype("float64")  # much faster than pd.to_numeric on text
        except ValueError:
            return  # such as '1-2' or a blank value
        # Larger numbers, such as long identifiers, would be rounded or not fit in SQLite.
        if (numbers.abs() > 2**53 - 1).any():
            return
        if len(values) == len(df):  # an empty value needs a float column
            with suppress(ValueError):  # a value with decimals or an exponent
                numbers = df[column].astype("int64")
        df[column] = numbers


def _infinite_columns(df: pd.DataFrame) -> list[str]:
    infinite = []
    for column in df.columns:
        series = df[column]
        if pd.api.types.is_float_dtype(series.dtype):
            has_infinity = bool((series.abs() == math.inf).any())
        elif series.dtype == object:
            # A large mixed column can hold an infinity parsed in a numeric block next to text.
            has_infinity = any(isinstance(value, float) and math.isinf(value) for value in series)
        else:
            has_infinity = False
        if has_infinity:
            infinite.append(column)
    return infinite


def _read_csv(text: str, stream: io.StringIO, delimiter: str, start: int) -> pd.DataFrame:
    """The data as one separator loads it: parsed, validated and converted."""
    skipped = text.count("\n", 0, start) + text.count("\r", 0, start) - text.count("\r\n", 0, start)
    # index_col=False: no column of the file ever becomes the index, which is not persisted.
    options: dict[str, Any] = {"sep": delimiter, "index_col": False}
    if delimiter == _SINGLE_COLUMN:
        if delimiter in text:
            raise ValidationError("Remove the unit separator control character from the CSV and try again.")
        options.update(dtype=str, keep_default_na=False, na_values=[""])  # only empty values are missing
    stream.seek(start)
    header = pd.read_csv(stream, nrows=0, **options)  # the header as pandas reads it
    stream.seek(start)
    _reject_extra_fields(stream, delimiter, len(header.columns), skipped)
    stream.seek(start)
    df = pd.read_csv(stream, **options)
    if delimiter != _SINGLE_COLUMN and (infinite := _infinite_columns(df)):
        # Infinity is not a value JSON or SQLite can keep as a number: read those columns as text.
        stream.seek(start)
        text_df = pd.read_csv(stream, dtype=str, **options)
        for column in infinite:
            df[column] = text_df[column]
    if delimiter == ";":
        stream.seek(start)
        _apply_decimal_comma(df, pd.read_csv(stream, dtype=str, **options))
    elif delimiter == _SINGLE_COLUMN:
        _convert_single_column(df)

    if len(df.columns) > MAX_COLUMNS:
        logger.warning("CSV rejected: %d columns exceeds limit %d", len(df.columns), MAX_COLUMNS)
        raise ValidationError(
            f"CSV has {len(df.columns)} columns but maximum allowed is {MAX_COLUMNS}. "
            "Please reduce the number of columns before uploading."
        )

    _normalize_column_names(df)
    return df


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
            df = _read_csv(text, stream, delimiter, start)
    except ValidationError:
        raise
    except Exception as exc:
        logger.error("CSV parse error | filename=%s | error=%s", filename, exc)
        raise ValidationError(f"Could not parse CSV: {exc}") from exc

    session_id = str(uuid.uuid4())
    columns_info = _analyze_dataframe(df)
    preview = _preview_frame(df, 10).to_dict(orient="records")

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

_XLS_SIGNATURES = (
    b"\x09\x00\x04\x00\x07\x00\x10\x00",  # BIFF2
    b"\x09\x02\x06\x00\x00\x00\x10\x00",  # BIFF3
    b"\x09\x04\x06\x00\x00\x00\x10\x00",  # BIFF4
    xlrd.XLS_SIGNATURE,
)


def _open_xls(content: bytes) -> xlrd.Book:
    """Open an .xls so that durations and impossible dates read as they do from an .xlsx."""
    book = xlrd.open_workbook(file_contents=content)
    # Only this reading knows each cell's format. pandas gets the other one: here, formatted empty cells count as data.
    try:
        styles = xlrd.open_workbook(file_contents=content, formatting_info=True)
        style_sheet = styles.sheet_by_index(0)
    except Exception as exc:
        logger.warning("Could not read .xls formats | error=%r", exc)
        raise ValidationError("Could not read .xls formats to distinguish durations from dates.") from exc
    sheet = book.sheet_by_index(0)
    for row in range(sheet.nrows):
        for column in range(sheet.ncols):
            kind = sheet.cell_type(row, column)
            if kind not in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE):
                continue
            value = sheet.cell_value(row, column)
            if not math.isfinite(value):
                continue  # pandas keeps it, so validation rejects the infinity
            try:
                style = styles.xf_list[style_sheet.cell_xf_index(row, column)]
                number_format = styles.format_map[style.format_key].format_str
            except Exception as exc:
                logger.warning("Could not read .xls cell format | error=%r", exc)
                raise ValidationError("Could not read .xls formats to distinguish durations from dates.") from exc
            try:
                if number_format and is_timedelta_format(number_format) and is_date_format(number_format):
                    sheet.put_cell(row, column, xlrd.XL_CELL_TEXT, from_excel(value, timedelta=True), 0)
                    continue
                if kind == xlrd.XL_CELL_DATE:
                    xlrd.xldate_as_datetime(value, book.datemode)  # pandas keeps the number if this overflows
            except (OverflowError, ValueError):
                sheet.put_cell(row, column, xlrd.XL_CELL_ERROR, None, 0)
    return book


def load_excel(content: bytes, filename: str) -> dict:
    size_mb = len(content) / (1024 * 1024)
    logger.info("Excel upload | filename=%s | size=%.2fMB", filename, size_mb)
    if size_mb > MAX_FILE_SIZE_MB:
        raise ValidationError(f"File exceeds maximum size of {MAX_FILE_SIZE_MB}MB (got {size_mb:.1f}MB).")

    try:
        # By content, not by name: an .xlsx renamed to .xls still goes to openpyxl.
        if content.startswith(_XLS_SIGNATURES):
            df = pd.read_excel(_open_xls(content), engine="xlrd")
        elif zipfile.is_zipfile(io.BytesIO(content)):
            # A ZIP, even with bytes before it, goes straight to openpyxl: pandas only knows its usual layout.
            df = pd.read_excel(io.BytesIO(content), engine="openpyxl")
        else:
            df = pd.read_excel(io.BytesIO(content), engine=None)
    except Exception as exc:
        logger.error("Excel parse error | filename=%s | error=%s", filename, exc)
        raise ValidationError(f"Could not parse Excel file: {exc}") from exc

    if len(df.columns) > MAX_COLUMNS:
        raise ValidationError(
            f"Excel has {len(df.columns)} columns but maximum allowed is {MAX_COLUMNS}."
        )

    _normalize_column_names(df)
    if infinite := _infinite_columns(df):
        # JSON cannot carry an infinity, so the response would fail.
        raise ValidationError(f"Excel column '{infinite[0]}' has an infinite number, which cannot be loaded.")

    session_id = str(uuid.uuid4())
    columns_info = _analyze_dataframe(df)
    preview = _preview_frame(df, 10).to_dict(orient="records")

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
                        preview_rows = _preview_frame(df_table, 10).to_dict(orient="records")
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
    # A header can be blank, such as " ": only an exact name selects it.
    if isinstance(name, str) and name in df.columns:
        return name
    if not isinstance(name, str) or not name.strip():
        raise ValidationError("The correction must specify a column name.")
    matches = [col for col in df.columns if str(col).casefold() == name.casefold()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValidationError(f"Column name '{name}' is ambiguous. Use the exact name.")
    raise ValidationError(f"Column '{name}' not found.")


# How the user can state the order of day and month; YYYY-MM-DD says nothing about it.
_DATE_TIME_FORMAT = r"(?:[ T,]+(?:AM/PM|[ 0-9TtHhMmSsAaPpZzFf+:.,'-])+)?"
_STATED_FORMAT = re.compile(
    rf"(?:(DD?[-/. ]MM?)|(MM?[-/. ]DD?))[-/. ]YYYY{_DATE_TIME_FORMAT}"
    rf"|YYYY[-/. ]MM?[-/. ]DD?{_DATE_TIME_FORMAT}"
    rf"|M{{3,4}}[-/., ]+D{{1,2}}[-/., ]+YYYY{_DATE_TIME_FORMAT}"
    rf"|D{{1,2}}[-/., ]+M{{3,4}}[-/., ]+YYYY{_DATE_TIME_FORMAT}",
    re.IGNORECASE,
)
_DAY_MONTH_YEAR = r"(?<!\d)(\d{1,2})[-/., ]+(\d{1,2})[-/., ]+\d{4}(?!\d)"

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY = r"(?<![\d:])\d{1,2}(?:st|nd|rd|th)?"
_DATE = re.compile(
    r"(?<!\d)(?:"
    r"\d{4}\s*[-/. ]\s*\d{1,2}\s*[-/. ]\s*\d{1,2}"
    r"|\d{4}\s*[-/. ]\s*" + _MONTH + r"\s*[-/. ]\s*\d{1,2}"
    r"|(?<!:)\d{1,2}[-/.,\s]+\d{1,2}[-/.,\s]+\d{4}"
    r"|\d{8}"
    rf"|{_DAY}\s*{_MONTH}\s*\d{{4}}"
    rf"|{_MONTH}[-/.,\s]+\d{{4}}[-/.,\s]+{_DAY}"
    rf"|(?:{_DAY}[-/.,\s]+(?:of )?)?{_MONTH}[-/.,\s]+(?:{_DAY}[-/.,\s]+)?\d{{4}}"
    r")(?!\d)",
    re.IGNORECASE,
)
# What may surround the date: weekday names and at most one time, with its time zone.
_MERIDIEM = r"[ap]\.?\s?m\.?"
_TIME = (
    rf"(?:\d{{1,2}}:\d{{2}}(?::\d{{2}}(?:[.,]\d+)?)?(?: ?{_MERIDIEM})?"
    rf"|\d{{1,2}} ?{_MERIDIEM}"
    r"|(?<=T)\d{2}(?:\d{2}(?:\d{2}(?:\.\d+)?)?)?"
    r"|\d{1,2}h(?:\d{2})?)"
)
_TIME_RE = re.compile(_TIME, re.IGNORECASE)
# A single digit needs its minutes or to touch them, as in '10:00+2': dateutil reads the sign of 'UTC+2'
# backwards, and in '10:00 +1' it can mean the next day.
_ZONE_NAME = r"(?: ?(?:Z(?! ?[+-])|UTC|GMT))?"  # 'Z-11' would be read as +11
_ZONE = _ZONE_NAME + r"(?: ?(?:[+-]\d{2}(?::?\d{2})?|\+\d:[0-5]\d|(?<=\d)\+\d(?!\d)))?"
_FILLER = r"(?:[\s,.();'\"]|(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*|at |of |on |T(?=\d))*"
# Without a time, only a whole offset such as ' -05:00': a loose number is not a time zone.
_ONE_TIME = re.compile(
    rf"{_FILLER}(?:(?:{_TIME}){_ZONE}|{_ZONE_NAME}(?: [+-]\d{{2}}:\d{{2}})?){_FILLER}", re.IGNORECASE
)
_YEAR_FIRST_DATE = r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
# Also '2026 - 03 - 04' and '20260304', with or without the digits of the time.
_YEAR_FIRST_NUMBERS = r"(?<!\d)(?<!\d\.)\d{4}(?:\s*[-/. ]\s*(\d{1,2})\s*[-/. ]\s*(\d{1,2})|(\d\d)(\d\d)(?:\d{6})?)(?!\d)"
# The end of an interval, as in '10:00-12:00' or '9 AM -11', looks like a negative time zone.
# Offsets have these minutes; others are not read as a shorter offset followed by something else.
_NEGATIVE_ZONE = re.compile(r"-(0\d|1[0-2])(?::?([0-5]\d))?(?!:?\d)", re.IGNORECASE)
# Formats that name date fields; arbitrary prose without them does not explain a year-first date.
_DATE_FORMAT_HINT = re.compile(
    r"%[a-z]"
    r"|yyyy|uuuu|aaaa|jjjj|a(?:ñ|ni)o|year|month|mes|d[ií]a|iso|rfc|auto|date|mixed|time"
    # Letters of a date, maybe followed by those of the time, as in 'ymd_HMS' or 'YmdHMS': '_' also
    # separates them. A lone 'a' or 'y' is a Spanish word.
    r"|(?<![^\W_])(?![ay](?![^\W_]))[ymdjat]{1,8}(?:h{1,2}(?:m{1,2}(?:s{1,2})?)?)?(?![^\W_])",
    re.IGNORECASE,
)
# A format that puts the day right after the year contradicts a cell such as '2026-03-04'.
_YEAR_IN_FORMAT = (
    r"(?<![^\W\d_])(?:%y|yyyy|yy|aaaa|aa|jjjj|uuuu|years?|a(?:ñ|ni)os?|j)(?![^\W\d_])"
)
# 'do' in 'do not' is not a day, and 'date' is the label of the date when its order is explained.
_DO_DAY = r"do(?!\s+not(?![^\W\d_]))"
_DAY_SPELLING = rf"(?:{_DO_DAY}|dd?|jj|tt|d[ií]a|day)"
_DAY_WORD = rf"(?:{_DAY_SPELLING}|gg)"
_DAY_TOKEN = rf"(?:%[de]|{_DAY_SPELLING}(?![a-ln-z]))"
_DAY_IN_FORMAT = rf"(?<![^\W\d_])(?:{_DAY_WORD}|%[de])(?![^\W\d_])"
_DATE_WORD = r"(?<![^\W\d_])date(?![^\W\d_])"
# A lone 'M' is the month, and 'comma' or 'mesa' are not 'mm' or 'mes'.
_MONTH_IN_FORMAT = r"(?<![^\W\d_])(?:month[a-z]*|mes(?:es)?|m{1,4}|%b|l{3,4})(?![^\W\d_])"
# The month in 'day of the month' or 'día del mes' only names the day.
_MONTH_BUT_IN_DAY = (
    r"(?<!(?:day|ate) of )(?<!(?:day|ate) of the )(?<!(?:day|ate) of that )(?<!d[ií]a del )(?<!d[ií]a de ese )"
    + _MONTH_IN_FORMAT
)
# A note after 'date' can still say that the month comes first.
_FORMAT_ORDER_AFTER_MONTH = (
    r"(?!\s*(?:first|primero)\b"
    r"|\s*(?:before|antes)\s+(?:(?:the|del)\s+)?(?:day|date|d[ií]a)\b"
    r"|\s*(?:then|luego)\s+(?:day|date|d[ií]a|d{1,2})(?![^\W\d_])"
    r"|\s*[-/]\s*(?:day|date|d[ií]a|d{1,2})(?![^\W\d_]))"
)
_MAX_DATE_FORMAT_CHARS = 200
_YEAR_DAY_FORMAT = re.compile(
    r"(?:%y|yy|aa|jjjj|uuuu|a(?:ñ|ni)o|year)"
    r"(?:[^a-z]|then)*"
    rf"{_DAY_TOKEN}"  # followed by the month or by no letter
    r"|(?<![a-z])y[^a-z]+d{1,2}[^a-z]+m"  # 'Y D M'; 'y día' alone is Spanish for 'and day'
    # A lone 'y' joined to a day: 'y-d-LLL', 'y--d-LLL' or 'y, luego día, luego mes'.
    rf"|(?<![a-z])y(?:[\s\-/._]*[-/._][\s\-/._]*|\s*,\s*(?:(?:luego|then)\s+)?){_DAY_TOKEN}"
    r"|(?<![a-z])[yaj][^a-z]*(?:d{1,2}|t{1,2})[^a-z]*m(?![a-gi-ln-su-z])"  # 'a_d_m', 'j_t_m', 'adm_HMS'
    # In words, as in 'año, luego día, luego mes': no month between the year and the day.
    rf"|{_YEAR_IN_FORMAT}(?:(?!{_MONTH_BUT_IN_DAY})[\s\S])*?{_DAY_IN_FORMAT}"
    rf"(?:(?!{_MONTH_BUT_IN_DAY})[\s\S])*?{_MONTH_BUT_IN_DAY}"
    # With 'date' as the label, 'month first', 'month before day' or 'month - day' still sets the order.
    rf"|{_YEAR_IN_FORMAT}(?:(?!{_MONTH_BUT_IN_DAY})[\s\S])*?{_DATE_WORD}"
    rf"(?:(?!{_MONTH_BUT_IN_DAY})[\s\S])*?{_MONTH_BUT_IN_DAY}{_FORMAT_ORDER_AFTER_MONTH}",
    re.IGNORECASE,
)
# ctime writes the year after the time: 'Thu Jan 15 10:00:00 UTC 2026'.
_CTIME = re.compile(
    rf"({_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+)"
    rf"(\d{{1,2}}:\d{{2}}(?::\d{{2}})?(?:\s*{_MERIDIEM})?"
    rf"(?:\s*(?:Z|UTC|GMT|[+-]\d{{2}}:?\d{{2}}))?)\s+(\d{{4}})",
    re.IGNORECASE,
)


def _stated_day_first(date_format: object) -> tuple[bool | None, bool]:
    """Return the order that the format states, and whether it could be read."""
    if date_format is None or date_format == "":
        return None, True
    match = _STATED_FORMAT.fullmatch(date_format.strip()) if isinstance(date_format, str) else None
    if match is None:
        return None, False
    return (True if match[1] else False if match[2] else None), True


def _is_time_zone(before: str, time_match: re.Match, zone: re.Match) -> bool:
    """Tell if the negative number after a time is its offset, not the end of an interval."""
    time = time_match[0]
    meridiem = re.search(_MERIDIEM, time, re.IGNORECASE)
    if (meridiem or "h" in time.lower()) and zone[2] is None:
        return False
    if re.search("UTC|GMT", before[time_match.end():], re.IGNORECASE):
        return True
    attached = time_match.end() == len(before)
    compact = len(zone[0]) == 5  # '-0500', which is not how an interval ends
    if meridiem and compact and (":" in time or not attached):
        return True
    # A 'T' or the seconds make it a timestamp, at any hour of the day.
    if not meridiem and (before[:time_match.start()].endswith(("T", "t")) or re.match(r"\d{1,2}:\d{2}:\d{2}", time)):
        return True
    if compact and not attached and int(zone[1]) < 12:  # as in '04:00 -0500'; '-1200' is hardly an offset
        return True
    hour = int(re.match(r"\d{1,2}", time)[0])
    if int(zone[1]) >= hour:
        return False
    if not attached:  # as in '10:00 -05:00'
        return True
    if meridiem or ":" not in time:
        return False
    # As in '22:00-06:00', it is usually an interval: only a morning 'HH:00' offset is not.
    return compact or (re.fullmatch(r"\d{2}:\d{2}", time) is not None and hour < 12 and zone[2] == "00")


def _has_one_time(text: str) -> bool:
    """Tell if nothing but one time goes with the date."""
    text = _CTIME.sub(r"\1\3 \2", text)
    text = re.sub(r"^(\d{8})(\d{2})(\d{2})(\d{2})$", r"\1 \2:\3:\4", text)  # '20260115143000'
    date_match = _DATE.search(text)
    if date_match is None:
        return False
    after = text[date_match.end():]
    # A dash before the time is a separator, as in '2026-04-03 - 14:30' or '15/01/2026-14:30'.
    after = re.sub(
        r"^[ \t]*-+ ?(?=\d{1,2}(?::\d{2}| ?[ap]|h))", " ", after, flags=re.IGNORECASE
    )
    rest = f"{text[:date_match.start()]} {after}"
    for zone in _NEGATIVE_ZONE.finditer(rest):
        before = rest[:zone.start()]
        time_match = None
        for candidate in _TIME_RE.finditer(before):
            if re.fullmatch(r"\s*(?:(?:Z|UTC|GMT)\s*)?", before[candidate.end():], re.IGNORECASE):
                time_match = candidate
        if time_match is None:
            if not re.fullmatch(_FILLER, before, re.IGNORECASE):
                return False
            continue
        if not _is_time_zone(before, time_match, zone):
            return False
    if re.search(r"- ?\d", _NEGATIVE_ZONE.sub("", rest)):
        return False
    return _ONE_TIME.fullmatch(rest) is not None


def _is_complete_date(text: str) -> bool:
    """Tell if the text has its own day, month and year: pandas fills in the missing ones."""
    try:
        return len({date_parser.parse(text, default=default) for default in (datetime(2001, 1, 1), datetime(2004, 2, 2))}) == 1
    except (ValueError, OverflowError):
        return False


def _read_dates(text: pd.Series, *, day_first: bool) -> pd.Series:
    # dateutil reads 'UTC+02:00' as two hours behind UTC: leave only the offset.
    text = text.str.replace(r"(?:UTC|GMT) ?(?=[+-]\d)", "", case=False, regex=True)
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
    stated, format_read = _stated_day_first(date_format)
    values = pd.Series(series.dropna().unique(), dtype=object)
    if values.empty:
        raise ValidationError(f"Column '{series.name}' has no values to convert to dates.")
    # Numbers can be codes or amounts: only text, dates and columns of YYYYMMDD numbers are read.
    compact = pd.api.types.is_numeric_dtype(series.dtype) and all(
        10_000_000 <= value <= 99_999_999 and value == int(value) for value in values
    )
    text = values.map(
        lambda value: str(int(value)) if compact
        else value.isoformat() if isinstance(value, date)
        else " ".join(value.split()) if isinstance(value, str)  # also no-break spaces
        else ""
    ).astype(str)

    year_first = text.str.contains(_YEAR_FIRST_DATE)
    day_month = text.mask(year_first).str.extract(_DAY_MONTH_YEAR).astype(float)
    needs_order = day_month[0].notna()
    # An unknown format only matters if there is an order to choose: it must not put the day after the year,
    # and a date such as 2026-03-04 with different month and day needs a format that names its fields.
    numbers = text.str.extract(_YEAR_FIRST_NUMBERS).astype(float)
    month, day = numbers[0].fillna(numbers[2]), numbers[1].fillna(numbers[3])
    format_text = str(date_format)
    if not format_read:
        if len(format_text) > _MAX_DATE_FORMAT_CHARS:
            raise ValidationError("The date format must be DD/MM/YYYY or MM/DD/YYYY.")
        if (
            needs_order.any()
            or _YEAR_DAY_FORMAT.search(format_text)
            or (month.notna() & month.ne(day)).any() and not _DATE_FORMAT_HINT.search(format_text)
        ):
            raise ValidationError("The date format must be DD/MM/YYYY or MM/DD/YYYY.")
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

    # Values that only differ in their digits have the same parts, but their offsets may differ.
    rejected = ~text.map(lambda example: _is_complete_date(example) and _has_one_time(example)).astype(bool)
    has_year = pd.Series([str(day.year) in value for day, value in zip(dates, text, strict=True)])
    unread = values[dates.isna() | rejected | ~has_year]
    if len(unread):
        examples = unread
        if pd.api.types.is_numeric_dtype(series.dtype) and not compact:
            invalid = unread[
                ~unread.map(lambda value: 10_000_000 <= value <= 99_999_999 and value == int(value))
            ]
            if len(invalid):
                examples = invalid
        raise unreadable(f" (for example '{str(examples.iloc[0])[:40]}')")

    ambiguous = not (day_first or month_first) and day_month[0].ne(day_month[1])[needs_order].any()
    if day_first and month_first:
        problem = "mixes day/month and month/day dates" if stated is None else f"has dates that are not {date_format}"
        raise ValidationError(f"Column '{series.name}' {problem}.")
    if ambiguous:
        raise ValidationError(
            f"Column '{series.name}' has an ambiguous day/month order. "
            "Say how its dates are written: DD/MM/YYYY or MM/DD/YYYY."
        )
    if dates.dt.tz is not None:
        dates = dates.dt.tz_convert("UTC")  # SQLite keeps the clock time and drops the offset
    return series.map(dates.set_axis(pd.Index(values, dtype=object)))


def _sqlite_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Represent durations as integers, leaving their gaps as NULL instead of pandas' sentinel."""
    # A duration column with text in it has the object dtype, and SQLite cannot insert its durations as they are.
    durations = [
        column for column in df.columns
        if pd.api.types.is_timedelta64_dtype(df[column].dtype)
        or (df[column].dtype == object and any(isinstance(value, timedelta) for value in df[column]))
    ]
    if not durations:
        return df
    df = df.copy()
    for column in durations:
        values = df[column].astype(object)
        is_duration = values.map(lambda value: isinstance(value, timedelta))
        values[is_duration] = pd.to_timedelta(values[is_duration]).astype("int64").astype(object)
        df[column] = values.where(values.notna(), None)
    return df


def _stored_cells(series: pd.Series) -> list[tuple]:
    """Return each cell as SQLite keeps it once the source is active, with its type."""
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            _sqlite_frame(series.to_frame("cell")).to_sql("cells", conn, index=False)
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
        if value.tzinfo is not None:
            value = value.tz_convert(series.dt.tz)
    elif series.isna().all():
        pass  # pandas calls it a numeric column, but there is no type to keep
    elif pd.api.types.infer_dtype(series) == "boolean":
        if isinstance(value, str):
            value = {"true": True, "false": False}.get(value.strip().lower())
        if not isinstance(value, bool):
            raise ValidationError(f"Column '{series.name}' requires true or false as its fill value.")
    elif pd.api.types.is_numeric_dtype(series.dtype):
        try:
            if isinstance(value, bool):
                raise ValueError("Expected a number.")
            value = pd.to_numeric(value)
            if not math.isfinite(value):
                raise ValueError("Expected a finite number.")
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValidationError(f"Column '{series.name}' requires a numeric fill value.") from exc
    elif isinstance(series.dtype, pd.StringDtype):
        value = str(value)

    incompatible = f"The fill value is incompatible with the existing values of column '{series.name}'."
    try:
        if series.isna().all():
            filled = pd.Series(value, index=series.index, name=series.name)
            _stored_cells(filled)  # SQLite has no integer beyond 64 bits
            return filled
        filled = series.fillna(value)
        if series.dtype == object:
            filled = filled.astype(object)  # pandas 2 turns True/False with gaps into bool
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
    preview_rows = _preview_frame(df, 10).to_dict(orient="records")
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
- {{"action": "fillna", "column": "<exact column name from the list>", "value": "<date as written>", "format": "<DD/MM/YYYY or MM/DD/YYYY>"}}
- {{"action": "unsupported", "reason": "<brief explanation in the same language as the instruction>"}}

Add "format" to convert_date or fillna only when the instruction says how the dates are written now.
Never guess it, and never use it for the format the user wants to get.

JSON:"""

    raw = get_llm().invoke(llm_prompt)
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError
    action = _extract_json_object(raw, "action")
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
        # It can be removed while this waits: its copy must not come back.
        if get_session(session_id) is not session:
            raise ValidationError(f"Session '{session_id}' not found.")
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
                _sqlite_frame(df).to_sql(table_name, conn, if_exists="replace", index=False)
        finally:
            engine.dispose()

        session["db_path"] = str(tmp_path)
        session["tables"] = [table_name]
        session["persisted_df"] = df

    return db_url


def _upload_engine(db_path: str):
    """A read-only engine over the temporary copy of an upload."""
    from app.agent import SourceUnavailableError
    from app.database import _make_readonly_engine

    def connect() -> sqlite3.Connection:
        # mode=rw never creates the file: a question still running must not bring back a removed copy.
        try:
            return sqlite3.connect(f"{Path(db_path).as_uri()}?mode=rw", uri=True, check_same_thread=False)
        except sqlite3.OperationalError as exc:
            if Path(db_path).exists():
                raise
            raise SourceUnavailableError("This data source is no longer available. Upload it again.") from exc

    # No pool: a connection left open would stop Windows from deleting the file.
    return _make_readonly_engine(f"sqlite:///{db_path}", poolclass=NullPool, creator=connect)


def get_engine_for_session(session_id: str):
    """Return a SQLAlchemy engine for the given session (CSV or SQLite)."""
    session = get_session(session_id)
    if session is None:
        return None

    if session["source_type"] in ("csv", "xlsx"):
        try:
            db_url = persist_csv_session(session_id)
        except ValidationError:
            if get_session(session_id) is None:  # removed while this waited to write the copy
                return None
            raise
        if db_url.startswith("sqlite:///"):
            db_path = db_url.replace("sqlite:///", "")
            return _upload_engine(db_path)
    elif session["source_type"] == "sqlite":
        db_path = session.get("db_path")
        if db_path:
            return _upload_engine(db_path)

    return None
