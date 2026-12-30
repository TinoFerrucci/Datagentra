"""Tests for data loader: CSV and SQLite upload, validation, correction."""
from __future__ import annotations

import io
import sqlite3
import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

from app.data_loader import (
    ValidationError,
    _detect_separator,
    apply_correction,
    drop_column,
    get_engine_for_session,
    get_session,
    load_csv,
    load_excel,
    load_sqlite,
    persist_csv_session,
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


def test_csv_semicolon_with_decimal_comma():
    """CSV exported by Excel in Spanish: ';' separator and decimal comma."""
    result = load_csv(b"nombre;precio\nA;1,50\nB;2,75\n", "spanish.csv")
    assert list(result["columns_info"]) == ["nombre", "precio"]
    assert result["columns_info"]["nombre"]["dtype"] == "VARCHAR"
    assert result["columns_info"]["precio"]["dtype"] == "FLOAT"
    assert result["preview_rows"] == [
        {"nombre": "A", "precio": 1.5},
        {"nombre": "B", "precio": 2.75},
    ]


def test_csv_semicolon_without_decimals():
    result = load_csv(b"nombre;precio\nA;10\nB;20\n", "spanish.csv")
    assert list(result["columns_info"]) == ["nombre", "precio"]
    assert result["columns_info"]["nombre"]["dtype"] == "VARCHAR"
    assert result["columns_info"]["precio"]["dtype"] == "INT"
    assert result["preview_rows"] == [
        {"nombre": "A", "precio": 10},
        {"nombre": "B", "precio": 20},
    ]


def test_csv_semicolon_with_thousands_separator():
    result = load_csv(b"nombre;precio\nA;1.234,56\nB;7,5\n", "spanish.csv")
    assert result["preview_rows"] == [
        {"nombre": "A", "precio": 1234.56},
        {"nombre": "B", "precio": 7.5},
    ]


def test_csv_semicolon_keeps_dot_decimals():
    """A value like '1.5' is not converted into 15."""
    result = load_csv(b"nombre;precio\nA;1.5\nB;2.5\n", "spanish.csv")
    assert result["columns_info"]["precio"]["dtype"] == "FLOAT"
    assert result["preview_rows"] == [
        {"nombre": "A", "precio": 1.5},
        {"nombre": "B", "precio": 2.5},
    ]


def test_csv_blank_lines_are_ignored():
    result = load_csv(b"\na;b\n\n1;2\n\n3;4\n", "blank.csv")
    assert result["preview_rows"] == [{"a": 1, "b": 2}, {"a": 3, "b": 4}]


def test_csv_cp1252_with_accents():
    content = "nombre;precio\nCaña;1,50\nCafé;2,75\n".encode("cp1252")
    result = load_csv(content, "spanish.csv")
    assert list(result["columns_info"]) == ["nombre", "precio"]
    assert result["columns_info"]["nombre"]["dtype"] == "VARCHAR"
    assert result["columns_info"]["precio"]["dtype"] == "FLOAT"
    assert result["preview_rows"] == [
        {"nombre": "Caña", "precio": 1.5},
        {"nombre": "Café", "precio": 2.75},
    ]


def test_csv_utf8_with_bom():
    content = b"\xef\xbb\xbf" + b"a;b\n1;2\n"
    result = load_csv(content, "bom.csv")
    assert list(result["columns_info"]) == ["a", "b"]
    assert result["preview_rows"] == [{"a": 1, "b": 2}]


def test_csv_comma_keeps_quoted_semicolon():
    """Comma-separated files read as before, even with ';' inside quoted fields."""
    result = load_csv(b'a,b\n"x;y",z\n', "comma.csv")
    assert list(result["columns_info"]) == ["a", "b"]
    assert result["preview_rows"] == [{"a": "x;y", "b": "z"}]


def test_csv_single_column():
    result = load_csv(b"campo\nx\ny\n", "single.csv")
    assert list(result["columns_info"]) == ["campo"]
    assert result["preview_rows"] == [{"campo": "x"}, {"campo": "y"}]


@pytest.mark.parametrize(
    "content",
    ["a,b\n1,2,3\n", "a,b\n1,2\n3,4,5\n", "a,b\n1,2,\n3,4,5\n", "precio\n1,50\n", '""\na,b\nc,d\n'],
)
def test_csv_row_with_extra_fields_is_rejected(content):
    with pytest.raises(ValidationError, match="fields"):
        load_csv(content.encode(), "ragged.csv")


def test_csv_short_row_and_trailing_comma_are_accepted():
    result = load_csv(b"a,b\n1,2,\n3\n", "short.csv")
    assert result["preview_rows"] == [{"a": 1, "b": 2.0}, {"a": 3, "b": ""}]


@pytest.mark.parametrize("header", ['"a;b",c', 'c,"a;b"', '"x""y;z",c'])
def test_csv_quoted_semicolon_in_header_keeps_comma(header):
    result = load_csv(f"{header}\n1,2\n".encode(), "comma.csv")
    assert len(result["columns_info"]) == 2


def test_csv_stray_quote_in_header_keeps_semicolon():
    result = load_csv(b'size 5";price\n"a";2\n', "inches.csv")
    assert list(result["columns_info"]) == ['size 5"', "price"]


def test_csv_unclosed_quote_does_not_exhaust_memory():
    content = b'"' + b"a;b\n" * 500_000
    tracemalloc.start()
    try:
        with pytest.raises(ValidationError):
            load_csv(content, "quote.csv")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 20 * len(content)


def test_csv_tab_separated():
    result = load_csv(b"a\tb\nx\t2\n", "tab.csv")
    assert result["preview_rows"] == [{"a": "x", "b": 2}]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("\t\na,b\n1,2\n", {"a": 1, "b": 2}),
        ('status;"not,available"\n1,2\n', {'status;"not': 1, 'available"': 2}),
        ("ciudad;regi\u00f3n\tprecio\nA\t10\n", {"ciudad;regi\u00f3n": "A", "precio": 10}),
        ('name;"price, EUR"\nA;1,50\n', {"name": "A", "price, EUR": 1.5}),
        ('name; "price, EUR"\nA;10\n', {"name": "A", ' "price, EUR"': 10}),
        ("\tfirst\tsecond\nA\tB\tC\n", {"Unnamed: 0": "A", "first": "B", "second": "C"}),
    ],
)
def test_csv_separator_preserves_columns_and_values(content, expected):
    result = load_csv(content.encode(), "separators.csv")
    assert list(result["columns_info"]) == list(expected)
    assert result["preview_rows"] == [expected]
    assert get_session(result["session_id"])["df"].to_dict("records") == [expected]


@pytest.mark.parametrize(
    ("content", "separator", "expected", "types"),
    [
        (
            'nombre;"precio, EUR"\nA;1,50;\nB;2,75\n',
            None,
            [{"nombre": "A", "precio, EUR": 1.5}, {"nombre": "B", "precio, EUR": 2.75}],
            {"nombre": "VARCHAR", "precio, EUR": "FLOAT"},
        ),
        (
            "\t\nA\t10\nB\t20\n",
            "tab",
            [{"Unnamed: 0": "A", "Unnamed: 1": 10}, {"Unnamed: 0": "B", "Unnamed: 1": 20}],
            {"Unnamed: 0": "VARCHAR", "Unnamed: 1": "INT"},
        ),
    ],
)
def test_csv_separator_preserves_empty_fields(content, separator, expected, types):
    result = load_csv(content.encode(), "empty_fields.csv", separator=separator)
    columns = result["columns_info"]
    assert list(columns) == list(types)
    assert {name: info["dtype"] for name, info in columns.items()} == types
    assert result["preview_rows"] == expected
    assert get_session(result["session_id"])["df"].to_dict("records") == expected


def test_csv_ambiguous_header_preserves_short_first_row():
    content = 'nombre;"precio, EUR"\nP\u00e9rez, Ana\nB;2,75\n'
    result = load_csv(content.encode(), "short.csv")
    df = get_session(result["session_id"])["df"]
    expected = [
        {"nombre": "P\u00e9rez, Ana", "precio, EUR": ""},
        {"nombre": "B", "precio, EUR": 2.75},
    ]
    assert result["preview_rows"] == expected
    assert df.fillna("").to_dict("records") == expected


@pytest.mark.parametrize(
    "content",
    [
        b"a,b;c\n1,2;3\n4,5;6\n", b"a,b;c\n1,2\n3;4\n", b"a,b;c\n3;4\n1,2\n",
        b"name,city\tregion\nAna,Paris\tNorth\nBob,NY,EXTRA\tEast\n",
        b"name,city,region;area\nLyon,South;France\nParis,North;France\n",
        # A space after both separators does not tell which one belongs to the names.
        b"id; nombre; precio, EUR\n1; Tornillo, M4; 10\n2; Tuerca, M4\n",
        b"id, nombre; alias, ciudad\n1, Ana; Anita, Madrid\n2, Roberto; Beto\n",
        b"id; nombre; precio, EUR\n1; Tornillo, M4; 10\nTuerca, M4\n",
        # The rival has a short row of its own.
        b"id; nombre; precio,EUR\n1; Tornillo,M4; 10\n2; Tuerca,M4\n",
        # One short row without the rival separator is all that favours the comma.
        b"id; nombre; precio,EUR\n1; Tornillo,M4; 10\nTuerca,M4\n",
        b"producto; precio,EUR\nTornillo,M4; 10\nTuerca,M5\n",
        # More short rows do not help a winner with fewer columns than the rival.
        b"id; nombre; precio,EUR\n1; Tornillo,M4; 10\nTuerca,M4\nArandela,M5\n",
        b"id, tag;code, qty\n1, a;b, 5\n2, c;d\n",
        # Nothing in the header tells the names apart from the separator.
        b"producto;precio,EUR\nTornillo,M4;10\nTuerca;20\n",
        # The semicolon explains one row completely and the others in part: the comma cannot discard it.
        b"ref; medidas,alto,ancho; precio\nA1; 10,20,30; 5\nA2; 11,21,31\nA3; 12,22,32\n",
        # A comma first in the header does not make one short row enough.
        "producto,código; precio\nTornillo,M4; 10\nTuerca,M5\n".encode(),
        b"id, notes\tstatus\n1,note\topen\n2,other\tclosed,extra\n",
        # Row numbers do not count when the semicolon reading shows decimal commas.
        b"largo,cm; precio\n1,5; 10\n2,5\n",
        # A wider header is not discarded when it splits every row, or for a winner other than the semicolon.
        b"producto; precio,EUR; stock\nA; 10,50\nB; 20,50\n",
        "nombre, notas, precio;EUR\nAna, liquidación; 10\nLuis, oferta; 20\n".encode(),
        b"codigo, producto\tvariante, precio\nA, Tornillo\tM4\nB, Tuerca\tM5, 10, EUR\n",
        b"codigo, producto;variante, precio\nA, Tornillo;M4\nB, Tuerca;M5, 10, EUR\n",
    ],
)
def test_csv_rejects_competing_separators_instead_of_guessing(content):
    with pytest.raises(ValidationError, match=r"Ambiguous CSV separator.*separator=comma.*semicolon"):
        load_csv(content, "data.csv")


@pytest.mark.parametrize("filename", ["data.csv", "data.tsv"])
@pytest.mark.parametrize(
    "content",
    [
        b"\t\nA\nB\n",
        b" \t \ncity\tprice\nA\t10\n",
        b"\t\nLast, First\nAlice\nBob\n",
        b"\t\ncity\tcolor\nParis\tred\nLyon\tblue\n",
        b"\t\nA\tred\nB\nC\tblue\n",
        b"\t\nA\tred\nB\tblue\n",
    ],
)
def test_csv_rejects_an_ambiguous_tab_header_regardless_of_filename(content, filename):
    with pytest.raises(ValidationError, match=r"Ambiguous.*separator=tab.*skip_blank_header=true"):
        load_csv(content, filename)


@pytest.mark.parametrize(
    ("content", "row"),
    [
        (b'nombre;"precio, EUR"\nA;1,50;EXTRA\nB;2,75\n', 2),
        (b'nombre;"precio, EUR"\nA;texto, libre;EXTRA\n', 2),
        (b"\n\nnombre;precio\nA;10;valor\n", 4),
        (b'\r\n"product\nname";price\r\nA;10;extra\r\n', 4),
    ],
)
def test_csv_reports_extra_fields_without_changing_separator_or_row_number(content, row):
    with pytest.raises(ValidationError, match=rf"CSV row {row} has 3 fields but the header has 2"):
        load_csv(content, "extra.csv")


@pytest.mark.parametrize(
    ("content", "columns", "expected"),
    [
        (b"\t\nA\nB\n", ["Unnamed: 0", "Unnamed: 1"], [["A", ""], ["B", ""]]),
        (b" \t \nA\t10\n", [" ", " .1"], [["A", 10]]),
    ],
)
def test_tsv_preserves_whitespace_header(content, columns, expected):
    result = load_csv(content, "blank-header.csv", separator="tab")
    df = get_session(result["session_id"])["df"]
    assert list(df.columns) == columns
    assert df.fillna("").values.tolist() == expected
    assert result["preview_rows"] == [dict(zip(columns, row, strict=True)) for row in expected]


def test_csv_tab_only_file_preserves_unnamed_columns():
    result = load_csv(b"\t\n", "datos.csv")
    df = get_session(result["session_id"])["df"]
    assert list(df.columns) == ["Unnamed: 0", "Unnamed: 1"]
    assert df.empty
    assert result["preview_rows"] == []


@pytest.mark.parametrize(
    ("content", "options", "expected"),
    [
        (
            b"city;region\tprice\nA\t10\nB;C\t20\n",
            {},
            [{"city;region": "A", "price": 10}, {"city;region": "B;C", "price": 20}],
        ),
        (b"\t\nname\nAlice\nBob\n", {"separator": "comma"}, [{"name": "Alice"}, {"name": "Bob"}]),
        (b" \t \ncity\tprice\nA\t10\n", {"separator": "tab", "skip_blank_header": True}, [{"city": "A", "price": 10}]),
    ],
)
def test_csv_preserves_named_header_and_rows(content, options, expected):
    result = load_csv(content, "named.csv", **options)
    assert list(result["columns_info"]) == list(expected[0])
    assert result["preview_rows"] == expected
    assert get_session(result["session_id"])["df"].to_dict("records") == expected


def test_tsv_extra_fields_after_ignored_prefix_report_original_row():
    with pytest.raises(ValidationError, match=r"CSV row 3 has 3 fields but the header has 2"):
        load_csv(b" \t \r\ncity\tprice\r\nA\t10\tEXTRA\r\n", "extra.csv", separator="tab", skip_blank_header=True)


def test_csv_large_blank_prefix_does_not_exhaust_memory():
    content = b"\n" * 250_000 + b"a,b\n1,2\n"
    tracemalloc.start()
    try:
        result = load_csv(content, "blank-prefix.csv")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result["preview_rows"] == [{"a": 1, "b": 2}]
    assert peak < 20 * len(content)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"cliente;precio, EUR\nA;1,50\nB;10\n", [
            {"cliente": "A", "precio, EUR": 1.5}, {"cliente": "B", "precio, EUR": 10.0},
        ]),
        (b'product;"price, currency" USD\nA;1,50\nB,2\n', [
            {'product;"price': "A;1", ' currency" USD': 50}, {'product;"price': "B", ' currency" USD': 2},
        ]),
        (b'label;"comment,price\nA,10\nB,20\nC;value,30"\nD\n', [
            {'label;"comment': "A", "price": "10"}, {'label;"comment': "B", "price": "20"},
            {'label;"comment': "C;value", "price": '30"'}, {'label;"comment': "D", "price": ""},
        ]),
        (b'tags;"label, en"\nalpha,ok\na;b,good\n', [
            {'tags;"label': "alpha", ' en"': "ok"}, {'tags;"label': "a;b", ' en"': "good"},
        ]),
        (b'tags;"label, en"\na;b;c,ok\n', [{'tags;"label': "a;b;c", ' en"': "ok"}]),
        (b'nombre;"precio, EUR\nneto, bruto\n' + b"nota\n" * 30 + b'fin"\nA;1,50\nB;2,75\n', [
            {"nombre": "A", "precio, EUR\nneto, bruto\n" + "nota\n" * 30 + "fin": 1.5},
            {"nombre": "B", "precio, EUR\nneto, bruto\n" + "nota\n" * 30 + "fin": 2.75},
        ]),
        (b' "nombre, alias";precio\nAna;1,50\nB;2,75\n', [
            {' "nombre, alias"': "Ana", "precio": 1.5}, {' "nombre, alias"': "B", "precio": 2.75},
        ]),
        (b'nombre;"precio, EUR" neto\nA;1,50\n', [{"nombre": "A", "precio, EUR neto": 1.5}]),
        (b"city;region;zone\tprice\nA;B\t10\nC\t20\n", [
            {"city;region;zone": "A;B", "price": 10}, {"city;region;zone": "C", "price": 20},
        ]),
        (b"city;region\tprice\nB;C;D\t20\nA\t10\n", [
            {"city;region": "B;C;D", "price": 20}, {"city;region": "A", "price": 10},
        ]),
        (b"city;region\tprice\n" + b"\n" * 40 + b"Madrid\nA\t10\n", [
            {"city;region": "Madrid", "price": ""}, {"city;region": "A", "price": 10.0},
        ]),
        (b" \t \ncity\tprice\nA\nB\t20\n", [
            {"city": "A", "price": ""}, {"city": "B", "price": 20.0},
        ]),
    ],
)
def test_csv_compares_row_widths_and_preserves_records(content, expected):
    result = load_csv(content, "data.csv")
    assert result["preview_rows"] == expected
    assert get_session(result["session_id"])["df"].fillna("").to_dict("records") == expected


@pytest.mark.parametrize("options", [{}, {"separator": "tab"}])
@pytest.mark.parametrize(
    ("prefix", "columns"),
    [(b" \t \n", [" ", " .1"]), (b" \t \n\t\n", ["Unnamed: 0", "Unnamed: 1"]),
     (b" \t \n\t\t\n", ["Unnamed: 0", "Unnamed: 1", "Unnamed: 2"])],
)
def test_tsv_keeps_last_blank_tab_header(prefix, columns, options):
    content = prefix + b"A\t10\nB\t20\n"
    if not options:
        with pytest.raises(ValidationError, match=r"Ambiguous CSV header.*separator=tab"):
            load_csv(content, "data.tsv")
    result = load_csv(content, "data.tsv", separator="tab")
    assert list(result["columns_info"]) == columns
    assert get_session(result["session_id"])["df"].fillna("").values.tolist() == [
        ["A", 10] + [""] * (len(columns) - 2), ["B", 20] + [""] * (len(columns) - 2),
    ]


def test_tsv_keeps_unnamed_header_with_text_values():
    result = load_csv(b"\t\nA\tred\nB\tblue\n", "data.csv", separator="tab")
    assert result["preview_rows"] == [
        {"Unnamed: 0": "A", "Unnamed: 1": "red"}, {"Unnamed: 0": "B", "Unnamed: 1": "blue"},
    ]


@pytest.mark.parametrize("tail", [b"", b"Bob,NY;East,EXTRA\n"])
def test_csv_does_not_let_a_separator_inside_a_short_value_win(tail):
    with pytest.raises(ValidationError, match="Ambiguous CSV separator"):
        load_csv(b"name,city;region\nAna,Paris;North\nLyon;South\n" + tail, "data.csv")


def test_csv_unclosed_quote_in_rival_dialect_cannot_swallow_data():
    result = load_csv(b'a;"b,c\n1,2\n3,4', "data.csv")
    assert result["preview_rows"] == [{'a;"b': 1, "c": 2}, {'a;"b': 3, "c": 4}]


def test_csv_long_multiline_header_requires_an_explicit_separator():
    label = "precio, EUR\n" + "x" * 262_144
    content = f'nombre;"{label}"\nA;10\n'.encode()
    with pytest.raises(ValidationError, match=r"Ambiguous CSV separator.*sampling limit"):
        load_csv(content, "data.csv")
    result = load_csv(content, "data.csv", separator="semicolon")
    assert result["preview_rows"] == [{"nombre": "A", label: 10}]


def test_csv_rival_dialect_cannot_buffer_the_whole_file_during_detection():
    text = 'a;"b,c\n' + "1,2\n" * 250_000
    with io.StringIO(text, newline="") as stream:
        tracemalloc.start()
        try:
            assert _detect_separator(text, stream, 0) == (",", True)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert peak < 2 * len(text)


def test_csv_decimal_comma_with_unicode_digits():
    content = "nombre;precio\nA;1,50\nB;\u0661,\u0665\n"
    result = load_csv(content.encode(), "unicode_digits.csv")
    expected = [{"nombre": "A", "precio": 1.5}, {"nombre": "B", "precio": 1.5}]
    assert result["preview_rows"] == expected
    assert result["columns_info"]["precio"]["dtype"] == "FLOAT"
    assert get_session(result["session_id"])["df"].to_dict("records") == expected


def test_csv_decimal_comma_with_empty_cell():
    result = load_csv(b"nombre;precio\nA;1,50\nB;\nC;-2,75\n", "gaps.csv")
    assert result["columns_info"]["precio"]["dtype"] == "FLOAT"
    assert [row["precio"] for row in result["preview_rows"]] == [1.5, "", -2.75]


def test_csv_dot_decimal_cell_in_a_decimal_comma_column():
    result = load_csv(b"nombre;precio\nA;1.234,56\nB;1.5\n", "mixed.csv")
    assert [row["precio"] for row in result["preview_rows"]] == [1234.56, 1.5]


def test_csv_exponent_in_a_decimal_comma_column():
    content = b"nombre;precio\nA;1.234,56\nB;1,25E+08\nC;-2,5e-3\nD;1.250E+02\n"
    result = load_csv(content, "exponent.csv")
    assert result["columns_info"]["precio"]["dtype"] == "FLOAT"
    assert [row["precio"] for row in result["preview_rows"]] == [1234.56, 125_000_000, -0.0025, 125]


def test_csv_blank_cell_does_not_stop_the_decimal_comma():
    result = load_csv(b"nombre;precio\nA;1,50\nB; \nC;2,75\n", "blank_cell.csv")
    assert [row["precio"] for row in result["preview_rows"]] == [1.5, "", 2.75]


def test_csv_decimal_comma_of_one_column_leaves_the_others():
    result = load_csv(b"ratio;precio\n1.234;1,50\n2.500;2,75\n", "ratios.csv")
    assert [row["ratio"] for row in result["preview_rows"]] == [1.234, 2.5]
    assert [row["precio"] for row in result["preview_rows"]] == [1.5, 2.75]


def test_csv_decimal_comma_column_with_text_stays_text():
    result = load_csv(b"nombre;precio\nA;1,50\nB;pendiente\n", "text.csv")
    assert [row["precio"] for row in result["preview_rows"]] == ["1,50", "pendiente"]


def test_csv_dot_decimals_stay_without_any_decimal_comma():
    result = load_csv(b"ratio;n\n1.234;1\n", "dots.csv")
    assert result["preview_rows"] == [{"ratio": 1.234, "n": 1}]


def test_csv_long_field():
    result = load_csv(b'a,b\n"' + b"x" * 200_000 + b'",2\n', "long.csv")
    assert result["preview_rows"][0]["b"] == 2


def test_csv_cr_line_endings():
    result = load_csv(b"a;b\r1;2\r", "mac.csv")
    assert result["preview_rows"] == [{"a": 1, "b": 2}]


def test_csv_utf16_is_rejected():
    with pytest.raises(ValidationError, match="UTF-8"):
        load_csv("a;b\n1;2\n".encode("utf-16"), "unicode.csv")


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


@pytest.mark.parametrize("template", ["{}", "Here's the rename.\n```javascript\n{}\n```\nRename complete."])
def test_correction_rename_column(template):
    session_id = _make_rename_session()
    llm = _mock_llm(template.format('{"action": "rename", "old_name": "col1", "new_name": "revenue"}'))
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
# Editable file sources
# ---------------------------------------------------------------------------

@pytest.fixture
def read_edited_table(tmp_path, monkeypatch):
    monkeypatch.setattr("app.data_loader.gettempdir", lambda: str(tmp_path))

    def read(session_id):
        url = persist_csv_session(session_id)
        with closing(sqlite3.connect(url.removeprefix("sqlite:///"))) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute('SELECT * FROM "editable"')]

    return read


@pytest.mark.parametrize("new_name", ["a", "A"])
@pytest.mark.parametrize("correction", [False, True], ids=["direct", "correction"])
def test_rename_collision_preserves_the_original_data(read_edited_table, correction, new_name):
    upload = load_csv(b"a,b\n1,2\n", "editable.csv")
    session_id = upload["session_id"]
    llm = _mock_llm(f'{{"action": "rename", "old_name": "B", "new_name": "{new_name}"}}')

    with patch("app.llm_provider._llm_instance", llm):
        with pytest.raises(ValidationError, match="already exists"):
            if correction:
                apply_correction(session_id, "Rename b")
            else:
                rename_column(session_id, "b", new_name)

    assert read_edited_table(session_id) == upload["preview_rows"] == [{"a": 1, "b": 2}]


def test_rename_collision_returns_422_with_a_reason(test_app, read_edited_table):
    upload = load_csv(b"a,b\n1,2\n", "editable.csv")
    session_id = upload["session_id"]

    response = test_app.post("/api/upload/rename-column", json={
        "session_id": session_id, "old_name": "b", "new_name": "A",
    })

    assert response.status_code == 422
    assert "already exists" in response.json()["detail"]
    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


def test_rename_allows_case_changes_and_distinct_non_ascii_names(read_edited_table):
    upload = load_csv("id,É,b\n1,2,3\n".encode(), "editable.csv")
    session_id = upload["session_id"]
    rename_column(session_id, "id", "ID")
    rename_column(session_id, "b", "é")

    assert read_edited_table(session_id) == [{"ID": 1, "É": 2, "é": 3}]


def test_correction_prefers_the_exact_non_ascii_name(read_edited_table):
    session_id = load_csv("É,é\n1,2\n".encode(), "editable.csv")["session_id"]
    llm = _mock_llm('{"action": "rename", "old_name": "é", "new_name": "other"}')

    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Rename é to other")

    assert read_edited_table(session_id) == [{"É": 1, "other": 2}]


@pytest.mark.parametrize("source_type", ["csv", "xlsx"])
def test_upload_disambiguates_colliding_headers_without_taking_a_suffix(read_edited_table, source_type):
    if source_type == "csv":
        upload = load_csv("ID,id,ID.1,É,é\n1,2,3,4,5\n".encode(), "editable.csv")
    else:
        workbook = io.BytesIO()
        pd.DataFrame([[1, 2, 3, 4, 5]], columns=["ID", "id", "ID.1", "É", "é"]).to_excel(workbook, index=False)
        upload = load_excel(workbook.getvalue(), "editable.xlsx")
    assert list(upload["columns_info"]) == ["ID", "id.2", "ID.1", "É", "é"]
    assert read_edited_table(upload["session_id"]) == [{"ID": 1, "id.2": 2, "ID.1": 3, "É": 4, "é": 5}]


@pytest.mark.parametrize("operation", ["rename", "drop", "correction"])
def test_excel_headers_are_text_and_editable(read_edited_table, operation):
    workbook = io.BytesIO()
    pd.DataFrame([[1, 2]], columns=[2023, 2024]).to_excel(workbook, index=False)
    upload = load_excel(workbook.getvalue(), "editable.xlsx")
    session_id = upload["session_id"]
    assert list(upload["columns_info"]) == ["2023", "2024"]

    expected = {"2024": 2}
    if operation == "rename":
        result = rename_column(session_id, "2023", "prior")
        expected["prior"] = 1
    elif operation == "drop":
        result = drop_column(session_id, "2023")
    else:
        llm = _mock_llm(
            '<think>Consider {"action": "drop"}.</think>\n'
            'Here is the correction:\n```json\n'
            '{"action": "rename", "old_name": "2023", "new_name": "prior"}\n```\n'
            'This preserves the data.'
        )
        with patch("app.llm_provider._llm_instance", llm):
            result = apply_correction(session_id, "Rename 2023 to prior")
        expected["prior"] = 1

    assert result["preview_rows"] == read_edited_table(session_id) == [expected]


@pytest.mark.parametrize("response", [
    '{"action": "drop", "column": "b"}\n```python\ndf = df.drop(columns="b")\n```',
    '```python\ndf = df.drop(columns="b")\n```\n{"action": "drop", "column": "b"}',
    'Please drop b:\n```text\nnot json\n```\n{"action": "drop", "column": "b"}\nDone.',
    'Result:\n```python\nconfig = {"action": "rename", "old_name": "a", "new_name": "x"}\n```\n{"action": "drop", "column": "b"}',
    'Result: {"action": "drop", "column": "b"}\n```\ndf = df.drop(columns="b")\n```\nDone.',
])
def test_correction_accepts_loose_json_with_a_non_json_code_block(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm(response)

    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "Drop b")

    assert result["preview_rows"] == read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("response", [
    '```{"action": "drop", "column": "b"}\n```',
    '```json {"action": "drop", "column": "b"}\n```',
    '```json {\n"action": "drop", "column": "b"\n}\n```',
    '```json{"action": "drop", "column": "b"}```',
    '```Result: {"action": "drop", "column": "b"}```',
    '```Result (drop b): {"action": "drop", "column": "b"}```',
    '```// drop b\n{"action": "drop", "column": "b"}```',
    '```\njson\n{"action": "drop", "column": "b"}\n```',
    '```json\n// drop b\n\n{"action": "drop", "column": "b"}\n```',
    '```json\r\n# drop b\r\n{"action": "drop", "column": "b"}\r\n```',
    '```json title="action"\n{"action": "drop", "column": "b"}\n```',
    '```\nResult: {"action": "drop", "column": "b"}\n```',
    '```\r\n\r\nResult:\r\n{"action": "drop", "column": "b"}\r\n```',
    '```json\nResult: {"action": "drop", "column": "b"}\n```',
])
def test_correction_accepts_json_in_block_with_opening_line_or_text(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm(response)

    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "Drop b")

    assert result["preview_rows"] == read_edited_table(session_id) == [{"a": 1}]


def test_correction_prefers_loose_json_over_json_inside_code(read_edited_table):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm(
        '{"action": "drop", "column": "b"}\n'
        '```bash\necho \'{"action": "drop", "column": "a"}\'\n```'
    )

    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "Drop b")

    assert result["preview_rows"] == read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("response", [
    '```python\nconfig = {"action": "drop", "column": "b"}\n```',
    '```json\nconfig = {"action": "drop", "column": "b"}\n```',
    '```python\nprint({"action": "drop", "column": "b"})\n```',
    '```bash\ncurl -X POST http://host/api -d \'{"action":"drop","column":"b"}\'\n```',
    '```bash\necho \'{"action":"drop","column":"b"}\' > a.json\n```',
    '```js\nexport default {"action":"drop","column":"b"}\n```',
    '```text\nDo not apply this:\n{"action":"drop","column":"b"}\n```',
    '```Do not apply this: {"action":"drop","column":"b"}```',
    '```yaml\nexample: {"action":"drop","column":"b"}\n```',
    '```\nDo not apply this: {"action":"drop","column":"b"}\n```',
    '```\nbash {"action":"drop","column":"b"}\n```',
])
def test_correction_rejects_json_that_is_part_of_code_in_a_block(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm(response)

    with patch("app.llm_provider._llm_instance", llm):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


def test_correction_renames_to_a_numeric_name(read_edited_table):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm('{"action": "rename", "old_name": "a", "new_name": 2023}')

    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Rename a to 2023")

    assert read_edited_table(session_id) == [{"2023": 1, "b": 2}]


@pytest.mark.parametrize(("response", "expected"), [
    ('{"action": "rename", "old_name": 2023, "new_name": "prior"}', [{"prior": 1, "2024": 2}]),
    ('{"action": "drop", "column": 2023}', [{"2024": 2}]),
])
def test_correction_matches_numeric_column_names(read_edited_table, response, expected):
    session_id = load_csv(b"2023,2024\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm(response)

    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Adjust 2023")

    assert read_edited_table(session_id) == expected


@pytest.mark.parametrize("new_name", ["", "a\0b"])
def test_rename_to_an_invalid_name_preserves_the_original_data(read_edited_table, new_name):
    session_id = load_csv(b"a\n1\n", "editable.csv")["session_id"]

    with pytest.raises(ValidationError, match="Choose a non-empty column name"):
        rename_column(session_id, "a", new_name)

    assert read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("correction", [False, True], ids=["direct", "correction"])
def test_drop_last_column_preserves_the_original_data(read_edited_table, correction):
    session_id = load_csv(b"a\n1\n", "editable.csv")["session_id"]
    llm = _mock_llm('{"action": "drop", "column": "a"}')

    with patch("app.llm_provider._llm_instance", llm):
        with pytest.raises(ValidationError, match="last column"):
            if correction:
                apply_correction(session_id, "Drop a")
            else:
                drop_column(session_id, "a")

    assert read_edited_table(session_id) == [{"a": 1}]


def test_failed_preview_preserves_the_original_data(read_edited_table):
    upload = load_csv(b"a,b\n1,2\n", "editable.csv")
    session_id = upload["session_id"]
    with patch.object(pd.DataFrame, "to_dict", side_effect=ValueError("preview failed")):
        with pytest.raises(ValueError, match="preview failed"):
            rename_column(session_id, "b", "c")

    session = get_session(session_id)
    assert list(session["columns_info"]) == ["a", "b"]
    assert session["preview_rows"] == read_edited_table(session_id) == [{"a": 1, "b": 2}]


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


@pytest.mark.parametrize(
    ("content", "columns", "rows"),
    [
        ("nombre;ciudad, país;precio\nAna;París;10\nBob;Lyon, Francia;20\n", ["nombre", "ciudad, país", "precio"], 2),
        ("producto;precio, EUR\nTornillo, M4;10\nTuerca;20\n", ["producto", "precio, EUR"], 2),
        ("id,notes; comments\n1,ok\n2,late; call back\n3,fine\n", ["id", "notes; comments"], 3),
        # The rival has rows with extra fields, or explains one only in part.
        ("producto;precio, EUR\nTornillo, M4, zinc;10\nTuerca;20\n", ["producto", "precio, EUR"], 2),
        ("id,notes; comments\n1,ok\n2,late; call; back\n3,fine\n", ["id", "notes; comments"], 3),
        (
            "id;nombre, apellido, alias;precio\n1;Ana;10\n2;Pérez, Juan;20\n3;Eva;30\n",
            ["id", "nombre, apellido, alias", "precio"], 3,
        ),
        (
            "id,name; surname; alias,price\n1,Ana,10\n2,Perez; Juan,20\n3,Eva,30\n",
            ["id", "name; surname; alias", "price"], 3,
        ),
        # The rival is wider than the real header, but explains no row completely.
        (
            "id;nombre, apellido, alias, apodo;precio\n1;Ana;10\n2;Pérez, Juan;20\n3;Eva;30\n",
            ["id", "nombre, apellido, alias, apodo", "precio"], 3,
        ),
        ("producto;precio, EUR, IVA\nTornillo, M4, zinc, inox;10\nTuerca;20\n", ["producto", "precio, EUR, IVA"], 2),
        # The first name is plain, so the comma after it needs only one row of advantage.
        ("id,notes; comments\n1,ok\n2,late; call back\n", ["id", "notes; comments"], 2),
        ("id,description; details\n1,a; b\n2,c; d\n3,plain\n", ["id", "description; details"], 3),
    ],
)
def test_csv_prefers_the_separator_that_explains_more_rows(content, columns, rows):
    result = load_csv(content.encode(), "data.csv")
    assert list(result["columns_info"]) == columns
    assert len(result["preview_rows"]) == rows


@pytest.mark.parametrize(
    "content",
    [
        b"\t\t\ncountry\t2023\t2024\nSpain\t10\t11\nPeru\t12\t13\n",
        b"\t\nname\t2024\nAna\t5\n",
        b"\t\t\ncountry\t1\t2\nSpain\t10\t11\nPeru\t12\t13\n",
        b"\t\nname\t1\nAna\t5\n",
        # A shorter second row must not make the numeric names skip the question.
        b"\t\t\ncountry\t1\t2\nSpain\t10\nPeru\t12\t13\n",
        # Thousands separators are numbers too.
        b"\t\t\nA\t1.234,50\t2.000,00\nB\nC\t1\t2\n",
        b"\t\t\nA\t1,234.50\t2,000.00\nB\nC\t1\t2\n",
    ],
)
def test_csv_numbers_after_a_blank_tab_line_are_ambiguous(content):
    with pytest.raises(ValidationError, match=r"Ambiguous CSV header.*skip_blank_header=true"):
        load_csv(content, "years.csv")


def test_csv_quoted_empty_header_is_not_a_blank_line():
    result = load_csv(b'""\na;b\nc;d\n', "data.csv")
    assert result["preview_rows"] == [{"Unnamed: 0": "a;b"}, {"Unnamed: 0": "c;d"}]


def test_tsv_keeps_a_wider_blank_header_above_a_blank_row():
    result = load_csv(b"\t\t\n\t\nA\t10\t20\n", "data.tsv", separator="tab")
    df = get_session(result["session_id"])["df"]
    assert list(df.columns) == ["Unnamed: 0", "Unnamed: 1", "Unnamed: 2"]
    assert df.fillna("").values.tolist() == [["", "", ""], ["A", 10, 20]]


@pytest.mark.parametrize("data", [
    "A\t10\t\n",
    "A\t10\t\nB\t20\t30\n",
    "A\nB\t10\t20\n",
])
def test_tsv_blank_header_width_comes_from_all_sampled_rows(data):
    result = load_csv(f"\t\t\n\t\n{data}".encode(), "data.tsv", separator="tab")
    assert list(result["columns_info"]) == ["Unnamed: 0", "Unnamed: 1", "Unnamed: 2"]
