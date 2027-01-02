"""Tests for data loader: CSV and SQLite upload, validation, correction."""
from __future__ import annotations

import io
import json
import sqlite3
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import time as clock_time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from openpyxl import Workbook
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

from app.data_loader import (
    AmbiguousCsvError,
    ValidationError,
    _detect_separator,
    apply_correction,
    drop_column,
    get_engine_for_session,
    get_session,
    list_sessions,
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


def _load_after_asking(content, separator, **options):
    """A doubtful file loads nothing on its own; the chosen separator loads it."""
    before = list_sessions()
    with pytest.raises(AmbiguousCsvError):
        load_csv(content, "data.csv")
    assert list_sessions() == before
    return load_csv(content, "data.csv", separator=separator, **options)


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
    ["a,b\n1,2,3\n", "a,b\n1,2\n3,4,5\n", "a,b\n1,2,\n3,4,5\n"],
)
def test_csv_row_with_extra_fields_is_rejected(content):
    with pytest.raises(ValidationError, match="fields"):
        _load_after_asking(content.encode(), "comma")


@pytest.mark.parametrize("content", [b"precio\n1,50\n", b'""\na,b\nc,d\n'])
def test_csv_explicit_comma_still_rejects_extra_fields_in_a_single_column(content):
    with pytest.raises(ValidationError, match="fields"):
        load_csv(content, "data.csv", separator="comma")


def test_csv_short_row_and_trailing_comma_are_accepted():
    result = _load_after_asking(b"a,b\n1,2,\n3\n", "comma")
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
    ("content", "separator", "expected"),
    [
        ("\t\na,b\n1,2\n", None, {"a": 1, "b": 2}),
        ('status;"not,available"\n1,2\n', None, {'status;"not': 1, 'available"': 2}),
        ("ciudad;regi\u00f3n\tprecio\nA\t10\n", None, {"ciudad;regi\u00f3n": "A", "precio": 10}),
        ('name;"price, EUR"\nA;1,50\n', "semicolon", {"name": "A", "price, EUR": 1.5}),
        ('name; "price, EUR"\nA;10\n', None, {"name": "A", ' "price, EUR"': 10}),
        # A quote after a space is literal for the CSV reader.
        (' "apellido, nombre"\tprecio\nAna\t10\n', None, {' "apellido, nombre"': "Ana", "precio": 10}),
        (' "apellido,nombre"\nP\u00e9rez,Ana\n', None, {' "apellido': "P\u00e9rez", 'nombre"': "Ana"}),
        ("\tfirst\tsecond\nA\tB\tC\n", None, {"Unnamed: 0": "A", "first": "B", "second": "C"}),
    ],
)
def test_csv_separator_preserves_columns_and_values(content, separator, expected):
    if separator:
        result = _load_after_asking(content.encode(), separator)
    else:
        result = load_csv(content.encode(), "separators.csv")
    assert list(result["columns_info"]) == list(expected)
    assert result["preview_rows"] == [expected]
    assert get_session(result["session_id"])["df"].to_dict("records") == [expected]


@pytest.mark.parametrize(
    ("content", "separator", "expected", "types"),
    [
        (
            'nombre;"precio, EUR"\nA;1,50;\nB;2,75\n',
            "semicolon",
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
    result = _load_after_asking(content.encode(), "semicolon")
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
        # A space after both separators does not tell which one belongs to the names.
        b"id; nombre; precio, EUR\n1; Tornillo, M4; 10\n2; Tuerca, M4\n",
        b"id; nombre; precio, EUR\n1; Tornillo, M4; 10\nTuerca, M4\n",
        # The rival has a short row of its own.
        b"id; nombre; precio,EUR\n1; Tornillo,M4; 10\n2; Tuerca,M4\n",
        # One short row without the rival separator is all that favours the comma.
        b"id; nombre; precio,EUR\n1; Tornillo,M4; 10\nTuerca,M4\n",
        b"producto; precio,EUR\nTornillo,M4; 10\nTuerca,M5\n",
        # More short rows do not help a winner with fewer columns than the rival.
        b"id; nombre; precio,EUR\n1; Tornillo,M4; 10\nTuerca,M4\nArandela,M5\n",
        # The semicolon explains one row completely and the others in part: the comma cannot discard it.
        b"ref; medidas,alto,ancho; precio\nA1; 10,20,30; 5\nA2; 11,21,31\nA3; 12,22,32\n",
        # A comma first in the header does not make one short row enough.
        "producto,código; precio\nTornillo,M4; 10\nTuerca,M5\n".encode(),
        # Row numbers do not count when the semicolon reading shows decimal commas.
        b"largo,cm; precio\n1,5; 10\n2,5\n",
        # A wider header is not discarded when it splits every row, or for a winner other than the semicolon.
        b"producto; precio,EUR; stock\nA; 10,50\nB; 20,50\n",
        # The comma leaves every row even, but the semicolon splits the header and some row.
        b"talla,color; precio\n38,rojo; 10\n40,azul\n",
        b"codigo,producto; precio\n101,Tornillo; 10\n102,Tuerca\n",
        b"portal,piso; titular\n12,3B; Ana\n14,1A\n",
        b"medidas,alto,ancho; nota\n10,20,30; ok\n12,30,40\n",
        b"peso,kg; precio\n1,5 kg; 10 EUR\n2,5 kg\n",
        b"ref; medidas,alto,ancho; precio\nA1; 10,20,30\nA2; 11,21,31\nA3; 12,22,32\n",
        b"id,nombre; apellido; alias; apodo,precio\n1,Ana,10\n2,Perez; Juan,20\n3,Eva,30\n",
        b"id,nota; total,iva\n1,ok; 2,5\n2,y,z\n",
        b"ref; medidas,alto,ancho; precio\nA1; 10,20,30; 5\nA2; 11,21,31\nA3; 12,22,32\nA4,23,33\n",
        "id,nombre; apellido; alias; apodo,precio\n1,Garc\u00eda; Ana,10\n2,P\u00e9rez; Juan,20\n".encode(),
        # No separator that splits the header leaves every row even.
        "id;nombre, apellido, alias, apodo;precio\n1;Garc\u00eda, Ana;10\n2;P\u00e9rez, Juan;20\n3;Eva\n".encode(),
        b"estado;detalle, comentario, total\nabierto; nuevo, Ana, 10\ncerrado; final, Juan\npendiente\n",
        # A narrower comma header does not win by filling short rows, numbered or not.
        b"talla,color; precio; stock\n38,rojo; 10; 5\n40,azul\n41,verde\n",
        b"peso,kg; precio; nota\n1,5; 10; a\n2,5\n3,7\n",
        b"n,x; precio; stock\n1,a; 10; 5\n2,b\n",
        b"planta,puerta; titular; nota\n1,A; Ana; x\n2,B\n",
        b"portal,piso; titular\n1,B; Ana\n2,A\n",
        # One short row does not load by semicolon while the tab splits the header too.
        b"id;nombre, apellido\tnota\n1;Ana\tx\n2;Eva\ty\n3\n",
        # The comma header is wider, splits every row and fills one: the semicolon does not win.
        b"id;alt, name, qty\n1;2, Bolt, 5\n3;4, Nut\n",
        b"id, nombre; alias, ciudad\n1, Ana; Anita, Madrid\n2, Roberto; Beto\n",
        b"id, tag;code, qty\n1, a;b, 5\n2, c;d\n",
        # Without row numbers the comma does not discard a semicolon that fills no row.
        b"ref; medidas,alto,ancho; precio\nA1; 10,20,30\nA2; 11,21,31\nA3; 12,22,32\nA4,23,33\n",
        b"ref; medidas,alto,ancho; precio\nA1; 10,20,30\nA2; 11,21,31\nA3; 12,22,32\nTotal,,\n",
        b"ref; medidas,alto,ancho; precio\nA1; 10,20,30\nA2; 11,21,31\nA3; 12,22,32\n,,\n",
        # Decimal commas are not row numbers, with or without a unit, when the header has three names.
        b"largo,cm; ancho,cm; precio\n1,5; 2,0\n2,5; 3,0\n",
        b"peso,kg; alto,cm; precio\n1,5 kg; 2,0 cm\n2,5 kg; 3,0 cm\n",
        # One decimal comma is enough, also after a space, with an exponent or with a squared unit.
        b"largo,cm; ancho,cm; precio\n1,5; 2,0\n2,5,x\n",
        b"largo,cm; ancho,cm; precio\n 1,5; 2,0\n 2,5; 3,0\n",
        b"masa,g; alto,cm; precio\n1,25E+08; 2,0\n2,5e-10; 3,0\n",
        b"area,m2; alto,cm; precio\n1,5 m2 ; 2,0\n2,5 m2 ; 3,0\n",
        b"volumen,m3; alto,cm; precio\n1,5 m3; 2,0\n2,5 m3; 3,0\n",
        # Nor with digits inside a compound unit.
        b"caudal,m3/s; nivel,m; nota\n1,5 m3/s; 2,0\n2,5 m3/s; 3,0\n",
        b"caudal,m3/s; nivel,m; nota\n1,5 m3/s; 2,0;;\n2,5 m3/s; 3,0;;\n",
        b"difusion,m2/s; nivel,m; nota\n1,5 m2/s; 2,0\n2,5 m2/s; 3,0\n",
        b"dosis,g/100ml; nivel,m; nota\n1,5 g/100ml; 2,0\n2,5 g/100ml; 3,0\n",
        b"consumo,l/100km; nivel,m; nota\n1,5 l/100 km; 2,0\n2,5 l/100 km; 3,0\n",
        b"gasto,m3/100km; nivel,m; nota\n1,5 m3/100km; 2,0\n2,5 m3/100km; 3,0\n",
        b"gasto,m2/100km; nivel,m; nota\n1,5 m2/100km; 2,0\n2,5 m2/100km; 3,0\n",
        # Also with a caret before the power, or a space before /100.
        b"dato,m^3/s; nivel,m; nota\n1,5 m^3/s; 2,0\n2,5 m^3/s; 3,0\n",
        b"difusion,m^2/s; nivel,m; nota\n1,5 m^2/s; 2,0\n2,5 m^2/s; 3,0\n",
        b"gasto,m^3/100km; nivel,m; nota\n1,5 m^3/100km; 2,0\n2,5 m^3/100km; 3,0\n",
        b"gasto,m^2/100km; nivel,m; nota\n1,5 m^2/100km; 2,0\n2,5 m^2/100km; 3,0\n",
        b"dosis,g/100g; nivel,m; nota\n1,5 g /100g; 2,0\n2,5 g /100g; 3,0\n",
        # Both at once: a power and a space before /100.
        b"gasto,m2 /100km; nivel,m; nota\n1,5 m2 /100km; 2,0\n2,5 m2 /100km; 3,0\n",
        b"gasto,m3 /100km; nivel,m; nota\n1,5 m3 /100km; 2,0\n2,5 m3 /100km; 3,0\n",
        b"gasto,unidad; nivel,m; nota\n1,5 m^2 /100km; 2,0\n2,5 m^2 /100km; 3,0\n",
        b"gasto,m^3 /100km; nivel,m; nota\n1,5 m^3 /100km; 2,0\n2,5 m^3 /100km; 3,0\n",
        # More than one power before a slash.
        b"gasto,u; nivel,m; nota\n1,5 m^3/m^2/d; 2,0\n2,5 m^3/m^2/d; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 m3/m^2/d; 2,0\n2,5 m3/m^2/d; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 cm^3/cm^2/s; 2,0\n2,5 cm^3/cm^2/s; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 m^2/s^2/K; 2,0\n2,5 m^2/s^2/K; 3,0\n",
        # A short unit and a space before the one with the power.
        b"gasto,u; nivel,m; nota\n1,5 kg m^2/s; 2,0\n2,5 kg m^2/s; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 N m^2/C^2; 2,0\n2,5 N m^2/C^2; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 N m^2/kg^2; 2,0\n2,5 N m^2/kg^2; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 mil m^3/s; 2,0\n2,5 mil m^3/s; 3,0\n",
        # /100 after several words.
        b"gasto,u; nivel,m; nota\n1,5 g de sal /100g; 2,0\n2,5 g de sal /100g; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 l gasolina /100km; 2,0\n2,5 l gasolina /100km; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 mg de hierro /100 g; 2,0\n2,5 mg de hierro /100 g; 3,0\n",
        # A unit of several characters before the power or the space, and a space after /100.
        b"gasto,u; nivel,m; nota\n1,5 mg /100g; 2,0\n2,5 mg /100g; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 cm^3/s; 2,0\n2,5 cm^3/s; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 km^2 /100h; 2,0\n2,5 km^2 /100h; 3,0\n",
        b"gasto,u; nivel,m; nota\n1,5 l /100 km; 2,0\n2,5 l /100 km; 3,0\n",
        # Compound units with a short unit first.
        b"dato,unidad; nivel,m; nota\n1,5 kg CO2 /100 km; 2,0\n2,5 kg CO2 /100 km; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kg CO2 /100km; 2,0\n2,5 kg CO2 /100km; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 g CO2 /100 km; 2,0\n2,5 g CO2 /100 km; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 ml O2 /100g; 2,0\n2,5 ml O2 /100g; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kg m^2 /100 s; 2,0\n2,5 kg m^2 /100 s; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kg m^2 /100km; 2,0\n2,5 kg m^2 /100km; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 g sal /100 gramos; 2,0\n2,5 g sal /100 gramos; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kg CO /100 pas; 2,0\n2,5 kg CO /100 pas; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 Pa m^3/mol; 2,0\n2,5 Pa m^3/mol; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 MPa m^3/s; 2,0\n2,5 MPa m^3/s; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kW m^2/K; 2,0\n2,5 kW m^2/K; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kN m^2/C^2; 2,0\n2,5 kN m^2/C^2; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kJ m^2/s; 2,0\n2,5 kJ m^2/s; 3,0\n",
        "dato,unidad; nivel,m; nota\n1,5 µg m^3/h; 2,0\n2,5 µg m^3/h; 3,0\n".encode(),
        "dato,unidad; nivel,m; nota\n1,5 µg m^2/s; 2,0\n2,5 µg m^2/s; 3,0\n".encode(),
        b"dato,unidad; nivel,m; nota\n1,5 kg m^2/mol; 2,0\n2,5 kg m^2/mol; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kg m^2/min; 2,0\n2,5 kg m^2/min; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 N m^2/min; 2,0\n2,5 N m^2/min; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kg m^2/rad; 2,0\n2,5 kg m^2/rad; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 kg m^2/kmol; 2,0\n2,5 kg m^2/kmol; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 W m^2/(m K); 2,0\n2,5 W m^2/(m K); 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 A m^2/V; 2,0\n2,5 A m^2/V; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 A h /100km; 2,0\n2,5 A h /100km; 3,0\n",
        # After a mass or a volume, the term may be long.
        b"dato,unidad; nivel,m; nota\n1,5 mg sodio /100 gramos; 2,0\n2,5 mg sodio /100 gramos; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 g fibra /100 gramos; 2,0\n2,5 g fibra /100 gramos; 3,0\n",
        "dato,unidad; nivel,m; nota\n1,5 kg CO₂e /100 millas; 2,0\n2,5 kg CO₂e /100 millas; 3,0\n".encode(),
        "dato,unidad; nivel,m; nota\n1,5 µg sodio /100 gramos; 2,0\n2,5 µg sodio /100 gramos; 3,0\n".encode(),
        "dato,unidad; nivel,m; nota\n1,5 μg sodio /100 gramos; 2,0\n2,5 μg sodio /100 gramos; 3,0\n".encode(),
        b"dato,unidad; nivel,m; nota\n1,5 ml etanol /100 gramos; 2,0\n2,5 ml etanol /100 gramos; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 l etanol /100 millas; 2,0\n2,5 l etanol /100 millas; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 L etanol /100 millas; 2,0\n2,5 L etanol /100 millas; 3,0\n",
        # A short term may follow a parenthesis or a dot.
        b"dato,unidad; nivel,m; nota\n1,5 Pa (m^3/mol); 2,0\n2,5 Pa (m^3/mol); 3,0\n",
        "dato,unidad; nivel,m; nota\n1,5 kg N·m^2/s; 2,0\n2,5 kg N·m^2/s; 3,0\n".encode(),
        # 'A' is still the ampere before several words or a capitalized unit.
        b"dato,unidad; nivel,m; nota\n1,5 A h de carga /100 km; 2,0\n2,5 A h de carga /100 km; 3,0\n",
        b"dato,unidad; nivel,m; nota\n1,5 A V^2/Hz; 2,0\n2,5 A V^2/Hz; 3,0\n",
        # Each form of exponent counts on its own: only the first row can be a decimal comma.
        b"masa,g; alto,cm; precio\n1,25E+08; 2,0\n2,5,x\n",
        b"masa,g; alto,cm; precio\n1,25e-10; 2,0\n2,5,x\n",
        b"masa,g; alto,cm; precio\n1,25e8; 2,0\n2,5,x\n",
        # Empty extra fields do not stop the comma from loading the file.
        b"id;nombre, ciudad, pais\n1;Ana, Madrid, ES\n2;Luis, Bilbao, ES,\n",
        # Numbers that are not 1, 2, 3 do not number the rows.
        b"medidas,alto,ancho; nota; x\n10,20,30; ok\n12,30,40\n",
        b"id,name; surname; alias,price\n101,Ana,10\n102,Perez; Juan,20\n103,Eva,30\n",
        # Row numbers do not discard the tab.
        b"id,a\tb\tc,price\n1,x\ty,10\n2,z\tw,20\n",
        # One short row is not enough: too few rows, two short ones, a longer one or an unclosed quote.
        b"id;nombre, apellido\n1;Ana\n2\n",
        b"id;nombre, apellido\n1;Ana\n2\n3\n",
        b"id;nombre, apellido\n1;Ana\n2;Eva\n3\n4\n",
        b"producto;precio, EUR, IVA\nTornillo;10\nTuerca, M4;20\nClavo\nArandela\n",
        b"id;nombre, apellido\n1;Ana\n2;Eva\n3;Sol;x\n",
        b'id;nombre, apellido\n1;Ana\n2;Eva\n3\n4;"x\n',
        # Nor does it override a comma with even rows.
        b'a;x,"\n1;y\n2\n3;w"\n',
    ],
)
def test_csv_rejects_competing_separators_instead_of_guessing(content):
    with pytest.raises(ValidationError, match=r"Ambiguous CSV separator.*separator=comma.*semicolon"):
        load_csv(content, "data.csv")


@pytest.mark.parametrize(
    ("content", "columns"),
    [
        # The semicolon or the tab splits the header too, but leaves some row short.
        ("ciudad;regi\u00f3n\tprecio\nA\t10\n", ["ciudad;regi\u00f3n", "precio"]),
        ("producto;precio, EUR\nTornillo, M4;10\nTuerca;20\n", ["producto", "precio, EUR"]),
        ("producto;precio,EUR\nTornillo,M4;10\nTuerca;20\n", ["producto", "precio,EUR"]),
        ("name,city\tregion\nAna,Paris\tNorth\nBob,NY,EXTRA\tEast\n", ["name,city", "region"]),
        ("name,city,region;area\nLyon,South;France\nParis,North;France\n", ["name,city,region", "area"]),
        ("id, notes\tstatus\n1,note\topen\n2,other\tclosed,extra\n", ["id, notes", "status"]),
        ("nombre, notas, precio;EUR\nAna, x; 10\nLuis, y; 20\n", ["nombre, notas, precio", "EUR"]),
        ("codigo, producto\tvariante, precio\nA, T\tM4\nB, U\tM5, 10, EUR\nC\tM6\n", ["codigo, producto", "variante, precio"]),
        ("codigo, producto, tipo\tprecio\nA\t1\nB, x, y, z\t2\n", ["codigo, producto, tipo", "precio"]),
        ("id\tlast, first\n1\tDoe, J\n2\ta,b,c\n", ["id", "last, first"]),
        ("codigo, producto;variante, precio\nA, T;M4\nB, U;M5, 10, EUR\n", ["codigo, producto", "variante, precio"]),
        # A wider comma header only disputes a semicolon that wins, and only if the comma can load the file.
        ("nombre; alias\tciudad, pais, zona\nAna\tMadrid, ES, Sur\nLuis\tBilbao, ES\n", ["nombre; alias", "ciudad, pais, zona"]),
        ("id,a; b; c,price,stock\n1,x,10,2\n", ["id", "a; b; c", "price", "stock"]),
        ('id;alt, name, qty\n1;2, Bolt, 5\n3;4,"Nut\n', ["id", "alt, name, qty"]),
        # A row with extra values stops the comma from loading the file.
        ("id;nombre, ciudad, pais\n1;Ana, Madrid, ES\n2;Luis, Bilbao, ES, norte\n", ["id", "nombre, ciudad, pais"]),
        # One short semicolon row does not take over a tab that already wins.
        ("a;b, c\tx\n1;2\t5\n3;4\t6\n7\t8\n", ["a;b, c", "x"]),
    ],
)
def test_csv_loads_the_only_separator_with_columns_and_even_rows(content, columns):
    result = load_csv(content.encode(), "data.csv")
    assert list(result["columns_info"]) == columns


@pytest.mark.parametrize(
    "content",
    [
        # The only reading with even rows is the comma one, and the semicolon splits the header and a row.
        b"producto; precio,EUR; stock\nA; 10,50\nB; 20,50\n",
        b'nombre;"precio, EUR"\nA;texto, libre;EXTRA\n',
    ],
)
def test_csv_comma_does_not_win_while_another_separator_splits_the_rows(content):
    assert {"comma", "semicolon"} <= {option["separator"] for option in _options(content)}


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
        _load_after_asking(content, "semicolon")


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
            {"separator": "tab"},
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
    ("content", "separator", "expected"),
    [
        (b"cliente;precio, EUR\nA;1,50\nB;10\n", None, [
            {"cliente": "A", "precio, EUR": 1.5}, {"cliente": "B", "precio, EUR": 10.0},
        ]),
        (b'product;"price, currency" USD\nA;1,50\nB,2\n', "comma", [
            {'product;"price': "A;1", ' currency" USD': 50}, {'product;"price': "B", ' currency" USD': 2},
        ]),
        (b'label;"comment,price\nA,10\nB,20\nC;value,30"\nD\n', "comma", [
            {'label;"comment': "A", "price": "10"}, {'label;"comment': "B", "price": "20"},
            {'label;"comment': "C;value", "price": '30"'}, {'label;"comment': "D", "price": ""},
        ]),
        (b'tags;"label, en"\nalpha,ok\na;b,good\n', "comma", [
            {'tags;"label': "alpha", ' en"': "ok"}, {'tags;"label': "a;b", ' en"': "good"},
        ]),
        (b'tags;"label, en"\na;b;c,ok\n', "comma", [{'tags;"label': "a;b;c", ' en"': "ok"}]),
        (b'nombre;"precio, EUR\nneto, bruto\n' + b"nota\n" * 30 + b'fin"\nA;1,50\nB;2,75\n', None, [
            {"nombre": "A", "precio, EUR\nneto, bruto\n" + "nota\n" * 30 + "fin": 1.5},
            {"nombre": "B", "precio, EUR\nneto, bruto\n" + "nota\n" * 30 + "fin": 2.75},
        ]),
        (b' "nombre, alias";precio\nAna;1,50\nB;2,75\n', "semicolon", [
            {' "nombre, alias"': "Ana", "precio": 1.5}, {' "nombre, alias"': "B", "precio": 2.75},
        ]),
        (b'nombre;"precio, EUR" neto\nA;1,50\n', "semicolon", [{"nombre": "A", "precio, EUR neto": 1.5}]),
        (b"city;region;zone\tprice\nA;B\t10\nC\t20\n", None, [
            {"city;region;zone": "A;B", "price": 10}, {"city;region;zone": "C", "price": 20},
        ]),
        (b"city;region\tprice\nB;C;D\t20\nA\t10\n", None, [
            {"city;region": "B;C;D", "price": 20}, {"city;region": "A", "price": 10},
        ]),
        (b"city;region\tprice\n" + b"\n" * 40 + b"Madrid\nA\t10\n", "tab", [
            {"city;region": "Madrid", "price": ""}, {"city;region": "A", "price": 10.0},
        ]),
        (b" \t \ncity\tprice\nA\nB\t20\n", "tab", [
            {"city": "A", "price": ""}, {"city": "B", "price": 20.0},
        ]),
    ],
)
def test_csv_compares_row_widths_and_preserves_records(content, separator, expected):
    # A blank tab line on top is skipped, as the second tab option offers.
    skip = content.startswith(b" \t ")
    if separator:
        result = _load_after_asking(content, separator, skip_blank_header=skip)
    else:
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
    result = load_csv(b"name,city;region\nAna,Paris;North\nLyon;South\n" + tail, "data.csv")
    assert list(result["columns_info"]) == ["name,city", "region"]


def test_csv_unclosed_quote_in_rival_dialect_cannot_swallow_data():
    result = load_csv(b'a;"b,c\n1,2\n3,4', "data.csv")
    assert result["preview_rows"] == [{'a;"b': 1, "c": 2}, {'a;"b': 3, "c": 4}]


def test_csv_reads_a_multiline_header_longer_than_the_sample():
    label = "precio, EUR\n" + "x" * 262_144
    result = load_csv(f'nombre;"{label}"\nA;10\n'.encode(), "data.csv")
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


def _options(content: bytes) -> list[dict]:
    before = list_sessions()
    with pytest.raises(AmbiguousCsvError) as asked:
        load_csv(content, "data.csv")
    assert list_sessions() == before
    return asked.value.options


@pytest.mark.parametrize(
    "content",
    [b"name,price\nA,1\nB,2\n", b"name;price\nA;1\nB;2\n", b"name\tprice\nA\t1\nB\t2\n"],
    ids=["comma", "semicolon", "tab"],
)
def test_csv_clear_separator_loads_without_asking(content):
    result = load_csv(content, "clear.csv")
    assert result["preview_rows"] == [{"name": "A", "price": 1}, {"name": "B", "price": 2}]


def test_csv_question_shows_each_reading_with_the_best_fit_first():
    options = _options(b"id;name, alias;n\n1;Ana, Anita;2\n3\n")
    assert options == [
        {"separator": "semicolon", "skip_blank_header": False, "columns": ["id", "name, alias", "n"],
         "rows": [[1, "Ana, Anita", 2], [3, "", ""]], "mismatched_rows": 1, "problem": None, "converted": True},
        {"separator": "comma", "skip_blank_header": False, "columns": ["id;name", " alias;n"],
         "rows": [["1;Ana", " Anita;2"], ["3", ""]], "mismatched_rows": 1, "problem": None, "converted": True},
        {"separator": "tab", "skip_blank_header": False, "columns": ["id;name, alias;n"],
         "rows": [["1;Ana, Anita;2"], ["3"]], "mismatched_rows": 0, "problem": None, "converted": True},
    ]


def _loaded_rows(content: bytes, separator: str) -> list[list]:
    result = load_csv(content, "data.csv", separator=separator)
    return [list(row.values()) for row in result["preview_rows"][:5]]


@pytest.mark.parametrize(
    ("content", "rows"),
    [
        (b"codigo;precio, EUR\n007;1,50\n008;2,75\n", [[7, 1.5], [8, 2.75]]),
        (b"codigo;precio, EUR;nota\nNA;1,50;a\n008;1.234;b, c\n", [["", 1.5, "a"], [8, 1234, "b, c"]]),
        # A value below the sample decides the type of the whole column.
        (b"codigo;precio, EUR\n" + b"007;1,50\n" * 40 + b"A7;pendiente\n", [["007", "1,50"]] * 5),
    ],
    ids=["numbers", "empty and thousands", "text further down"],
)
def test_csv_preview_shows_the_values_that_would_be_loaded(content, rows):
    options = {option["separator"]: option for option in _options(content)}
    assert options["semicolon"]["rows"] == rows
    for name, option in options.items():
        assert option["columns"] == list(load_csv(content, "data.csv", separator=name)["columns_info"])
        assert option["rows"] == _loaded_rows(content, name)


def test_csv_preview_tells_about_a_row_below_the_sample_that_stops_the_load():
    content = b"a,b;c\n" + b"1,2;3\n" * 40 + b"1;2;3\n"
    options = _options(content)
    assert [option["separator"] for option in options] == ["comma", "tab", "semicolon"]
    assert "CSV row 42 has 3 fields" in options[-1]["problem"]


def test_csv_short_rows_are_counted_and_filled_in_the_preview():
    best = _options(b"a;b;c\n1;2;3;\n4\n5;6\n7;8;9\n")[0]
    assert best["separator"] == "semicolon"
    assert best["rows"] == [[1, 2, 3], [4, "", ""], [5, 6, ""], [7, 8, 9]]
    assert best["mismatched_rows"] == 3


def test_csv_preview_tells_when_the_parser_cannot_load_a_reading():
    content = b"a;b;c\n1;2;3\n4\n7;8;9;\n"
    semicolon = _options(content)[-1]
    assert semicolon["separator"] == "semicolon"
    assert semicolon["problem"].startswith("Cannot be loaded: Error tokenizing data")
    with pytest.raises(ValidationError, match="Error tokenizing data"):
        load_csv(content, "data.csv", separator="semicolon")


def test_csv_preview_is_bounded():
    header = "a;a;" + ";".join(f"c{i}" for i in range(28))
    rows = "".join(f"{'x' * 500};{i}\n" for i in range(50))
    best = _options(f"{header}\n{rows}".encode())[0]
    assert best["columns"][:2] == ["a", "a.1"]
    assert len(best["columns"]) == 30
    assert [row[1] for row in best["rows"]] == [0, 1, 2, 3, 4]
    assert best["rows"][0][0] == "x" * 100 + "\u2026"
    assert best["mismatched_rows"] == 32  # only the sampled rows are counted, not all 50


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (b"a,b;c\n1,2,3;4\n5,6\n", "CSV row 2 has 3 fields but the header has 2"),
        (f"{','.join(f'c{i}' for i in range(31))};z\n{'1,' * 30}1;2\n".encode(), "31 columns but maximum allowed is 30"),
    ],
    ids=["extra values", "too many columns"],
)
def test_csv_question_puts_last_what_cannot_be_loaded(content, problem):
    options = _options(content)
    assert [option["separator"] for option in options] == ["semicolon", "tab", "comma"]
    assert problem in options[-1]["problem"]
    with pytest.raises(ValidationError):
        load_csv(content, "data.csv", separator="comma")
    for option in options[:-1]:
        assert option["problem"] is None
        load_csv(content, "data.csv", separator=option["separator"])


def test_csv_preview_names_duplicate_columns_as_the_load_does():
    content = b"a,A,a,nota;extra\n1,2,3,4;5\n"
    comma = next(option for option in _options(content) if option["separator"] == "comma")
    result = load_csv(content, "data.csv", separator="comma")
    assert comma["columns"] == list(result["columns_info"]) == ["a", "A.2", "a.1", "nota;extra"]
    assert comma["rows"] == [[1, 2, 3, "4;5"]]


@pytest.mark.parametrize(
    ("content", "columns", "rows"),
    [
        (b"Notas\nTraer peras; manzanas\n", ["Notas"], [{"Notas": "Traer peras; manzanas"}]),
        (b"Notas\nuno\tdos\n", ["Notas"], [{"Notas": "uno\tdos"}]),
        (b'" "\nx;y\n', [" "], [{" ": "x;y"}]),
        (b'" "\nx;y,z\n', [" "], [{" ": "x;y,z"}]),
        (b'precio\n"1,50"\n"2,75"\n', ["precio"], [{"precio": "1,50"}, {"precio": "2,75"}]),
        (b"precio\n100\n2,75\n", ["precio"], [{"precio": "100"}, {"precio": "2,75"}]),
        (b"Notas\nTraer peras, manzanas\n", ["Notas"], [{"Notas": "Traer peras, manzanas"}]),
        (b"Notas\nuno, dos; tres\n", ["Notas"], [{"Notas": "uno, dos; tres"}]),
        (b"Notas\na, b; c\td\n", ["Notas"], [{"Notas": "a, b; c\td"}]),
        (b'""\n"a,b"\n"c,d"\n', ["Unnamed: 0"], [{"Unnamed: 0": "a,b"}, {"Unnamed: 0": "c,d"}]),
        (b"code\n007\n008\n", ["code"], [{"code": "007"}, {"code": "008"}]),
        (b"code\nNA\n", ["code"], [{"code": "NA"}]),
    ],
)
def test_csv_single_column_loads_without_asking(content, columns, rows):
    result = load_csv(content, "data.csv")
    assert list(result["columns_info"]) == columns
    assert result["preview_rows"] == rows


@pytest.mark.parametrize(("values", "dtype", "expected"), [
    ("9\n10\n30\n100", "INT", [9, 10, 30, 100]),
    ('9\n""\n100', "FLOAT", [9.0, "", 100.0]),
    ("0\n0.5\n-3", "FLOAT", [0.0, 0.5, -3.0]),
    ("007\n10", "VARCHAR", ["007", "10"]),
    ("9\nNA", "VARCHAR", ["9", "NA"]),
])
def test_csv_single_column_of_numbers_loads_as_numbers_unless_text_would_be_lost(values, dtype, expected):
    result = load_csv(f"edad\n{values}\n".encode(), "data.csv")
    assert result["columns_info"]["edad"]["dtype"] == dtype
    assert result["preview_rows"] == [{"edad": value} for value in expected]


@pytest.mark.parametrize(("first", "last"), [("100", "2,75"), ("ok", "peras, manzanas")])
def test_csv_single_column_loads_a_comma_far_below_the_sample(first, last):
    result = load_csv(f"precio\n{(first + chr(10)) * 40}{last}\n".encode(), "data.csv")
    assert get_session(result["session_id"])["df"]["precio"].iloc[-1] == last


def test_csv_single_column_of_unquoted_commas_asks():
    _options(b"total\n1,234\n5,678\n")


def test_csv_preview_sends_integers_the_browser_would_round_as_text():
    options = _options(b"id,x;y\n12345678901234567,1;2\n")
    comma = next(o for o in options if o["separator"] == "comma")
    assert comma["rows"] == [["12345678901234567", "1;2"]]


def _query(session_id, sql):
    engine = get_engine_for_session(session_id)
    try:
        with engine.connect() as conn:
            return [tuple(row) for row in conn.execute(text(sql))]
    finally:
        engine.dispose()


def test_csv_single_column_of_numbers_is_queried_as_numbers():
    session_id = load_csv(b"edad\n9\n10\n30\n100\n", "data.csv")["session_id"]
    assert _query(session_id, "SELECT edad FROM data ORDER BY edad") == [(9,), (10,), (30,), (100,)]
    session_id = load_csv(b'edad\n9\n""\n100\n', "data.csv")["session_id"]
    assert _query(session_id, "SELECT COUNT(edad), AVG(edad) FROM data") == [(2, 54.5)]


@pytest.mark.parametrize("values", [
    ["12345678901234567"],
    ["12345678901234567", ""],
    ["9223372036854775808"],
    ["-9007199254740993", "1"],
    ["99999999999999999999999"],
])
def test_csv_single_column_keeps_long_identifiers_as_text(values):
    content = "id\n" + "".join(f'{value or chr(34) * 2}\n' for value in values)
    result = load_csv(content.encode(), "data.csv")
    assert result["preview_rows"] == [{"id": value} for value in values]
    stored = _query(result["session_id"], "SELECT id FROM data")
    assert stored == [(value or None,) for value in values]


@pytest.mark.parametrize("last", ["2,75", "NA"])
def test_csv_single_column_keeps_the_text_of_amounts_before_a_late_word(last):
    # More rows than pandas infers in one block.
    result = load_csv(("precio\n" + "100.00\n" * 300_000 + f"{last}\n").encode(), "data.csv")
    values = get_session(result["session_id"])["df"]["precio"]
    assert (values.iloc[0], values.iloc[-1]) == ("100.00", last)


@pytest.mark.parametrize("value", ["1-2", "1.2.3", "nan", "inf", "1_000", "+007", " 01", "1,5", "e", " "])
def test_csv_single_column_keeps_what_is_not_a_plain_number_as_text(value):
    result = load_csv(f'n\n5\n"{value}"\n'.encode(), "data.csv")
    assert result["preview_rows"] == [{"n": "5"}, {"n": value}]


@pytest.mark.parametrize(
    ("content", "options", "column", "value"),
    [
        (b"valor\n1\ninf\n", {}, "valor", "inf"),
        (b"valor\n1\n-inf\n", {"separator": "comma"}, "valor", "-inf"),
        (b"a,b\n1,inf\n", {}, "b", "inf"),
        (b"a,b\n" + b"1,2\n" * 20 + b"3,inf\n", {}, "b", "inf"),
        (b"n;v\nA;1,50\nB;inf\n", {}, "v", "inf"),
    ],
)
def test_csv_infinite_values_are_loaded_as_text_and_respond_as_json(content, options, column, value):
    result = load_csv(content, "data.csv", **options)
    assert result["columns_info"][column]["dtype"] == "VARCHAR"
    values = get_session(result["session_id"])["df"][column]
    assert values.iloc[-1] == value
    assert value in result["columns_info"][column]["top_values"] or len(values) > 100
    json.dumps(result, allow_nan=False)


def test_csv_infinite_value_in_a_large_mixed_column_is_loaded_as_text():
    content = b"a,b\n1,inf\n" + b"1,2\n" * 400_000 + b"1,x\n"
    result = load_csv(content, "data.csv")
    assert result["columns_info"]["b"]["dtype"] == "VARCHAR"
    values = get_session(result["session_id"])["df"]["b"]
    assert (values.iloc[0], values.iloc[-1]) == ("inf", "x")
    assert result["preview_rows"][0] == {"a": 1, "b": "inf"}
    json.dumps(result, allow_nan=False)


def test_csv_single_column_of_booleans_stays_boolean():
    result = load_csv(b"activo\nTrue\nfalse\n", "data.csv")
    assert result["columns_info"]["activo"]["dtype"] == "BOOLEAN"
    assert result["preview_rows"] == [{"activo": True}, {"activo": False}]


def test_csv_single_column_of_booleans_with_an_empty_cell_loads_as_boolean():
    result = load_csv(b'activo\nTrue\n""\nFalse\n', "data.csv")
    assert result["columns_info"]["activo"]["dtype"] == "BOOLEAN"
    assert result["columns_info"]["activo"]["null_pct"] == 33.3
    assert result["preview_rows"] == [{"activo": True}, {"activo": ""}, {"activo": False}]
    session_id = result["session_id"]
    assert _query(session_id, "SELECT activo, typeof(activo) FROM data") == [
        (1, "integer"), (None, "null"), (0, "integer"),
    ]
    assert _query(session_id, "SELECT activo FROM data WHERE activo = 1") == [(1,)]


def test_csv_single_column_is_read_once():
    with patch("app.data_loader.pd.read_csv", wraps=pd.read_csv) as read:
        load_csv(b"edad\n9\n10\n", "data.csv")
    assert [call.kwargs.get("nrows") for call in read.call_args_list] == [0, None]  # header, then data


def test_csv_question_about_a_large_file_does_not_convert_it():
    content = b"a,b;c\n" + b"1,2;3\n" * 200_000
    with patch("app.data_loader._read_csv") as read:
        options = _options(content)
    read.assert_not_called()
    comma = next(o for o in options if o["separator"] == "comma")
    assert comma["columns"] == ["a", "b;c"]
    assert comma["rows"] == [["1", "2;3"]] * 5
    assert comma["problem"] is None
    assert comma["converted"] is False
    assert load_csv(content, "data.csv", separator="comma")["preview_rows"][0] == {"a": 1, "b;c": "2;3"}


def test_csv_large_question_marks_values_as_written_not_converted():
    content = b"total\n" + b"1,234\n5,678\n" * 100_000
    assert len(content) > 1024 * 1024
    options = {option["separator"]: option for option in _options(content)}
    for name in ("semicolon", "tab"):
        assert options[name]["rows"] == [["1,234"], ["5,678"], ["1,234"], ["5,678"], ["1,234"]]
        assert options[name]["converted"] is False
    assert load_csv(content, "data.csv", separator="semicolon")["preview_rows"][0] == {"total": 1.234}
    assert load_csv(content, "data.csv", separator="tab")["preview_rows"][0] == {"total": "1,234"}

    small = b"total\n1,234\n5,678\n"
    small_options = {option["separator"]: option for option in _options(small)}
    assert small_options["semicolon"]["rows"] == [[1.234], [5.678]]
    assert small_options["semicolon"]["converted"] is True
    assert small_options["tab"]["converted"] is True


def test_csv_large_question_reports_problems_the_sample_already_shows():
    header = ",".join(f"c{i}" for i in range(40)) + ";x"
    row = ",".join(["1"] * 40) + ";2"
    content = (header + "\n" + row + "\n").encode()
    while len(content) <= 1024 * 1024:
        content += (row + "\n").encode()
    options = _options(content)
    assert [option["separator"] for option in options] == ["semicolon", "tab", "comma"]
    comma = options[-1]
    assert comma["problem"] == (
        "CSV has 40 columns but maximum allowed is 30. Please reduce the number of columns before uploading."
    )
    assert comma["converted"] is False

    content = b"a,b;c\n1,2,3;4\n5,6\n" + b"5,6;7\n" * 200_000
    options = _options(content)
    assert [option["separator"] for option in options] == ["semicolon", "tab", "comma"]
    comma = options[-1]
    assert comma["problem"].startswith("CSV row 2 has 3 fields but the header has 2")
    assert comma["converted"] is False


def test_csv_single_column_preserves_text_after_the_sample():
    result = load_csv(b"Notes\n" + b"x\n" * 32 + b"a,b\n", "data.csv")
    assert get_session(result["session_id"])["df"]["Notes"].iloc[-1] == "a,b"


def test_csv_single_column_keeps_empty_values_that_a_correction_can_fill():
    session_id = load_csv(b'quantity\n007\n""\nNA\n', "data.csv")["session_id"]
    llm = _mock_llm('{"action": "fillna", "column": "quantity", "value": 0}')
    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "fill empty quantity values with 0")
    assert result["preview_rows"] == [{"quantity": "007"}, {"quantity": "0"}, {"quantity": "NA"}]


def test_csv_single_column_rejects_the_reserved_delimiter():
    with pytest.raises(ValidationError, match="unit separator"):
        load_csv(b"Notes\na\x1fb\n", "data.csv")


def test_csv_title_above_a_table_with_an_unclosed_quote_is_not_one_column():
    _options(b'Extracto\nFecha;Concepto\n01/01;"Pago\n02/01;Luz\n')


def test_csv_uniform_comma_rows_could_be_amounts_or_two_columns():
    content = b"precio\n1,50\n2,75\n"
    result = _load_after_asking(content, "semicolon")
    assert result["preview_rows"] == [{"precio": 1.5}, {"precio": 2.75}]
    result = load_csv(content, "data.csv", separator="tab")
    assert result["preview_rows"] == [{"precio": "1,50"}, {"precio": "2,75"}]


@pytest.mark.parametrize("blank", ['""', '" "'])
def test_csv_quoted_blank_cell_is_a_row_in_the_sample(blank):
    for header in ("a,b", "a,b;c"):
        content = f"{header}\n1,2\n{blank}\n3,4\n".encode()
        comma = next(o for o in _options(content) if o["separator"] == "comma")
        assert len(comma["rows"]) == 3
        assert comma["mismatched_rows"] == 1
        assert comma["rows"] == _loaded_rows(content, "comma")


@pytest.mark.parametrize("blank", ["", "   ", "\t", " \t "])
def test_csv_unquoted_blank_line_is_not_a_row_in_the_sample(blank):
    result = load_csv(f"a,b\n1,2\n{blank}\n3,4\n".encode(), "data.csv")
    assert result["preview_rows"] == [{"a": 1, "b": 2}, {"a": 3, "b": 4}]


def test_csv_reading_with_an_unclosed_quote_in_a_row_is_not_offered():
    assert [o["separator"] for o in _options(b'a,b;c\n1,2;3\n7\n4,"5;6\n')] == ["semicolon", "tab"]


def test_csv_loads_when_the_only_rival_has_an_unclosed_quote():
    result = load_csv(b'a,b;c\n1,2;3\n4,"5;6\n', "data.csv")
    assert list(result["columns_info"]) == ["a,b", "c"]


_LONG_CELL = '"x\n' + "y" * 270_000 + '"'


def test_csv_preview_reads_past_a_field_longer_than_the_sample():
    comma = next(o for o in _options(f"a,b;c\n1,{_LONG_CELL}\n2\n".encode()) if o["separator"] == "comma")
    assert [row[0] for row in comma["rows"]] == [1, 2]
    assert comma["mismatched_rows"] == 1


def test_csv_preview_reads_a_header_longer_than_the_sample():
    comma = next(o for o in _options(f"a,b;c,{_LONG_CELL}\n1\n".encode()) if o["separator"] == "comma")
    assert comma["columns"][:2] == ["a", "b;c"]
    assert len(comma["columns"]) == 3
    assert comma["mismatched_rows"] == 1


def test_csv_asks_about_a_short_row_after_a_long_field():
    assert _options(f"a,b\n1,{_LONG_CELL}\n2\n".encode())[0]["mismatched_rows"] == 1


def test_csv_blank_tab_line_offers_to_keep_or_skip_it():
    options = _options(b" \t \ncity\tprice\nA\t10\n")
    tabs = {option["skip_blank_header"]: option["columns"] for option in options if option["separator"] == "tab"}
    assert tabs == {False: [" ", " .1"], True: ["city", "price"]}


def test_csv_question_leaves_out_a_reading_with_an_unclosed_quote():
    assert [o["separator"] for o in _options(b'x;"y,z\n1;2,3\n4\n')] == ["comma", "tab"]


@pytest.mark.parametrize("content", [
    b'a,b\n1,"2\n',
    b'a;b\n"1;2\n',
    b'"a,b\n1,2\n',
    # Only one separator sees the quote: the others would read a single column.
    b'nombre,"precio\nAna,1\nLuis,2\n',
    b'nombre,"precio\nAna,1;local\nLuis,2;local\n',
    b'fecha,"producto,total\n1,a,2\n2,b,3\n',
    b'nombre;"precio\nAna;1\nLuis;2\n',
    b'nombre\t"precio\nAna\t1\nLuis\t2\n',
])
def test_csv_unclosed_quote_is_an_error_and_not_a_question(content):
    before = list_sessions()
    with pytest.raises(ValidationError, match="Could not parse CSV") as error:
        load_csv(content, "quote.csv")
    assert not isinstance(error.value, AmbiguousCsvError)
    assert list_sessions() == before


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


@pytest.mark.parametrize("wrap", [
    '{}',
    'Here is the correction {}. This matches your request.',
    '<THINK>{{"action":"drop"}}</THINK> Correction:\n```JSON\n{}\n```\nDone.',
    'Correction\n```json {} ```\nDone.',
    'Correction\n```\n{}\n```',
    'Correction\n```jsonc\n{}\n```',
    'Correction\n``` text\n{}\n```',
])
def test_correction_extracts_wrapped_model_response(wrap):
    session_id = _make_rename_session()
    action = '{"action":"rename","old_name":"COL1","new_name":"total"}'
    with patch("app.llm_provider._llm_instance", _mock_llm(wrap.format(action))):
        result = apply_correction(session_id, "rename col1 to total")
    assert list(result["columns_info"]) == ["total", "col2"]
    assert result["preview_rows"] == [{"total": 1, "col2": "a"}, {"total": 2, "col2": "b"}]


@pytest.mark.parametrize(("action", "expected_dtype", "expected_values"), [
    ({"action": "convert_date", "column": "date"}, "DATE", ["2026-01-02", "", "2026-03-04"]),
    ({"action": "fillna", "column": "amount", "value": 0}, "FLOAT", [1.5, 0, 2.5]),
    ({"action": "fillna", "column": "amount", "value": "0"}, "FLOAT", [1.5, 0, 2.5]),
    ({"action": "fillna", "column": "label", "value": "Unknown"}, "VARCHAR", ["a", "Unknown", "b"]),
])
def test_correction_updates_preview_without_mutating_original(action, expected_dtype, expected_values):
    session_id = load_csv(
        b"date,amount,label\n2026-01-02,1.5,a\n,,\nMarch 4 2026,2.5,b\n", "data.csv"
    )["session_id"]
    session = get_session(session_id)
    original = session["df"]
    snapshot = original.copy()
    with patch("app.llm_provider._llm_instance", _mock_llm(json.dumps(action))):
        result = apply_correction(session_id, "Update the column")
    column = action["column"]
    assert result["columns_info"][column]["dtype"] == expected_dtype
    assert result["columns_info"][column]["null_pct"] == (33.3 if expected_dtype == "DATE" else 0)
    values = [row[column] for row in result["preview_rows"]]
    if expected_dtype == "DATE":
        values = [value.strftime("%Y-%m-%d") if value != "" else value for value in values]
    assert values == expected_values
    assert session["df"] is not original
    pd.testing.assert_frame_equal(original, snapshot)


@pytest.mark.parametrize(("dates", "expected"), [
    (["03/04/2026", "13/04/2026", "05/04/2026"], ["2026-04-03", "2026-04-13", "2026-04-05"]),
    (["01.02.2026", "13.02.2026"], ["2026-02-01", "2026-02-13"]),
    (["03/04/2026", "04/13/2026", "05/04/2026"], ["2026-03-04", "2026-04-13", "2026-05-04"]),
    (["2026/4/3", "3 April 2026", "Apr 3, 2026"], ["2026-04-03"] * 3),
    (["05/05/2026"], ["2026-05-05"]),
])
def test_correction_uses_one_date_order_for_the_column(dates, expected):
    content = pd.DataFrame({"date": dates}).to_csv(index=False).encode()
    session_id = load_csv(content, "dates.csv")["session_id"]
    llm = _mock_llm('{"action":"convert_date","column":"date"}')
    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "Convert date")
    assert [row["date"].strftime("%Y-%m-%d") for row in result["preview_rows"]] == expected


@pytest.mark.parametrize(("dates", "expected"), [
    (["1/15/2026 2:30 PM", "1/2/2026 12:05:09 am"], ["2026-01-15 14:30:00", "2026-01-02 00:05:09"]),
    (["15/01/2026 14:30", "02/01/2026"], ["2026-01-15 14:30:00", "2026-01-02 00:00:00"]),
    (["Jan 15, 2026 14:30", "January 2, 2026, 2:30PM"], ["2026-01-15 14:30:00", "2026-01-02 14:30:00"]),
    (["15-Jan-2026", "Jan-02-2026 9:05"], ["2026-01-15 00:00:00", "2026-01-02 09:05:00"]),
    (["20260115", "20260102 14:30"], ["2026-01-15 00:00:00", "2026-01-02 14:30:00"]),
    (["2026-01-15 2:30 PM"], ["2026-01-15 14:30:00"]),
    (["Thu, 15 Jan 2026", "1st of May 2026"], ["2026-01-15 00:00:00", "2026-05-01 00:00:00"]),
    # The order of the other dates never swaps one that starts with the year.
    (["13/04/2026", "2026-04-03", "10:30 2026-04-03"],
     ["2026-04-13 00:00:00", "2026-04-03 00:00:00", "2026-04-03 10:30:00"]),
    (["13/04/2026", "20260403 14:30"], ["2026-04-13 00:00:00", "2026-04-03 14:30:00"]),
])
def test_correction_reads_complete_dates_with_time_month_names_or_no_separators(dates, expected):
    # The id column keeps the row with the empty date; the time keeps compact dates as text in the CSV.
    content = pd.DataFrame({"date": [*dates, None], "id": range(len(dates) + 1)}).to_csv(index=False).encode()
    session_id = load_csv(content, "dates.csv")["session_id"]
    llm = _mock_llm('{"action":"convert_date","column":"date"}')
    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Convert date")
    converted = get_session(session_id)["df"]["date"]
    assert [str(value) for value in converted.dropna()] == expected


@pytest.mark.parametrize(("date_format", "expected"), [
    ("DD/MM/YYYY", ["2026-04-03", "2026-05-06"]),
    ("dd.mm.yyyy hh:mm", ["2026-04-03", "2026-05-06"]),
    ("MM/DD/YYYY", ["2026-03-04", "2026-05-06"]),
])
def test_correction_applies_the_stated_date_format_to_the_column(date_format, expected):
    session_id = load_csv(b"date\n03/04/2026\n2026-05-06\n", "dates.csv")["session_id"]
    llm = _mock_llm(json.dumps({"action": "convert_date", "column": "date", "format": date_format}))
    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "Convert date, it is written day first")
    assert [row["date"].strftime("%Y-%m-%d") for row in result["preview_rows"]] == expected


REJECTED_DATES = [
    (["01/02/2026 14:30"], "ambiguous day/month order"),
    (["Jan 15 14:30"], "for example 'Jan 15 14:30'"),
    (["15-Jan-26"], "for example '15-Jan-26'"),
    (["20261315", "2026-01-02"], "for example '20261315'"),
    (["2026-01-15", "1/15/2026 25:00"], "for example '1/15/2026 25:00'"),
    (["15/01/2026 14:30 PM"], "for example '15/01/2026 14:30 PM'"),
    (["01.02.2026"], "ambiguous day/month order"),
    (["03/04/2026", "05/04/2026"], "ambiguous day/month order"),
    (["13/04/2026", "04/13/2026"], "mixes day/month and month/day"),
    (["5-7", "3-4"], "four-digit year"),
    (["Jan", "Feb"], "four-digit year"),
    (["2026-01", "2026-02-02"], "four-digit year"),
    (["13/04/26", "03/04/2026"], "four-digit year"),
    (["13/14/2026"], "could not be converted"),
    (["29/02/2026", "13/04/2026"], "could not be converted"),
    (["10:30 03/04/2026"], "ambiguous day/month order"),
    (["Jan 2026"], "for example 'Jan 2026'"),
    (["2026Q1"], "for example '2026Q1'"),
    (["today"], "for example 'today'"),
    (["2026-01-02 2026-01-03"], "for example '2026-01-02 2026-01-03'"),
    (["2026-01-02T10:00:00Z", "2026-01-02"], "could not be converted"),
]


@pytest.mark.parametrize(("dates", "message"), REJECTED_DATES)
def test_correction_rejects_dates_that_cannot_be_resolved(dates, message):
    content = pd.DataFrame({"date": dates}).to_csv(index=False).encode()
    session_id = load_csv(content, "dates.csv")["session_id"]
    session = get_session(session_id)
    original = session["df"]
    llm = _mock_llm('{"action":"convert_date","column":"date"}')
    with patch("app.llm_provider._llm_instance", llm), pytest.raises(ValidationError, match=message):
        apply_correction(session_id, "Convert date")
    assert session["df"] is original
    assert [row["date"] for row in session["preview_rows"]] == dates


_REJECTION_CSV = b"date,null_date,amount\n2026-01-02,2026-01-02,1.5\nbad,NaT,\n"
# (file, model response, error): the endpoint tests run the same cases.
REJECTED_CORRECTIONS = [
    (b"2023,2024\n1,2\n", '{"action":"rename","old_name":2023,"new_name":2024}', "already exists"),
    (b"True,id\n1,2\n", '{"action":"drop","column":true}', "column name"),
    (_REJECTION_CSV, '{"action":"rename","old_name":"amount","new_name":false}', "non-empty"),
    (_REJECTION_CSV, '```python\nconfig = {"action":"drop","column":"date"}', "Could not interpret"),
    (_REJECTION_CSV, '{"action":"rename","old_name":"missing","new_name":"x"}', "Column 'missing' not found"),
    (_REJECTION_CSV, '{"action":"drop","column":"missing"}', "Column 'missing' not found"),
    (_REJECTION_CSV, '{"action":"convert_date","column":"missing"}', "Column 'missing' not found"),
    (_REJECTION_CSV, '{"action":"fillna","column":"missing","value":0}', "Column 'missing' not found"),
    (_REJECTION_CSV, '{"action":"drop","column":[]}', "column name"),
    (_REJECTION_CSV, '{"action":"rename","old_name":"amount","new_name":[]}', "non-empty"),
    (_REJECTION_CSV, '{"action":"rename","old_name":"amount","new_name":"  "}', "non-empty"),
    (_REJECTION_CSV, '{"action":"rename","old_name":"amount","new_name":"a\\u0000b"}', "null characters"),
    (_REJECTION_CSV, '{"action":"rename","old_name":"amount","new_name":"amount"}', "already named"),
    (_REJECTION_CSV, '{"action":"rename","old_name":"amount","new_name":" DATE "}', "already exists"),
    (_REJECTION_CSV, '{"action":"convert_date","column":"date"}', "could not be converted"),
    (_REJECTION_CSV, '{"action":"convert_date","column":"null_date"}', "could not be converted"),
    (_REJECTION_CSV, '{"action":"convert_date","column":"amount"}', "could not be converted"),
    (_REJECTION_CSV, '{"action":"fillna","column":"amount","value":"unknown"}', "numeric"),
    (_REJECTION_CSV, '{"action":"fillna","column":"amount","value":[]}', "fill value"),
    (_REJECTION_CSV, '{"action":"fillna","column":"amount"}', "fill value"),
    (_REJECTION_CSV, '{"action":"fillna","column":"date","value":"unknown"}', "no empty values"),
    (_REJECTION_CSV, '{"action":"sort"}', "Unsupported correction"),
    (_REJECTION_CSV, '{"action":"unsupported","reason":"Sorting is unavailable."}', "Sorting is unavailable"),
    (_REJECTION_CSV, '{"action":"unsupported","reason":[]}', "Unsupported correction"),
    (_REJECTION_CSV, '```not valid {"action":"drop","column":"date"}```', "Could not interpret"),
    (_REJECTION_CSV, '```python\nconfig = {"action":"drop","column":"date"}\n```', "Could not interpret"),
    (_REJECTION_CSV, '{"action":"dr```text\nexample\n```op","column":"date"}', "Could not interpret"),
    (_REJECTION_CSV, 'not JSON', "Could not interpret"),
    (_REJECTION_CSV, '```json\nAn explanation: {"action":"drop","column":"date"}\n```', "Could not interpret"),
    (b"date\n03/04/2026\n", '{"action":"convert_date","column":"date","format":"%d/%m/%Y"}', "date format must be"),
    (b"date\n13/04/2026\n", '{"action":"convert_date","column":"date","format":"MM/DD/YYYY"}', "not MM/DD/YYYY"),
    (b"notes,id\n,1\n,2\n", '{"action":"convert_date","column":"notes"}', "no values to convert"),
    (b"due {date}\nbad\n", '{"action":"convert_date","column":"due {date}"}', "for example 'bad'"),
    (b"amount\n1.5\n2.5\n", '{"action":"drop","column":"amount"}', "last column"),
    ("\u00c9a,\u00e9a\n1,2\n".encode(), '{"action":"drop","column":"\u00c9A"}', "ambiguous"),
    (b"flag,id\nTrue,1\n,2\nFalse,3\n", '{"action":"fillna","column":"flag","value":0}', "requires true or false"),
    (b"flag,id\nTrue,1\n,2\nFalse,3\n", '{"action":"fillna","column":"flag","value":"no"}', "requires true or false"),
]


@pytest.mark.parametrize(("content", "response", "error"), REJECTED_CORRECTIONS)
def test_correction_rejections_keep_the_session_unchanged(content, response, error):
    session_id = load_csv(content, "data.csv")["session_id"]
    session = get_session(session_id)
    snapshot = session.copy()
    with patch("app.llm_provider._llm_instance", _mock_llm(response)), pytest.raises(ValidationError, match=error):
        apply_correction(session_id, "Update the column")
    for key in ("df", "columns_info", "preview_rows"):
        assert session[key] is snapshot[key]


def test_correction_rejects_dropping_the_last_column():
    session_id = load_csv(b"amount\n1.5\n2.5\n", "data.csv")["session_id"]
    with patch("app.llm_provider._llm_instance", _mock_llm('{"action":"drop","column":"amount"}')):
        with pytest.raises(ValidationError, match="last column"):
            apply_correction(session_id, "Remove amount")


def test_correction_rejects_a_date_conversion_that_makes_no_change():
    session_id = load_csv(b"date,amount\n2026-01-02,1\n,2\n", "data.csv")["session_id"]
    with patch("app.llm_provider._llm_instance", _mock_llm('{"action":"convert_date","column":"date"}')):
        apply_correction(session_id, "Convert date")
        with pytest.raises(ValidationError, match="made no changes"):
            apply_correction(session_id, "Convert date again")


def test_correction_does_not_overwrite_an_edit_made_while_the_model_responds():
    session_id = _make_rename_session()
    llm = MagicMock()

    def respond(_prompt):
        rename_column(session_id, "col1", "manual")
        return '{"action":"rename","old_name":"col2","new_name":"automatic"}'

    llm.invoke.side_effect = respond
    with patch("app.llm_provider._llm_instance", llm), pytest.raises(ValidationError, match="changed"):
        apply_correction(session_id, "Rename col2")
    assert list(get_session(session_id)["df"].columns) == ["manual", "col2"]


def test_correction_cannot_publish_after_the_deadline():
    session_id = _make_rename_session()
    llm = _mock_llm('{"action":"rename","old_name":"col1","new_name":"total"}')
    with patch("app.data_loader.time") as clock, patch("app.llm_provider._llm_instance", llm):
        clock.monotonic.side_effect = [8, 11]
        with pytest.raises(TimeoutError):
            apply_correction(session_id, "Rename col1", deadline=10)
    assert list(get_session(session_id)["df"].columns) == ["col1", "col2"]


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


def test_correction_allows_a_name_that_differs_only_in_non_ascii_case(read_edited_table):
    session_id = load_csv("É,b\n1,2\n".encode(), "editable.csv")["session_id"]
    llm = _mock_llm('{"action": "rename", "old_name": "b", "new_name": "é"}')

    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Rename b to é")

    assert read_edited_table(session_id) == [{"É": 1, "é": 2}]


@pytest.fixture
def stored_cells(read_edited_table):
    def read(session_id, column):
        read_edited_table(session_id)
        with closing(sqlite3.connect(get_session(session_id)["db_path"])) as conn:
            return conn.execute(f'SELECT "{column}", typeof("{column}") FROM "editable" ORDER BY rowid').fetchall()

    return read


@pytest.mark.parametrize(("value", "stored"), [(False, 0), ("false", 0), ("False", 0), (True, 1), (" true ", 1)])
def test_correction_fills_true_false_columns_without_changing_the_other_cells(stored_cells, value, stored):
    session_id = load_csv(b"flag,id\nTrue,1\n,2\nFalse,3\n", "editable.csv")["session_id"]
    assert stored_cells(session_id, "flag") == [(1, "integer"), (None, "null"), (0, "integer")]

    llm = _mock_llm(json.dumps({"action": "fillna", "column": "flag", "value": value}))
    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Fill the empty flag")

    assert stored_cells(session_id, "flag") == [(1, "integer"), (stored, "integer"), (0, "integer")]


@pytest.mark.parametrize(("value", "stored"), [(False, 0), ("false", 0), (True, 1), (" true ", 1)])
def test_correction_fills_a_nullable_boolean_column(stored_cells, value, stored):
    session_id = load_csv(b'activo\nTrue\n""\nFalse\n', "editable.csv")["session_id"]
    assert get_session(session_id)["df"]["activo"].dtype == "boolean"
    assert stored_cells(session_id, "activo") == [(1, "integer"), (None, "null"), (0, "integer")]

    llm = _mock_llm(json.dumps({"action": "fillna", "column": "activo", "value": value}))
    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "Fill the empty activo")

    assert result["columns_info"]["activo"]["dtype"] == "BOOLEAN"
    assert [row["activo"] for row in result["preview_rows"]] == [True, bool(stored), False]
    assert stored_cells(session_id, "activo") == [(1, "integer"), (stored, "integer"), (0, "integer")]


@pytest.mark.parametrize(("value", "stored"), [("N/A", ("N/A", "text")), (0, (0, "integer"))])
def test_correction_fills_a_column_without_values(stored_cells, value, stored):
    session_id = load_csv(b"notes,id\n,1\n,2\n", "editable.csv")["session_id"]
    llm = _mock_llm(json.dumps({"action": "fillna", "column": "notes", "value": value}))
    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Fill the empty notes")
    assert stored_cells(session_id, "notes") == [stored, stored]


def _load_excel_column(values):
    # pandas would write the times as text.
    workbook, content = Workbook(), io.BytesIO()
    for row in [("mixed", "id"), *((value, index) for index, value in enumerate(values))]:
        workbook.active.append(row)
    workbook.save(content)
    return load_excel(content.getvalue(), "editable.xlsx")["session_id"]


def test_correction_fills_mixed_columns_that_keep_their_stored_cells(stored_cells):
    session_id = _load_excel_column([1, "a", None])
    before = stored_cells(session_id, "mixed")
    with patch("app.llm_provider._llm_instance", _mock_llm('{"action":"fillna","column":"mixed","value":"b"}')):
        apply_correction(session_id, "Fill the empty mixed")
    assert stored_cells(session_id, "mixed") == [*before[:2], ("b", "text")]


@pytest.mark.parametrize("values", [
    [clock_time(9, 30), None],  # SQLite takes a column of times, but not a time next to text
    [2**70, "a", None],  # SQLite has no integer of this size
])
def test_correction_rejects_a_fill_that_cannot_be_stored_with_the_existing_cells(values):
    session_id = _load_excel_column(values)
    session = get_session(session_id)
    original = session["df"]
    with patch("app.llm_provider._llm_instance", _mock_llm('{"action":"fillna","column":"mixed","value":"x"}')):
        with pytest.raises(ValidationError, match="incompatible with the existing values"):
            apply_correction(session_id, "Fill the empty mixed")
    assert session["df"] is original


def test_correction_rejects_a_fill_that_changes_how_the_existing_cells_are_stored(stored_cells):
    session_id = load_csv(b"count,id\n1,1\n,2\n", "editable.csv")["session_id"]
    session = get_session(session_id)
    # Whole numbers kept as objects: a text next to them would turn them into text.
    session["df"] = original = session["df"].assign(count=pd.Series([1, None], dtype=object))
    with patch("app.llm_provider._llm_instance", _mock_llm('{"action":"fillna","column":"count","value":"x"}')):
        with pytest.raises(ValidationError, match="incompatible with the existing values"):
            apply_correction(session_id, "Fill the empty count")
    assert session["df"] is original
    assert stored_cells(session_id, "count") == [(1, "integer"), (None, "null")]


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
    '```json\nExplanation: {"action": "drop", "column": "b"}\n```',
    '```jsonc {"action": "drop", "column": "b"}```',
    'Result:\n```json\n{"action": "drop", "column": "b"}',
    '```[JSON] {"action": "drop", "column": "b"}```',
    '```(json) {"action": "drop", "column": "b"}```',
    '```application/json {"action": "drop", "column": "b"}```',
    '```**Result:** {"action": "drop", "column": "b"}```',
    '```\n**Resultado**: {"action": "drop", "column": "b"}\n```',
    '```json {#action}\n{"action": "drop", "column": "b"}\n```',
    '```{.json #resultado}\n{"action": "drop", "column": "b"}\n```',
    '```// drop {b}\n{"action": "drop", "column": "b"}\n```',
    '```json // drop {b}\n{"action": "drop", "column": "b"}\n```',
    '```jsonc // {b}\n{"action": "drop", "column": "b"}\n```',
    '```For column b: {"action": "drop", "column": "b"}```',
    '```With b removed: {"action": "drop", "column": "b"}```',
    '```json\nNew action: {"action": "drop", "column": "b"}\n```',
    '```Drop b; result: {"action": "drop", "column": "b"}```',
    '```json\n1) {"action": "drop", "column": "b"}\n```',
    '```\njson {"action": "drop", "column": "b"}\n```',
    '```json\n\u00a0{"action": "drop", "column": "b"}\n```',
    '```\r\n// drop b\r\njson\r\n{"action": "drop", "column": "b"}\r\n```',
    '```json5 {"action": "drop", "column": "b"}```',
    '```json response\n{"action": "drop", "column": "b"}\n```',
    '```[JSON]\n// drop b\n{"action": "drop", "column": "b"}\n```',
    '```A corrected action: {"action": "drop", "column": "b"}```',
    '```An updated action: {"action": "drop", "column": "b"}```',
    '```A continuación: {"action": "drop", "column": "b"}```',
    '```Column b is no longer needed: {"action": "drop", "column": "b"}```',
    '```**Column b is no longer needed**: {"action": "drop", "column": "b"}```',
    '```Drop column "b": {"action": "drop", "column": "b"}```',
    '```Here is the action for column `b`: {"action": "drop", "column": "b"}```',
    '```Step 1. Drop b. Result: {"action": "drop", "column": "b"}```',
    '```Follow-up, as the user’s request says: {"action": "drop", "column": "b"}```',
    '```json\n// drop b\nResult: {"action": "drop", "column": "b"}\n```',
    '```\nResult:\n// drop b\n{"action": "drop", "column": "b"}\n```',
    '```json\r\n// drop b\r\n\r\n{"action": "drop", "column": "b"}\r\n```',
])
def test_correction_accepts_json_in_block_with_opening_line_or_text(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm(response)

    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "Drop b")

    assert result["preview_rows"] == read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("block", [
    '```json\nWrong: {example}\n```',
    '```\nExample: {example}\n```',
    '```example: {example}```',
    '```example: {example}["action"]\n```',
    '```return{example}```',
    '```print("Example")\n# Example\n{example}\n```',
])
def test_correction_ignores_a_block_of_example_or_code(read_edited_table, block):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    example = '{"action": "drop", "column": "a"}'
    llm = _mock_llm('{"action": "drop", "column": "b"}\n' + block.replace("{example}", example))

    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]


_DROP_A = '{"action": "drop", "column": "a"}'
_DROP_B = '{"action": "drop", "column": "b"}'


@pytest.mark.parametrize("response", [
    f'{_DROP_B}\n```json\n// wrong\n{_DROP_A}\n```',
    f'{_DROP_A}\nDo not use that one, but:\n```json\n{_DROP_B}\n```',
    f'{_DROP_B}\nDo not use:\nthe old one.\n```json\n{_DROP_A}\n```',
    f'```json\n{_DROP_B}\n```\n```json\n{_DROP_A}\n```',
    f'{_DROP_B} (not {{a}})\n```Result: {_DROP_A}```',
    f'{_DROP_B}\n```Result: {_DROP_A}```\nKeep {{column}} as is.',
    f'{_DROP_B} or {_DROP_A}',
])
def test_correction_runs_none_of_two_different_actions(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


@pytest.mark.parametrize("response", [
    f'```json {{.result}}\n// drop b\n{_DROP_B}\n```',
    f'```{{.result}}\n// drop b\n{_DROP_B}\n```',
    f'```json {{#result}}\n// drop b\n{_DROP_B}\n```',
    f'```json {{.result}}\n// drop b\n{_DROP_B}\n```\n```json\n{_DROP_B}\n```',
    f'```Result: {_DROP_B}\nKeep {{column}} as is.```',
    f'```Result: {_DROP_B}.```',
    f'```Result: {_DROP_B} (only b)```',
    f'```Result: {_DROP_A}["action"]```\n{_DROP_B}',
    f'[{_DROP_B}]',
    f'Result: [{_DROP_B}] as asked.',
    f'[Result: {_DROP_B}]',
    f'{{"example": {_DROP_A},}}\n```json\n{_DROP_B}\n```',
    f'[{_DROP_A}, {{"description": "example"}}]\n```json\n{_DROP_B}\n```',
    f'{{"note": "a }} brace", "example": {_DROP_A},}}\n{_DROP_B}',
    *(f'```Result: {_DROP_A}{code}```\n{_DROP_B}' for code in (
        ' [ "action"]', " = [1]", ' + "x"', " = f(x)", " = rows[0]",
        " | x ", " | x\t", " | x\r\n", " | x;", " && x", " || drop", " >= x",
    )),
])
def test_correction_reads_the_whole_object_that_answers(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("response", [
    f'```json {{.result}}\n// drop b\n{_DROP_B}\n```\n```json\n{_DROP_A}\n```',
    f'```pass; result: {_DROP_A}```',
    f'```Result: {_DROP_A}["action"]```',
    f'```Result: {_DROP_A}.get("action")```',
    f'```Result: {_DROP_A}("action")```',
    f'```{_DROP_A}["action"]```',
    f'```"Wrong": {_DROP_A}```',
    f"```'Wrong': {_DROP_A}```",
    f'````Example`: {_DROP_A}```',
    f'```e.g.: {_DROP_A}```',
    f'```No longer apply this: {_DROP_A}```',
    f'{{"example": {_DROP_A},}}',
    f'{{"example": {_DROP_A}',
    f'[{_DROP_A}, {{"description": "example"}}]',
    f'[{_DROP_A},]',
    f'{_DROP_A} (see {{column}})\n```Result: {_DROP_B}\nKeep {{column}} as is.```',
    f'{_DROP_A} (see {{column}})\n```json\n{_DROP_A}\n{_DROP_B}\n```',
    f'```json\n{_DROP_A}\n{_DROP_B}\n```',
    *(f'```json\n{_DROP_B}{suffix}\n```' for suffix in (
        " || drop()", " + foo()", " && x.y()", " = foo(bar)", " > 5 and x", " <= drop()", " == foo()", " != bar()",
    )),
])
def test_correction_runs_nothing_from_code_examples_or_broken_json(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


@pytest.mark.parametrize("response", [
    f'{_DROP_B}\nExample only\n```[JSON] {_DROP_A}```',
    f'{_DROP_B}\nExample only\n```(json) {_DROP_A}```',
    f'{_DROP_B}\nExample only\n```application/json {_DROP_A}```',
    f'{_DROP_B}\nExample only\n```\njson {_DROP_A}\n```',
    f'```Result: {_DROP_B}```\nDo not use:\n```json\n{_DROP_A}\n```',
    f'```json\n// drop b\n{_DROP_B}\n```\nDo not use:\n```json\n{_DROP_A}\n```',
    f'{_DROP_B}\r\n**Do not use:**\r\n\r\n```json\r\n{_DROP_A}\r\n```',
    f'{_DROP_B}\n**Example only**:\n```json\n{_DROP_A}\n```',
])
def test_correction_skips_a_block_labelled_as_not_to_run(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("label", ["Do not use:", "Example only"])
def test_correction_runs_nothing_from_a_lone_labelled_block(read_edited_table, label):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(f"{label}\n```json\n{_DROP_A}\n```")):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


@pytest.mark.parametrize("introduction", [
    "Do not apply this", "Never apply this", "No change", "Don't apply", "Don’t apply", "Cannot apply this",
    "Nunca apliques esto", "Jamás ejecutes esto", "Avoid this", "Bad action", "Wrong action", "Incorrect action",
    "For example", "Por ejemplo", "An explanation", "A sample action", "A mistake", "A forbidden action",
    *(f"A correction ({word})" for word in ("do not apply", "never", "no", "example", "ejemplo", "wrong")),
])
def test_correction_rejects_a_block_introduced_as_not_to_run(read_edited_table, introduction):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(f"```{introduction}: {_DROP_A}```")):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


@pytest.mark.parametrize("response", [
    f'````json\n{_DROP_B}\n````',
    f'`````\n{_DROP_B}\n`````',
    *(f'```Keep {quote}{name}{quote} and drop b: {_DROP_B}```'
      for quote in ('"', "`") for name in ("net sales", "net.sales", "net-sales")),
    *(f'```{opening}\n{_DROP_B}\n```' for opening in (
        "json title='Correction'", "title='Correction'", "json (corrected action)", "(corrected action)",
    )),
    f"```json title='Correction'\n// drop b\n{_DROP_B}\n```",
    f'{_DROP_B}\nColumn a contains a literal {{ character.',
    f'```json\n{_DROP_B}\n```\nKeep {{column as is.',
    f'```Result: {_DROP_B}\nKeep {{column as is.```',
    f'```json\n{_DROP_B}\n```\nNote {{"number": {"1" * 4500}}}',
    f'```json\n{_DROP_B}\n```\n{"[" * 100_000}{"]" * 100_000}',
    *(f'{label}: {_DROP_A}\n{_DROP_B}' for label in (
        "Do not use", "Example only", "- Example", "**Ejemplo**", "WRONG", "Incorrect",
    )),
    *(f'{_DROP_B}\n{label}\n```json\n{_DROP_A}\n```' for label in (
        "- Example only:", "+ Example only:", "> Do not use:", "## Do not use", "• Example only", "\t DO NOT USE\t:",
    )),
])
def test_correction_keeps_the_valid_action(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("response", [
    *(f'```json\n{_DROP_A}{suffix}\n```' for suffix in (
        ' ["action"]', " ['action']", " [0]", " [-1]", " [:1]", ' | {"source": "demo"}', " & x", " ^ x", " % x", " = x", " < x", " > x", "\t+ x",
    )),
    *(f'```json ({word})\n{_DROP_A}\n```' for word in ("do not apply", "never", "no", "example", "ejemplo", "wrong")),
    f'{{"columns":"a"],"example":{_DROP_A}}}',
    f'{{"example": ], "instruction": {_DROP_A}}}',
    f'{{example: {_DROP_A}',
    f"{{'example': {_DROP_A}",
    f'Example: {_DROP_A}\nColumns: {{"columns": 2}}',
    f'- Example only:\n```json\n{_DROP_A}\n```',
    f'Not {_DROP_A}',
    f'Never: {_DROP_A}',
    "[" * 100_000 + "]" * 100_000,
    "```json\n" + '{"a":' * 100_000 + "1" + "}" * 100_000 + "\n```",
    f'{{"action": "drop", "column": "a", "n": {"1" * 4500}}}',
    f'```json\n{{"action": "drop", "column": "a", "n": {"1" * 4500}}}\n```',
    f'Not {_DROP_A} but:\n~~~\n{_DROP_B}\n~~~',
    f'Not {_DROP_A}, the column is\nExample only\n```json\n{_DROP_B}\n```',
])
def test_correction_runs_nothing_from_a_doubtful_response(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        with pytest.raises(ValidationError):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


_DENIAL_NOTES = (
    "incorrect action", "don't apply", "don’t apply", "bad action", "avoid this", "sample action", "cannot apply",
    "e.g.", "nunca", "jamás", "a mistake", "forbidden", "an explanation", "isn't right",
)
_LABELS = (
    "Example:", "Ejemplo:", "Wrong:", "Incorrect:", "For example:", "An example:", "A sample:", "Sample:",
    "Por ejemplo:", "Do not run this:", "Don't apply:", "Never use this:", "Example (do not apply):",
    "1. Example:", "2) **Example:**",
)


@pytest.mark.parametrize("response", [
    *(f'```json ({note})\n{_DROP_A}\n```' for note in _DENIAL_NOTES),
    *(f'```A correction ({note}): {_DROP_A}```' for note in _DENIAL_NOTES),
    *(f'{opening} {_DROP_A}' for opening in ("{example", "{my example:", "{example-1:", '{ // sample\n "example":',
                                             '{ /* x */ "example":')),
    f'{{example {_DROP_A}]',
    f'{_DROP_A}\nWait {{ use this instead: {_DROP_B}',
    f'{{ // cut short\n "plan": [{_DROP_A}, ',
    *(f'{label}\n```json\n{_DROP_A}\n```' for label in _LABELS),
    *(f'{label} {_DROP_A}\nColumns: {{"columns": 2}}' for label in _LABELS),
    *(f'{label}\n{_DROP_A}\nColumns: {{"columns": 2}}' for label in ("Example:", "**Example:**\n")),
    *(f'{intro}\n```{opening}\n{_DROP_B}\n```'
      for intro in (f"Do not run this: {_DROP_A}", f"For example {_DROP_A} and use:")
      for opening in ('json "corrected"', "json - corrected!", "json (corrected action)\n// drop b",
                      "(corrected action)\n// drop b")),
])
def test_correction_never_runs_a_denied_or_nested_object(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        with pytest.raises(ValidationError):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


@pytest.mark.parametrize("response", [
    *(f'```json\n{_DROP_B}\n```\n{note}' for note in (
        'Use {"column" as key.', "The {name: placeholder stays.", "A set {'a' stays.", "see [[note.",
        "Keep {[ as is", "Keep {a] as is",
    )),
    *(f'{_DROP_B}\n{label}\n```json\n{_DROP_A}\n```' for label in _LABELS),
    f'{_DROP_B}\n```json (do not apply)\n{_DROP_A}\n```',
])
def test_correction_applies_the_action_next_to_notes_and_examples(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize(("loose", "block"), [("1", "1.0"), ("0.0", "0")])
def test_correction_takes_two_spellings_of_a_number_as_one_action(stored_cells, loose, block):
    session_id = load_csv(b"a,b\n5,2\n,3\n", "editable.csv")["session_id"]
    action = '{"action": "fillna", "column": "a", "value": %s}'
    llm = _mock_llm(f"{action % loose}\n```Result: {action % block}```")

    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Fill the empty a")

    assert [value for value, _ in stored_cells(session_id, "a")] == [5, float(loose)]


@pytest.mark.parametrize(("loose", "block"), [("true", "1"), ("0", "false")])
def test_correction_tells_booleans_from_numbers(read_edited_table, loose, block):
    session_id = load_csv(b"a,b\n1,2\n,3\n", "editable.csv")["session_id"]
    action = '{"action": "fillna", "column": "a", "value": %s}'
    llm = _mock_llm(f"{action % loose}\n```Result: {action % block}```")

    with patch("app.llm_provider._llm_instance", llm):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Fill the empty a")


@pytest.mark.parametrize("opening", [
    "```json\n// corrected\n", "```\nResult: ", "```Result: ", "```// drop b\n", "```json\nExplanation: ",
])
def test_correction_never_runs_the_loose_example_of_an_introduced_block(read_edited_table, opening):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm(
        'Not {"action": "drop", "column": "a"} but:\n'
        + opening + '{"action": "drop", "column": "b"}\n```'
    )

    with patch("app.llm_provider._llm_instance", llm):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


@pytest.mark.parametrize("response", [
    'Column {"name": "b"}:\n```Result: {"action": "drop", "column": "b"}```',
    '{"action": "drop", "column": "b"}\n```Result: {"columns": 1}```',
    '{"action": "drop", "column": "b"}\n```Result: {"action": "drop", "column": "b"}```',
])
def test_correction_picks_the_action_among_loose_and_introduced_json(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        result = apply_correction(session_id, "Drop b")

    assert result["preview_rows"] == read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("opening", [
    "```\n", "```json\n", "```json ", "```javascript\n", "```application/json ", "```application/json\n",
    "```[JSON] ", "```(json) ", '```json title="action"\n', "```{.json #result}\n", "```json {#action}\n",
])
def test_correction_weighs_a_bare_block_against_loose_json(read_edited_table, opening):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    block = opening + _DROP_B + "\n```"

    with patch("app.llm_provider._llm_instance", _mock_llm(f"Not {_DROP_A} but:\n{block}")):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")
    with patch("app.llm_provider._llm_instance", _mock_llm(f"{_DROP_B}\n{block}")):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]


def test_correction_discards_a_blank_block_quickly(read_edited_table):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]
    llm = _mock_llm('{"action": "drop", "column": "b"}\n```' + " " * 50_000 + "```")

    started = time.monotonic()
    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Drop b")

    assert time.monotonic() - started < 5
    assert read_edited_table(session_id) == [{"a": 1}]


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
    '```Never run: {"action":"drop","column":"b"}```',
    '```No change: {"action":"drop","column":"b"}```',
    '```Don\'t apply: {"action":"drop","column":"b"}```',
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
    ('Result: <think>draft</think>```JSON\n{"action":"rename","old_name":2023,"new_name":2025}\n``` Done.',
     [{"2025": 1, "2024": 2}]),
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
    ("content", "separator", "columns", "rows"),
    [
        ("nombre;ciudad, país;precio\nAna;París;10\nBob;Lyon, Francia;20\n", None, ["nombre", "ciudad, país", "precio"], 2),
        ("producto;precio, EUR\nTornillo, M4;10\nTuerca;20\n", None, ["producto", "precio, EUR"], 2),
        ("id,notes; comments\n1,ok\n2,late; call back\n3,fine\n", "comma", ["id", "notes; comments"], 3),
        # The rival has rows with extra fields, or explains one only in part.
        ("producto;precio, EUR\nTornillo, M4, zinc;10\nTuerca;20\n", None, ["producto", "precio, EUR"], 2),
        ("id,notes; comments\n1,ok\n2,late; call; back\n3,fine\n", "comma", ["id", "notes; comments"], 3),
        (
            "id;nombre, apellido, alias;precio\n1;Ana;10\n2;Pérez, Juan;20\n3;Eva;30\n",
            None, ["id", "nombre, apellido, alias", "precio"], 3,
        ),
        (
            "id,name; surname; alias,price\n1,Ana,10\n2,Perez; Juan,20\n3,Eva,30\n",
            None, ["id", "name; surname; alias", "price"], 3,
        ),
        # The rival is wider than the real header, but explains no row completely.
        (
            "id;nombre, apellido, alias, apodo;precio\n1;Ana;10\n2;Pérez, Juan;20\n3;Eva;30\n",
            None, ["id", "nombre, apellido, alias, apodo", "precio"], 3,
        ),
        ("producto;precio, EUR, IVA\nTornillo, M4, zinc, inox;10\nTuerca;20\n", None, ["producto", "precio, EUR, IVA"], 2),
        # The semicolon splits the header and some row, so the comma has to be chosen.
        ("id,notes; comments\n1,ok\n2,late; call back\n", "comma", ["id", "notes; comments"], 2),
        ("id,description; details\n1,a; b\n2,c; d\n3,plain\n", "comma", ["id", "description; details"], 3),
        (
            "id,name; surname; alias,price\n1,Ana,10\n2,Perez; Juan,20\n3,Eva; Evita; E,30\n4,Luis,40\n5,Sol,50\n",
            "comma", ["id", "name; surname; alias", "price"], 5,
        ),
        (
            "id,notes; comments; followup,status\n1,late; call; tomorrow,open\n2,call; back,open\n3,ok,closed\n",
            "comma", ["id", "notes; comments; followup", "status"], 3,
        ),
        # Commas or semicolons inside values do not stop a tab.
        (
            "apellido, nombre, alias\tciudad\tedad\tnota\nPérez, Ana, Anita\tMadrid\t30\tok\nGil, Luis\tBilbao\t41\tok\n"
            "Sanz, Eva, Evi, E.\tVigo\t25\tok\nRuiz\tJaén\t33\tok\nMora\tLugo\t52\tok\n",
            None, ["apellido, nombre, alias", "ciudad", "edad", "nota"], 5,
        ),
        (
            "apellido; nombre; alias\tciudad\tedad\tnota\nPérez; Ana; Anita\tMadrid\t30\tok\nGil; Luis\tBilbao\t41\tok\n"
            "Sanz; Eva; Evi; E.\tVigo\t25\tok\nRuiz\tJaén\t33\tok\nMora\tLugo\t52\tok\n",
            None, ["apellido; nombre; alias", "ciudad", "edad", "nota"], 5,
        ),
        (
            "id, label, notes\tstatus\towner\n1, a, x\topen\tAna\n2, b\topen\tBob\n3, c, z\tclosed\tEve, archived\n",
            None, ["id, label, notes", "status", "owner"], 3,
        ),
        # The comma header is wider, but leaves some row short.
        ("producto;precio, EUR, IVA\nTornillo, M4;10\nTuerca, M5;20\n", None, ["producto", "precio, EUR, IVA"], 2),
        (
            "id;nombre, apellido, alias, apodo;precio\n1;García, Ana;10\n2;Pérez, Juan;20\n",
            None, ["id", "nombre, apellido, alias, apodo", "precio"], 2,
        ),
        (
            "id;nombre, apellido, alias, apodo;precio\n1;Ana;10\n2;a, b, c, d;20\n3;Eva;30\n",
            None, ["id", "nombre, apellido, alias, apodo", "precio"], 3,
        ),
        # The semicolon header is wider and fits one row by chance.
        (
            "id,nombre; apellido; alias; apodo,precio\n1,Ana,10\n2,a; b; c; d,20\n3,Eva,30\n",
            "comma", ["id", "nombre; apellido; alias; apodo", "precio"], 3,
        ),
        # The semicolon splits the header and some row, even if it completes none.
        (
            "id,name; surname; alias,price\n1,Perez; Juan,20\n2,Gil; Ana,30\n3,Sol; Eva,1\n4,Luis,40\n5,Sol,50\n",
            None, ["id", "name; surname; alias", "price"], 5,
        ),
        (
            "id,name; surname; alias,price\n1,Ana,10\n2,Perez; Juan,20\n3,Gil; Luis,30\n",
            None, ["id", "name; surname; alias", "price"], 3,
        ),
        # One short row does not discard a semicolon that the comma barely disputes.
        (
            "id;nombre, apellido, alias, apodo;precio\n1;Ana;10\n2;P\u00e9rez, Juan;20\n3;Eva\n",
            None, ["id", "nombre, apellido, alias, apodo", "precio"], 3,
        ),
        (
            "producto;precio, EUR, IVA\nTornillo;10\nTuerca, M4;20\nClavo\n",
            None, ["producto", "precio, EUR, IVA"], 3,
        ),
        # Only the tab leaves every row even.
        (
            "id, label, notes\tstatus\towner\n1, a\topen\tAna\n2, b\topen\tBob\n"
            "3, c, d, e\topen\tEve\n4, f, g\topen\tZoe\n",
            None, ["id, label, notes", "status", "owner"], 4,
        ),
        # A row number followed by a value that starts with digits is not a decimal comma.
        ("id,medida; nota; ref,precio\n1,10x20; ok,5\n2,30x40; no,6\n", None, ["id", "medida; nota; ref", "precio"], 2),
        ("id,nota; ref; x,precio\n1,12 Calle 3 norte; a,5\n2,14 Calle 3 sur; b,6\n", None, ["id", "nota; ref; x", "precio"], 2),
        # Nor is a fraction without a unit, or a digit and a slash inside free text.
        ("id,proporcion; notas; ref,total\n1,12/100; aprobado,5\n2,14/100; pendiente,6\n", None, ["id", "proporcion; notas; ref", "total"], 2),
        ("id,proporcion; notas; ref,total\n1,12/100 aprox; ok,5\n2,14/100 aprox; no,6\n", None, ["id", "proporcion; notas; ref", "total"], 2),
        ("id,nota; ref; x,precio\n1,12 Calle 3/ Norte; a,5\n2,14 Calle 3/ Sur; b,6\n", None, ["id", "nota; ref; x", "precio"], 2),
        ("id,nota; ref; x,precio\n1,12 ref/100; a,5\n2,14 ref/100; b,6\n", None, ["id", "nota; ref; x", "precio"], 2),
        # A power with a caret or a space before /100 only count in the unit right after the number.
        ("id,detalle; nota; ref,total\n1,12 de la tirada /100 ejemplares; ok,5\n2,14 de la tirada /100 ejemplares; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 Cartel P^3/Norte; ok,5\n2,14 Cartel P^3/Sur; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        # Short prose before /100 or a power is not a unit.
        ("id,detalle; nota; ref,total\n1,12 de cada /100 habitantes; ok,5\n2,14 en cada /100 casos; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 el lote /100 unidades; ok,5\n2,14 el lote /100 unidades; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 de la serie /100 ud; ok,5\n2,14 de la serie /100 ud; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 Ref P^3/Norte; ok,5\n2,14 Ref P^3/Sur; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        # Each limit of the short word on its own: the word list, a capitalized word and the unit after the slash.
        ("id,detalle; nota; ref,total\n1,12 de P^3/s; ok,5\n2,14 en P^3/s; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 a P^3/s; ok,5\n2,14 a P^3/s; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 Ref P^3/s; ok,5\n2,14 Ref P^3/s; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 ref P^3/Norte; ok,5\n2,14 ref P^3/Norte; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 Ver tabla /100 casos; ok,5\n2,14 Ver tabla /100 casos; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 Ref lote /100 casos; ok,5\n2,14 Ref lote /100 casos; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        # After a short word, only a short term is a unit, before /100 or a power.
        ("id,detalle; nota; ref,total\n1,12 ver tabla /100 casos; ok,5\n2,14 ver tabla /100 casos; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 ud vendidas /100 clientes; ok,5\n2,14 ud vendidas /100 clientes; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 REF LOTE /100 casos; ok,5\n2,14 REF LOTE /100 casos; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 ud tabla^2/s; ok,5\n2,14 ud tabla^2/s; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        # 'ref' is not a unit, whatever follows the slash.
        ("id,detalle; nota; ref,total\n1,12 ref P^3/Sur; ok,5\n2,14 ref P^3/Sur; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 ref P^3/Este; ok,5\n2,14 ref P^3/Este; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        # A capital 'A' is a preposition before several words or a capitalized term.
        ("id,detalle; nota; ref,total\n1,12 A la venta /100 ud; ok,5\n2,14 A la venta /100 ud; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 A P^3/s; ok,5\n2,14 A P^3/s; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 A las ventas /100 ud; ok,5\n2,14 A las ventas /100 ud; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 A los clientes /100 ud; ok,5\n2,14 A los clientes /100 ud; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,detalle; nota; ref,total\n1,12 A LA venta /100 ud; ok,5\n2,14 A LA venta /100 ud; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        # A power after a slash needs a second slash; 'm/s^2 Norte' is prose, not a unit.
        ("id,detalle; nota; ref,total\n1,12 m/s^2 Norte; ok,5\n2,14 m/s^2 Sur; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        # Nor does a power without a slash, a space before a bare /100, or a long first word.
        ("id,detalle; nota; ref,total\n1,12 P^3 Norte; ok,5\n2,14 P^3 Sur; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,nota; ref; x,precio\n1,12 ref /100; a,5\n2,14 ref /100; b,6\n", None, ["id", "nota; ref; x", "precio"], 2),
        ("id,detalle; nota; ref,total\n1,12 Tirada de sal /100g; ok,5\n2,14 Tirada de sal /100g; no,6\n", None, ["id", "detalle; nota; ref", "total"], 2),
        ("id,age,name; surname; alias\n1,30,Ana\n2,41,Perez; Juan\n", None, ["id", "age", "name; surname; alias"], 2),
        (
            "id,date,name; surname; alias\n1,2024-01-05,Ana\n2,2024-02-07,Perez; Juan\n",
            None, ["id", "date", "name; surname; alias"], 2,
        ),
        ("id,age,name; surname; alias\n1,30,Ana\n2,,Perez; Juan\n", None, ["id", "age", "name; surname; alias"], 2),
        ("id,nombre; apellido; alias,cantidad\n1,25,10\n2,Perez; Juan,20\n", None, ["id", "nombre; apellido; alias", "cantidad"], 2),
    ],
)
def test_csv_prefers_the_separator_that_explains_more_rows(content, separator, columns, rows):
    if separator:
        result = _load_after_asking(content.encode(), separator)
    else:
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
    result = _load_after_asking(b'""\na;b\nc;d\n', "comma")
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


def _correct(content, action):
    session_id = load_csv(content, "data.csv")["session_id"]
    with patch("app.llm_provider._llm_instance", _mock_llm(json.dumps(action))):
        apply_correction(session_id, "Update the column")
    return get_session(session_id)["df"]


def _dates_csv(*cells):
    return pd.DataFrame({"date": cells, "id": range(len(cells))}).to_csv(index=False).encode()


@pytest.mark.parametrize("cell", [
    "2026-04-03 10:00-12:00", "13/04/2026 10:00-12:00", "2026-04-03 10-12", "2026-04-03 10:00 - 12:00",
    "2026-04-03 10:00 PM-11:00", "2026-01-01 09:30, 11:00", "09:30 2026-01-01 11:00", "15 Jan 2026 10-12",
    "2026-04-03 9am-11", "2026-04-03 9 AM-11", "2026-04-03 9 AM -11", "2026-04-03 10 AM -12",
    "2026-04-03 10:00 -12", "2026-04-03 10:00 -12:00", "2026-04-03 10:00 -1200", "2026-04-03 10:00:00 AM -12",
    "2026-04-03 - 10:00-12:00",
])
def test_correction_rejects_more_than_one_time(cell):
    with pytest.raises(ValidationError, match="could not be converted"):
        _correct(_dates_csv(cell), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize("cell", [
    "2026-04-03 08:00-10:00", "2026-04-03 08:00-09:00", "2026-04-03 8 AM-10",
    "2026-04-03 9 AM -10", "2026-04-03 8h-10", "2026-04-03 10:00-10",
    "2026-04-03 8:00 PM-10:00", "08:00-09:00 2026-04-03", "15 Jan 2026 08:00-10:00",
    "2026-04-03 - 08:00-09:00",
])
def test_correction_rejects_intervals_whose_end_looks_like_a_negative_offset(cell):
    with pytest.raises(ValidationError, match="could not be converted"):
        _correct(_dates_csv(cell), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize("cell", ["13/04/2026 100234", "2026-04-03 100234"])
def test_correction_rejects_a_six_digit_number_after_a_date(cell):
    with pytest.raises(ValidationError, match="could not be converted"):
        _correct(_dates_csv(cell), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize(("cell", "expected"), [
    ("January 15th, 2026", "2026-01-15 00:00:00"),
    ("Thu, 15 Jan 2026", "2026-01-15 00:00:00"),
    ("1/15/2026 14:30", "2026-01-15 14:30:00"),
    ("25/12/2026 09:00", "2026-12-25 09:00:00"),
    ("Jan 15, 2026 at 2 PM", "2026-01-15 14:00:00"),
    ("2026-04-03T10", "2026-04-03 10:00:00"),
    # A time zone is kept as UTC, which is what SQLite can hold.
    ("2026-04-03 10:00:00-05:00", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03T10:00-05:00", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03 10:00 -0500", "2026-04-03 15:00:00+00:00"),
    ("03/04/2026 00:30:00+02:00", "2026-04-02 22:30:00+00:00"),
    ("2026-04-03 10:00:00-05", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03 10:00:00 AM -05:00", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03 10:00 GMT-05:00", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03T10-05", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03T100000-0500", "2026-04-03 15:00:00+00:00"),
    ("Thu Jan 15 10:00:00 2026", "2026-01-15 10:00:00"),
    ("2026-04-03 - 14:30", "2026-04-03 14:30:00"),
    ("15/01/2026 - 14:30", "2026-01-15 14:30:00"),
])
def test_correction_reads_one_time_with_its_zone(cell, expected):
    action = {"action": "convert_date", "column": "date"}
    if cell.startswith("03/04"):
        action["format"] = "DD/MM/YYYY"
    assert str(_correct(_dates_csv(cell), action)["date"][0]) == expected


@pytest.mark.parametrize(("cell", "date_format", "expected"), [
    ("Jan 5, 2026", "", "2026-01-05"),
    ("Jan 5, 2026", "MMM D, YYYY", "2026-01-05"),
    ("13/4/2026", "D/M/YYYY", "2026-04-13"),
    ("3/4/2026", "D/M/YYYY", "2026-04-03"),
    ("03/\u00a004/2026", "DD/MM/YYYY", "2026-04-03"),
])
def test_correction_reads_the_format_only_when_it_is_needed(cell, date_format, expected):
    action = {"action": "convert_date", "column": "date", "format": date_format}
    assert str(_correct(_dates_csv(cell), action)["date"][0].date()) == expected


@pytest.mark.parametrize(("dates", "date_format"), [
    (["13/04/2026", "03/04/2026"], "%m/%d/%Y"),
    (["13/04/2026", "03/04/2026"], "MM/DD/YY"),
    (["04/13/2026", "03/04/2026"], "%d/%m/%Y"),
    (["2026-03-04"], "YYYY-DD-MM"),
])
def test_correction_rejects_an_unknown_date_format_even_when_data_fixes_the_order(dates, date_format):
    action = {"action": "convert_date", "column": "date", "format": date_format}
    with pytest.raises(ValidationError, match="date format must be"):
        _correct(_dates_csv(*dates), action)


def test_correction_rejects_a_known_date_format_that_contradicts_the_data():
    action = {"action": "convert_date", "column": "date", "format": "MM/DD/YYYY hh:mm A"}
    with pytest.raises(ValidationError, match="not MM/DD/YYYY"):
        _correct(_dates_csv("13/04/2026", "03/04/2026"), action)


@pytest.mark.parametrize(("cell", "date_format", "expected"), [
    ("03/04/2026 2:30 PM", "DD/MM/YYYY hh:mm A", "2026-04-03 14:30:00"),
    ("03/04/2026 2:30 PM", "DD/MM/YYYY HH:MM AM", "2026-04-03 14:30:00"),
    ("03/04/2026 14:30", "DD/MM/YYYY HH:MM:SS.ffffff", "2026-04-03 14:30:00"),
    ("03/04/2026 10:00 AM", "DD/MM/YYYY HH:MM AM", "2026-04-03 10:00:00"),
    ("03/04/2026 10:00 AM", "DD/MM/YYYY hh:mm a", "2026-04-03 10:00:00"),
    ("03/04/2026 10:00 AM", "DD/MM/YYYY, HH:MM", "2026-04-03 10:00:00"),
    ("03/04/2026 10:00:00.500", "DD/MM/YYYY HH:MM:SS.SSS", "2026-04-03 10:00:00.500000"),
    ("03/04/2026", "DD/MM/YYYY h:mm a", "2026-04-03 00:00:00"),
])
def test_correction_reads_date_formats_with_a_time(cell, date_format, expected):
    action = {"action": "convert_date", "column": "date", "format": date_format}
    assert str(_correct(_dates_csv(cell), action)["date"][0]) == expected


@pytest.mark.parametrize(("cell", "expected"), [
    ("15/01/2026 10:00:00 p. m.", "2026-01-15 22:00:00"),
    ("2026-01-15 10:00 a. m.", "2026-01-15 10:00:00"),
    ("Thu Jan 15 10:00:00 UTC 2026", "2026-01-15 10:00:00+00:00"),
    ("Thu Jan 15 10:00:00 2026 +0000", "2026-01-15 10:00:00+00:00"),
    ("Thu Jan 15 10:00:00 +0000 2026", "2026-01-15 10:00:00+00:00"),
    ("2026-01-15 - 2 PM", "2026-01-15 14:00:00"),
    ("2026-01-15 -- 14:30", "2026-01-15 14:30:00"),
    ("Jan 15 10:00 2026", "2026-01-15 10:00:00"),
    ("2026-01-15 10:00-05:00", "2026-01-15 15:00:00+00:00"),
    ("2026-04-03 10:00-03:00", "2026-04-03 13:00:00+00:00"),
    ("2026-04-03 10:00 -03:00", "2026-04-03 13:00:00+00:00"),
    ("2026-04-03 2:30 p. m.", "2026-04-03 14:30:00"),
    ("2026 - 04 - 03", "2026-04-03 00:00:00"),
    ("2026. 04. 03.", "2026-04-03 00:00:00"),
    ("2026-04-03 10:00 -03", "2026-04-03 13:00:00+00:00"),
    ("2026-04-03 -14:30", "2026-04-03 14:30:00"),
    ("2026-04-03-10:00", "2026-04-03 10:00:00"),
    ("15/01/2026-14:30", "2026-01-15 14:30:00"),
    ("2026-04-03 10h30", "2026-04-03 10:30:00"),
    ("2026-04-03 at 14h", "2026-04-03 14:00:00"),
    ("14:30 on 2026-04-03", "2026-04-03 14:30:00"),
    ("Fri Apr 03 14:30:00 UTC 2026", "2026-04-03 14:30:00+00:00"),
    ("15Jan2026", "2026-01-15 00:00:00"),
    ("'2026-01-15'", "2026-01-15 00:00:00"),
    ("2026-01-15;", "2026-01-15 00:00:00"),
    ("January 2026 15", "2026-01-15 00:00:00"),
    ("2026-01-15 -05:00", "2026-01-15 05:00:00"),
    ("Thu Jan 15 10:00:00 2026", "2026-01-15 10:00:00"),
    ("15/01/2026 - 10:00", "2026-01-15 10:00:00"),
    ("2026-01-15 - 10:00", "2026-01-15 10:00:00"),
    ("Jan 5 2026 14h30", "2026-01-05 14:30:00"),
    ("2026-01-15 10h", "2026-01-15 10:00:00"),
    ("2026-01-15, 10:00:00 AM UTC+02:00", "2026-01-15 08:00:00+00:00"),
    ("2026-04-03 10:00 -05:00", "2026-04-03 15:00:00+00:00"),
    ("13/04/2026 10:00 -05:00", "2026-04-13 15:00:00+00:00"),
    ("2026-04-03T10:00 -05:00", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03 10:00 AM -05:00", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03 10 AM -0500", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03 10 AM -05:00", "2026-04-03 15:00:00+00:00"),
    ("2026-04-03 10:00 -0500", "2026-04-03 15:00:00+00:00"),
])
def test_correction_accepts_complete_dates_with_one_time(cell, expected):
    action = {"action": "convert_date", "column": "date"}
    assert str(_correct(_dates_csv(cell), action)["date"][0]) == expected


def test_correction_reads_a_compact_date_with_time_as_text():
    action = {"action": "convert_date", "column": "date"}
    converted = _correct(_dates_csv("20260115143000", "2026-01-02"), action)["date"]
    assert [str(value) for value in converted] == ["2026-01-15 14:30:00", "2026-01-02 00:00:00"]


@pytest.mark.parametrize("cell", [
    "2026-04-03 10:00 -05:00",
    "13/04/2026 10:00 -05:00",
    "2026-04-03T10:00 -05:00",
    "2026-04-03 10:00 AM -05:00",
    "2026-04-03 10 AM -0500",
    "2026-04-03 10 AM -05:00",
])
def test_correction_fills_a_zone_date_with_a_negative_offset(cell):
    session_id = load_csv(_dates_csv("2026-01-02 10:00:00+00:00", None), "dates.csv")["session_id"]
    llm = _mock_llm('{"action":"convert_date","column":"date"}')
    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(session_id, "Convert date")
    llm = _mock_llm(json.dumps({"action": "fillna", "column": "date", "value": cell}))
    with patch("app.llm_provider._llm_instance", llm):
        result = apply_correction(session_id, "Fill the empty date")
    expected = "2026-04-13 15:00:00+00:00" if cell.startswith("13/") else "2026-04-03 15:00:00+00:00"
    assert str(result["preview_rows"][1]["date"]) == expected


def test_correction_compact_date_error_names_the_invalid_value():
    with pytest.raises(ValidationError, match="for example '0'"):
        _correct(_dates_csv(20260115, 0), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize(("cell", "date_format", "message"), [
    ("03/\u00a004/2026", None, "ambiguous day/month order"),
    ("03/04/2026", "DD/MM/YYYY or MM/DD/YYYY", "date format must be"),
])
def test_correction_does_not_guess_the_order(cell, date_format, message):
    with pytest.raises(ValidationError, match=message):
        _correct(_dates_csv(cell), {"action": "convert_date", "column": "date", "format": date_format})


@pytest.mark.parametrize("cells", [(20260115, 20260102), (20260115, None, 20260102)])
def test_correction_converts_columns_of_compact_date_numbers(cells):
    converted = _correct(_dates_csv(*cells), {"action": "convert_date", "column": "date"})["date"]
    assert [str(value.date()) for value in converted.dropna()] == ["2026-01-15", "2026-01-02"]


@pytest.mark.parametrize("name", ["rename", "drop"])
def test_correction_selects_a_blank_header_by_its_exact_name(name):
    action = {"action": name, "column": " ", "old_name": " ", "new_name": "city"}
    df = _correct(b" ,price\nA,1\n", action)
    assert list(df.columns) == (["city", "price"] if name == "rename" else ["price"])


def test_correction_rejects_an_empty_column_fill_that_sqlite_cannot_hold():
    action = {"action": "fillna", "column": "notes", "value": 9223372036854775808}
    with pytest.raises(ValidationError, match="incompatible"):
        _correct(b"notes,id\n,1\n,2\n", action)


def test_correction_prompt_shows_a_date_fill_with_its_format():
    llm = _mock_llm('{"action":"drop","column":"col2"}')
    with patch("app.llm_provider._llm_instance", llm):
        apply_correction(_make_rename_session(), "Drop col2")
    prompt = llm.invoke.call_args.args[0]
    assert any('"fillna"' in line and '"format"' in line for line in prompt.splitlines())


def test_correction_reads_plain_json_with_backticks_in_a_value():
    df = _correct(b"a,b\n1,2\n", {"action": "rename", "old_name": "a", "new_name": "x ``` y"})
    assert list(df.columns) == ["x ``` y", "b"]


@pytest.mark.parametrize(("cell", "expected"), [
    ("2026-01-15 00:00:00-05:00", "2026-01-15 05:00:00"),
    ("2026-01-15 00:00:00 -0300", "2026-01-15 03:00:00"),
    ("2026-01-15T00:00:00.000-03:00", "2026-01-15 03:00:00"),
    ("20260115T000000-0500", "2026-01-15 05:00:00"),
    ("2026-01-15 05:00:00-05:00", "2026-01-15 10:00:00"),
    ("2026-04-03T03:30-03:00", "2026-04-03 06:30:00"),
    ("2026-04-03T08:00-10:00", "2026-04-03 18:00:00"),
    ("2026-04-03T10:00-12:00", "2026-04-03 22:00:00"),
    ("2026-04-03 10:00:00-10:00", "2026-04-03 20:00:00"),
    ("2026-04-03 00:00:00-11:00", "2026-04-03 11:00:00"),
    ("2026-04-03 00:00:00-12", "2026-04-03 12:00:00"),
    ("2026-01-15 3:00 PM -0500", "2026-01-15 20:00:00"),
    ("2026-04-03 5:00 PM -0500", "2026-04-03 22:00:00"),
])
def test_correction_reads_negative_offsets_of_timestamps_at_any_hour(cell, expected):
    converted = _correct(_dates_csv(cell), {"action": "convert_date", "column": "date"})["date"]
    assert str(converted[0]) == f"{expected}+00:00"


@pytest.mark.parametrize("cell", [
    # Intervals.
    "2026-04-03 22:00-06:00", "2026-04-03 23:00-07", "2026-04-03 18:00-02:00", "2026-04-03 9 PM-05:00",
    "2026-04-03 17h-0900", "2026-04-03 12:00-02:00", "2026-04-03 9:00-05:00", "2026-04-03 14:00-10:00",
    "2026-04-03 10:00-09:30", "2026-04-03 22:00-06:15", "2026-04-03 12:00-01:00", "2026-04-03 11 AM-01:00",
    "2026-04-03 14:00-10", "2026-04-03 10:00-10:00", "2026-04-03 05:00-0500",
    "2026-04-03 12:00 -12:00", "2026-04-03 04:00 -05",
    # A space does not tell an offset from an interval when the hour is not later than the offset.
    "2026-04-03 00:00 -05:00", "2026-04-03 02:15 -03:00", "2026-04-03 04:00 -05:00",
    "2026-04-03 05:00 -05:00", "2026-04-03 08:00 -11:00", "2026-04-03 08:30 -11:30",
    # Not an offset that exists.
    "2026-04-03T12:00+5:60", "2026-01-15 10:00+5:60", "2026-01-15 10:00+5:75",
    "2026-01-15 10:00 GMT+5:60", "2026-04-03 12:00 GMT+5:99",
    # An offset after 'h' or AM/PM needs its minutes.
    "2026-04-03 11 AM -01", "2026-04-03 14h -05",
    # Numbers that are not a time or a whole time zone.
    "2026-04-03 -05", "2026-04-03 -10", "2026-04-03-10", "15/01/2026-05", "13/04/2026 -0300",
    "2026-04-03 10:00 +1", "2026-01-15 10:00 +2", "2026-01-15 10:00 UTC+2", "2026-01-15 10:00 GMT+2", "2026-01-15 10:00 AM GMT+2", "2026-01-15 14h UTC+2",
])
def test_correction_does_not_store_an_interval_or_a_loose_number_as_a_time(cell):
    with pytest.raises(ValidationError, match="could not be converted"):
        _correct(_dates_csv(cell), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize("cells", [
    ("2026-04-03 10:00-05:00", "2026-04-04 05:00-05:00"),
    ("2026-04-03 10:00-05:00", "2026-04-04 22:00-05:00"),
    ("2026-01-03 10:00 -05:00", "2026-01-04 04:00 -05:00"),
    ("2026-01-03 12:00 -11:00", "2026-01-04 08:00 -11:00"),
    ("2026-01-03 10 AM -05:00", "2026-01-04 04 AM -05:00"),
    ("2026-01-03 10h -05:00", "2026-01-04 04h -05:00"),
])
def test_correction_checks_the_offset_of_every_cell(cells):
    for column in (cells, cells[::-1]):
        with pytest.raises(ValidationError, match="could not be converted"):
            _correct(_dates_csv(*column), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize("cells", [
    ("2026-04-03T12:00+6:00", "2026-04-04T12:00+5:60"),
    ("2026-04-03 12:00 +6:00", "2026-04-04 12:00 +5:60"),
])
def test_correction_checks_a_one_digit_offset_in_every_cell(cells):
    for column in (cells, cells[::-1]):
        with pytest.raises(ValidationError, match="could not be converted"):
            _correct(_dates_csv(*column), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize(("cell", "expected"), [
    ("Jan 15, 10:00 2026", "2026-01-15 10:00:00"),
    ("Jan 15th 10:00 2026", "2026-01-15 10:00:00"),
    ("Jan 15 2:30 PM 2026", "2026-01-15 14:30:00"),
    ("2026-01-15 - 14h", "2026-01-15 14:00:00"),
])
def test_correction_reads_each_way_of_writing_one_time(cell, expected):
    assert str(_correct(_dates_csv(cell), {"action": "convert_date", "column": "date"})["date"][0]) == expected


@pytest.mark.parametrize("date_format", [
    "DD MMM YYYY", "YYYY-MM-DD HH:MM", "DD/MM/YYYY hh:mm AM/PM", "DD/MM/YYYY HH'h'MM",
])
def test_correction_reads_each_stated_format_of_a_day_month_column(date_format):
    action = {"action": "convert_date", "column": "date", "format": date_format}
    assert str(_correct(_dates_csv("13/04/2026 2:30 PM"), action)["date"][0]) == "2026-04-13 14:30:00"


@pytest.mark.parametrize(("cell", "date_format"), [
    ("2026-04-03", "%Y-%m-%d"),
    ("2026-04-03", "ISO 8601"),
    ("2026-04-03", "AAAA-MM-DD (año, mes, día)"),
    ("2026-04-03", "uuuu-MM-dd"),
    ("2026-04-03", "uuuuMMdd"),
    ("2026-04-03", "A\u00f1o-Mes-D\u00eda"),
    ("2026-04-03", "Year-Month-Day"),
    ("2026-04-03", "y-M-d"),
    ("2026-04-03", "YYYY-MM-DD[T]HH:mm:ss[Z]"),
    (20260403, "YYYYMMDD"),
    ("2026-Apr-03", "YYYY-MMM-DD"),
    ("03-Apr-2026", "DD-Mon-YYYY"),
    ("April 3rd, 2026", "MMMM Do, YYYY"),
    ("Friday, April 3, 2026", "dddd, MMMM D, YYYY"),
])
def test_correction_ignores_an_unknown_format_without_a_day_month_order(cell, date_format):
    action = {"action": "convert_date", "column": "date", "format": date_format}
    assert str(_correct(_dates_csv(cell), action)["date"][0].date()) == "2026-04-03"


@pytest.mark.parametrize(("cell", "date_format", "expected"), [
    ("2026-03-04", "%F", "2026-03-04 00:00:00"),
    ("2026-03-04", "RFC 3339", "2026-03-04 00:00:00"),
    ("2026-03-04", "JJJJ-MM-TT", "2026-03-04 00:00:00"),
    ("2026-03-04", "Anio-Mes-Dia", "2026-03-04 00:00:00"),
    ("2026-03-04", "date", "2026-03-04 00:00:00"),
    ("2026-03-04", "datetime", "2026-03-04 00:00:00"),
    ("2026-03-04", "mixed", "2026-03-04 00:00:00"),
    ("2026-03-04", "auto", "2026-03-04 00:00:00"),
    ("2026-03-04", "%d/%m/%Y", "2026-03-04 00:00:00"),
    ("2026-03-04", "%m/%d/%Y", "2026-03-04 00:00:00"),
    ("2026-03-04", "DD/MM/AAAA", "2026-03-04 00:00:00"),
    ("2026-03-04", "dd-mm-aaaa", "2026-03-04 00:00:00"),
    (20260304, "date", "2026-03-04 00:00:00"),
    ("2026-03-04 10:00:00", "timestamp", "2026-03-04 10:00:00"),
    ("2026-03-04", "YMD", "2026-03-04 00:00:00"),
    ("2026-03-04", "Year-Month-Day", "2026-03-04 00:00:00"),
    ("2026-03-04", "año-mes-día", "2026-03-04 00:00:00"),
    ("2026-03-04", "año/mes/día", "2026-03-04 00:00:00"),
    ("2026-03-04", "Y-m-d", "2026-03-04 00:00:00"),
    ("2026-03-04", "YY-MM-DD", "2026-03-04 00:00:00"),
    ("2026-04-25", "YMD", "2026-04-25 00:00:00"),
    ("2026-04-03", "AAAA-MM-DD", "2026-04-03 00:00:00"),
    ("Apr 3 2026", "mes y día, año", "2026-04-03 00:00:00"),
    ("Apr 3 2026", "month day year date", "2026-04-03 00:00:00"),
    ("2026 03 04", "Año-Mes-Día", "2026-03-04 00:00:00"),
    ("2026 - 03 - 04", "Year-Month-Day", "2026-03-04 00:00:00"),
    ("2026. 03. 04", "Year-Month-Day", "2026-03-04 00:00:00"),
    (20260304, "YMD", "2026-03-04 00:00:00"),
    # '_' separates letters, and the letters of the time may touch those of the date.
    *[("2026-03-04", date_format, "2026-03-04 00:00:00") for date_format in (
        "Y_M_D", "y_m_d", "ymd_HMS", "YmdHMS", "YMDHMS",
    )],
    # Each name of a field is enough by itself.
    *[("2026-03-04", date_format, "2026-03-04 00:00:00") for date_format in (
        "year", "month", "day", "mes", "dia", "d\u00eda", "a\u00f1o", "anio", "uuuu", "ISO 8601", "time",
        "yyyyMMddTHHmmss", "AAAAMMDDThhmm", "JJJJMMTTThhmm",
    )],
    # The last letter of 'day' is not the year.
    ("2026-03-04", "day dd, month mm, year yyyy", "2026-03-04 00:00:00"),
    ("2026-03-04", "yyyy-mm-dd (day dd, month mm)", "2026-03-04 00:00:00"),
    ("2026-03-04", "day_dd month_mm year_yyyy", "2026-03-04 00:00:00"),
    # The month comes before the day, or the word only holds the letters of a day.
    *[("2026-03-04", date_format, "2026-03-04 00:00:00") for date_format in (
        "year, then the month, then the day of that month", "year, month and date; not day/month",
        "a\u00f1o, mes y d\u00eda del mes", "yyyy, mm, day of the month", "year mediante mes",
        "year, today's month", "year, dated by month", "yyyy-mm-dd at midnight", "yyyy-mm-dd (dia dd mm)",
        "yyyy-M-d (date, month first)", "YYYY-M-D date, month before day", "year date, month first",
        "A\u00f1o (date) - Mes - D\u00eda", "year-M-D, date in a comma separated file",
        "year, then the day of the month", "year date, comma separated", "year date in summer",
        "year date, mesa", "a\u00f1o, luego el d\u00eda del mes",
        "year, then the day of that month", "a\u00f1o, luego el d\u00eda de ese mes",
        "Year (date) / Month / Day", "year, then the day of month", "year, then the date of the month",
        "year, then the date of month", "year, then the date of that month",
        "year, month before the day", "year, month before date", "a\u00f1o, mes antes del d\u00eda",
        "a\u00f1o, mes antes que el d\u00eda", "a\u00f1o, mes primero; d\u00eda despu\u00e9s",
    )],
    # Repeated time letters touch the date, and the time may be shorter than hours, minutes and seconds.
    *[("2026-03-04", date_format, "2026-03-04 00:00:00") for date_format in (
        "yymmddHHmmss", "ymdH", "ymdHM",
    )],
    # A lone 'a' or 'y' in a sentence is an article or a conjunction, not the year.
    *[("2026-03-04", date_format, "2026-03-04 00:00:00") for date_format in (
        "a date with y m d", "It is a date: year then month then day", "a day in 2026, y-m-d",
        "y, the date is month then day", "a\u00f1o-mes-d\u00eda, y el d\u00eda y el mes sin ceros",
        "a\u00f1o-mes-d\u00eda, con ceros a la izquierda en el d\u00eda y en el mes",
        "a\u00f1o, mes y d\u00eda; el mes con dos cifras", "ISO: a\u00f1o, mes y d\u00eda, con ceros en el mes",
        "AAAA-MM-DD, a\u00f1o, mes y d\u00eda con ceros en mes", "yyyy-MM-dd (a date with month)",
        "yyyy-MM-dd, a date with a two-digit month", "ISO 8601, a date with the month in digits",
        "year, update the month and day",
    )],
    # A note after the date label can still put the month before the day.
    *[("2026-03-04", date_format, "2026-03-04 00:00:00") for date_format in (
        "year date (M/D)", "yyyy date (M-d)", "year date: m then d", "year date: m then day",
        "year date: m then date", "year date, month first", "year date, month before day",
        "year date, month before the day", "year date, month before date", "year date, month - date",
        "year date, am",
        "a\u00f1o date, mes antes del d\u00eda", "a\u00f1o date, mes luego d\u00eda", "a\u00f1o date, mes primero",
    )],
    # The month in the format can be a directive or a name, even inside a longer word.
    *[("2026-April-03", date_format, "2026-04-03 00:00:00") for date_format in (
        "%Y-%b-%d (month name)", "%Y-%B-%d (month name)", "yyyy-LLL-dd (month name)",
        "yyyy-LLLL-dd (month name)",
    )],
    *[("2026-03-04", date_format, "2026-03-04 00:00:00") for date_format in (
        "year, luego dia del mes", "year, luego dia de ese mes", "yyyy-M-d (day and month in numeric form)",
    )],
    # 'do' in 'do not' is not the day field.
    *[("2026-03-04", date_format, "2026-03-04 00:00:00") for date_format in (
        "year in four digits, do not swap the month and day",
        "year in four digits (do not assume the month is two digits)",
        "year, then do not swap the month and day", "y, do not swap the month and day",
    )],
    # The month-day note keeps its spaces optional.
    ("2026-03-04", "A\u00f1o (date) - Mes- D\u00eda", "2026-03-04 00:00:00"),
    ("2026-03-04", "Year (date) / Month /Day", "2026-03-04 00:00:00"),
])
def test_correction_accepts_a_year_month_day_format_it_does_not_parse(cell, date_format, expected):
    action = {"action": "convert_date", "column": "date", "format": date_format}
    assert str(_correct(_dates_csv(cell), action)["date"][0]) == expected


@pytest.mark.parametrize("date_format", ["%b %d, %Y %H:%M:%S.%f", "fecha de la planilla"])
def test_correction_does_not_take_a_second_fraction_for_a_compact_date(date_format):
    cell = "Apr 4, 2026 10:00:00.12345678"
    action = {"action": "convert_date", "column": "date", "format": date_format}
    value = _correct(_dates_csv(cell), action)["date"][0]
    assert value.strftime("%Y-%m-%d %H:%M:%S.%f") == "2026-04-04 10:00:00.123456"


def test_correction_accepts_a_date_format_at_the_length_limit():
    action = {"action": "convert_date", "column": "date", "format": "date" + " " * 196}
    assert str(_correct(_dates_csv("2026-03-04"), action)["date"][0].date()) == "2026-03-04"


@pytest.mark.parametrize("date_format", ["a d " * 100, "date " * 50])
def test_correction_rejects_an_overlong_date_format(date_format):
    action = {"action": "convert_date", "column": "date", "format": date_format}
    with pytest.raises(ValidationError, match="date format must be"):
        _correct(_dates_csv("2026-03-04"), action)


@pytest.mark.parametrize("cell", [
    "2026-01-15 10:00 UTC+02", "2026-01-15 10:00 UTC +02", "2026-01-15 10:00 GMT+0200", "2026-01-15 10:00 UTC+02:00",
])
def test_correction_keeps_the_sign_of_an_offset_written_after_utc_or_gmt(cell):
    # The second format of the column makes pandas read the values one by one.
    for cells in ((cell,), (cell, "Jan 16, 2026 10:00 +02:00")):
        converted = _correct(_dates_csv(*cells), {"action": "convert_date", "column": "date"})["date"]
        assert str(converted[0]) == "2026-01-15 08:00:00+00:00"


@pytest.mark.parametrize("cell", [
    "2026-04-03 8:00 PM -10:00", "2026-04-03 11:00:00 PM-12:00", "2026-04-03 3:00 PM -05:00",
    "2026-04-03 08:00:00 Z-11", "2026-04-03 08:00:00 Z-12", "2026-04-03 08:00:00 Z -11",
    "2026-04-03 9 PM-0500", "2026-04-03T10:00:00-05:60", "2026-04-03T10:00:00-05:75",
])
def test_correction_rejects_a_suffix_that_is_not_surely_an_offset(cell):
    with pytest.raises(ValidationError, match="could not be converted"):
        _correct(_dates_csv(cell), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize(("cell", "expected"), [
    ("2026-04-03 18:00-0400", "2026-04-03 22:00:00"),
    ("2026-04-03 12:30 AM -0500", "2026-04-03 05:30:00"),
    ("2026-04-03 12:30 AM -05:00", "2026-04-03 05:30:00"),
    ("2026-04-03 12:30 AM UTC-05:00", "2026-04-03 05:30:00"),
    ("2026-04-03 3:00 PM GMT-05:00", "2026-04-03 20:00:00"),
    ("2026-04-03 3 PM -0500", "2026-04-03 20:00:00"),
    ("2026-04-03 3:00 PM-0500", "2026-04-03 20:00:00"),
    ("2026-04-03 00:00 -0500", "2026-04-03 05:00:00"),
    ("2026-04-03 04:00 -0500", "2026-04-03 09:00:00"),
    # A morning 'HH:00' is read with its offset.
    ("2026-04-03 09:00-05:00", "2026-04-03 14:00:00"),
    ("2026-04-03 10:00-02:00", "2026-04-03 12:00:00"),
    ("2026-04-03 11:00-01:00", "2026-04-03 12:00:00"),
    ("2026-04-03 3:00 PM UTC-05:00", "2026-04-03 20:00:00"),
    ("2026-04-03 03:00 UTC-05", "2026-04-03 08:00:00"),
    ("2026-04-03 03:00 GMT-05", "2026-04-03 08:00:00"),
    ("2026-04-03t00:00-05:00", "2026-04-03 05:00:00"),
    ("2026-04-03T10:00:00-0330", "2026-04-03 13:30:00"),
    ("2026-04-03T10:30-0945", "2026-04-03 20:15:00"),
    ("2026-04-03T10:30-09:45", "2026-04-03 20:15:00"),
    ("2026-04-03 09:00 AM -05:45", "2026-04-03 14:45:00"),
    ("2026-04-03 10:00 -1100", "2026-04-03 21:00:00"),
    ("2026-04-03T12:00+5:00", "2026-04-03 07:00:00"),
    ("2026-01-15 10:00+5:30", "2026-01-15 04:30:00"),
    ("2026-01-15 10:00+2", "2026-01-15 08:00:00"),
    ("2026-01-15 10:00:00+2", "2026-01-15 08:00:00"),
    ("2026-01-15 10:00:00.000+2", "2026-01-15 08:00:00"),
    ("2026-01-15 10:00:00.5+2", "2026-01-15 08:00:00.500000"),
    ("2026-01-15T10:00:00.000+2", "2026-01-15 08:00:00"),
    ("2026-04-03T10:00:00-04:20", "2026-04-03 14:20:00"),
    ("2026-04-03 10:00:00 -05:15", "2026-04-03 15:15:00"),
    ("2026-04-03T10:30-09:15", "2026-04-03 19:45:00"),
    ("2026-04-03T10:00:00-00:01", "2026-04-03 10:01:00"),
    ("2026-04-03T10:00:00-05:59", "2026-04-03 15:59:00"),
])
def test_correction_reads_an_explicit_offset_whatever_the_clock_hour(cell, expected):
    converted = _correct(_dates_csv(cell), {"action": "convert_date", "column": "date"})["date"]
    assert str(converted[0]) == f"{expected}+00:00"


@pytest.mark.parametrize("cells", [
    ("Jan 15 14:00 2026 -11:00", "Jan 16 08:00 2026 -11:00"),
    ("14:00 2026-01-15 -11:00", "08:00 2026-01-16 -11:00"),
])
def test_correction_checks_an_offset_that_follows_the_date_in_every_cell(cells):
    for column in (cells, cells[::-1]):
        with pytest.raises(ValidationError, match="could not be converted"):
            _correct(_dates_csv(*column), {"action": "convert_date", "column": "date"})


@pytest.mark.parametrize(("cell", "date_format"), [
    ("2026-3-4", "YYYY-D-M"),
    ("2026 - 03 - 04", "YYYY - DD - MM"),
    ("2026-03-04", "%Y-%d-%m"),
    ("2026-03-04", "AAAA-DD-MM"),
    ("2026-03-04", "Year-Day-Month"),
    (20260304, "YYYYDDMM"),
    *[
        (cell, date_format)
        for cell in (20260304, "20260304", "2026 03 04", "2026 - 03 - 04", "2026. 03. 04")
        for date_format in ("Year-Day-Month", "A\u00f1o-D\u00eda-Mes", "YDM")
    ],
    ("2026/03/04", "Year-Day-Month"),
    ("20260304 14:30", "YDM"),
    ("20260304T143000", "YDM"),
    ("20260304143000", "YDM"),
    *[("2026-03-04", date_format) for date_format in (
        "YearDayMonth", "AnioDiaMes", "Y D M", "Y - D - M", "Y, D, M", "JJJJTTMM", "AAAA-JJ-MM",
        "%Y-%e-%m", "yyyy-Do-MMMM", "year then day then month",
        "Y_D_M", "ydm_HMS", "YDMHMS", "YY-DD-MM", "AA-DD-MM", "uuuu-dd-MM", "jjjj-dd-mm",
        "Anio-Dia-Mes", "A\u00f1o-Dia-Mes", "yyyy-tt-mm",
        "%Y %d %B", "%Y %d %b", "%Y, %d %B", "%Y %e %m", "%Y%e%m", "%y %e %m", "%Y %e. %m", "%Y (%e/%m)",
        "%Y then %d then %m",
        # A lone 'a' or 'j' is also the year, and 't' the day.
        "a_d_m", "A_D_M", "A_DD_MM", "j_t_m", "a_t_m", "y_t_m", "adm_HMS", "admHMS", "jttmm_HMS", "ytm_HMS",
        # Words between the year, the day and the month, or another name for the day.
        "a\u00f1o, luego d\u00eda, luego mes", "Year, then the day, then the month",
        "a\u00f1o seguido del d\u00eda y el mes", "AAAA-GG-MM", "year then the day then month", "year/date/month",
        "yyyy, day, mm", "anio, dia, mes", "yyyy luego date luego mm",
        "%Y, then the day, then the month", "%Y luego %d luego %m", "YY, then the day, then the month",
        "uuuu, luego d\u00eda, luego mes", "jjjj luego gg luego mm", "y, luego d\u00eda, luego mes",
        "y-Do-MMMM", "Y-%e-%m", "y/day/month", "y.%e.%m",
        # A later day, or 'of the' about something else, does not tell the order.
        "year, then the day, then the month of the date", "Year, then the day and then the month. Date only.",
        "a\u00f1o, luego d\u00eda, luego mes (formato de fecha, sin d\u00eda de la semana)",
        "y-Do-MMMM date", "y/day/month date", "a\u00f1o, luego d\u00eda y n\u00famero del mes",
        "year, then the day, then the months", "a\u00f1o, luego d\u00eda, luego meses",
        # A lone 'y' joined to the day, whatever stands for the month.
        "y-d-LLL", "y-Do-LLLL", "y/day", "y.%e", "y_d_LLL",
        # 'day of the month' is the day, and the month may still follow it.
        "year, then the day of the month, then the month", "year, then the date of the month, then the month",
        "a\u00f1o, luego el d\u00eda del mes, luego el mes", "a\u00f1o, luego el d\u00eda de ese mes, luego el mes",
        # 'before' about the time says nothing about the day and the month.
        "year, then the day, then the month before the time", "a\u00f1o, luego d\u00eda, luego mes antes de la hora",
        # A later note does not undo the day already placed before the month.
        "a\u00f1o, luego d\u00eda, luego mes - d\u00eda y mes con dos cifras",
        "year, then the day, then the month - day and month with two digits",
        "year, then the day, then the month first", "a\u00f1o, luego d\u00eda, luego mes primero",
        "year, then the day, then the month before day names", "year date, month before days",
        "year date, month firstly", "year date, month - days", "year date: m then days",
        # Plurals and compounds still name the year and the month.
        "years first, then the day, then the month", "los a\u00f1os, luego el d\u00eda, luego el mes",
        "year, then the day, then the monthname",
        # Compact fields with a lone 'y' and a time after the month.
        "yDMTHHmmss", "yDDmTHHmmss", "y__%e__%b", "y--d-LLL", "y._d.LLL", "y -d-LLL", "y- d-LLL",
        "y -d", "y- d", "y, day, month", "y, then day, month",
        # Each year, day and month spelling is enough by itself.
        "%y luego el d\u00eda luego el mes", "aa luego el d\u00eda luego el mes", "j luego el d\u00eda luego el mes",
        "year, luego %d, luego mes", "year, luego %e, luego mes", "year, luego %d, luego mmm",
        "year, luego jj, luego mes", "year, luego tt, luego mes", "year, luego dd, luego mes",
        "year, luego d, luego mes", "year, luego d\u00eda, luego mm", "year, luego d\u00eda, luego mmmm",
        "year, luego d\u00eda, luego %m", "year, luego do, luego mes", "y, do, month",
        "year, then the do, then the month",
    )],
])
def test_correction_rejects_an_unknown_format_with_the_day_after_the_year(cell, date_format):
    with pytest.raises(ValidationError, match="date format must be"):
        _correct(_dates_csv(cell), {"action": "convert_date", "column": "date", "format": date_format})


def test_correction_rejects_a_column_with_a_day_first_format_and_a_compact_datetime():
    with pytest.raises(ValidationError, match="date format must be"):
        _correct(
            _dates_csv("20260304143000", "Apr 5, 2026"),
            {"action": "convert_date", "column": "date", "format": "Year-Day-Month"},
        )


def test_correction_removes_gmt_before_a_negative_offset_in_a_mixed_column():
    cells = ("2026-04-03 10:00 GMT-0500", "Apr 4, 2026 10:00 -05:00")
    converted = _correct(_dates_csv(*cells), {"action": "convert_date", "column": "date"})["date"]
    assert [str(value) for value in converted] == ["2026-04-03 15:00:00+00:00", "2026-04-04 15:00:00+00:00"]


@pytest.mark.parametrize("cell", ["2026-03-03", "2026 - 3 - 03", "20260303", "20260303 10:00"])
def test_correction_ignores_an_unknown_format_when_month_and_day_are_equal(cell):
    action = {"action": "convert_date", "column": "date", "format": "fecha de la planilla"}
    assert str(_correct(_dates_csv(cell), action)["date"][0].date()) == "2026-03-03"


@pytest.mark.parametrize("cells", [
    ("2026-03-03", "2026-03-04"),
    ("20260303", "20260304"),
    ("2026 - 03 - 04",),
    ("2026. 03. 04",),
    ("20260304143000", "2026-Apr-05"),
    ("2026/03/04",),
])
def test_correction_rejects_an_unknown_format_if_any_date_could_be_swapped(cells):
    with pytest.raises(ValidationError, match="date format must be"):
        _correct(_dates_csv(*cells), {"action": "convert_date", "column": "date", "format": "fecha de la planilla"})


@pytest.mark.parametrize(("cell", "date_format"), [
    ("2026-03-04", "fecha a la antigua"),
    ("2026-03-04", "fecha y hora"),
    ("2026-03-04", "formato de la ciudad"),
    ("2026-03-04", "hora de Madrid"),
    ("Wed.2026-03-04", "fecha de la planilla"),
    ("Thu.2026-03-04", "fecha de la planilla"),
])
def test_correction_rejects_prose_as_the_format_of_a_date_that_could_be_swapped(cell, date_format):
    with pytest.raises(ValidationError, match="date format must be"):
        _correct(_dates_csv(cell), {"action": "convert_date", "column": "date", "format": date_format})


def test_correction_converts_a_column_with_spaced_four_digit_offsets():
    cells = ("2026-01-15 10:00 -0500", "2026-01-16 00:00 -0500")
    converted = _correct(_dates_csv(*cells), {"action": "convert_date", "column": "date"})["date"]
    assert [str(value) for value in converted] == ["2026-01-15 15:00:00+00:00", "2026-01-16 05:00:00+00:00"]


@pytest.mark.parametrize(("value", "date_format"), [
    ("2026-03-03", "fecha de la planilla"),
    ("2026-04-03", "uuuu-MM-dd"),
    ("2026-04-03", "%F"),
    ("2026-04-03", "date"),
    ("2026-04-03", "RFC 3339"),
    ("2026-03-04", "yyyy-M-d (date, month first)"),
    ("2026-03-04", "YYYY-M-D date, month before day"),
    ("2026-03-04", "year date, month first"),
    ("2026-03-04", "A\u00f1o (date) - Mes - D\u00eda"),
    ("2026-03-04", "year-M-D, date in a comma separated file"),
    ("2026-03-04", "year, then the day of the month"),
    ("2026-03-04", "year date (M/D)"),
    ("2026-03-04", "a date with y m d"),
    ("2026-03-04", "%Y-%b-%d (month name)"),
    ("2026-03-04", "year in four digits, do not swap the month and day"),
    ("2026-03-04", "a\u00f1o, mes y d\u00eda; el mes con dos cifras"),
])
def test_correction_fills_a_date_whatever_the_unknown_format(value, date_format):
    session_id = load_csv(_dates_csv("2026-01-02", None), "dates.csv")["session_id"]
    with patch("app.llm_provider._llm_instance", _mock_llm('{"action":"convert_date","column":"date"}')):
        apply_correction(session_id, "Convert date")
    fill = {"action": "fillna", "column": "date", "value": value, "format": date_format}
    with patch("app.llm_provider._llm_instance", _mock_llm(json.dumps(fill))):
        result = apply_correction(session_id, "Fill the empty date")
    assert str(result["preview_rows"][1]["date"].date()) == value


@pytest.mark.parametrize("date_format", [
    "%Y, then the day, then the month", "%Y luego %d luego %m", "YY, then the day, then the month",
    "uuuu, luego d\u00eda, luego mes", "jjjj luego gg luego mm", "y, luego d\u00eda, luego mes",
    "year, then the day, then the month first", "years first, then the day, then the month",
])
def test_correction_rejects_a_day_after_the_year_format_when_filling(date_format):
    session_id = load_csv(_dates_csv("2026-01-02", None), "dates.csv")["session_id"]
    with patch("app.llm_provider._llm_instance", _mock_llm('{"action":"convert_date","column":"date"}')):
        apply_correction(session_id, "Convert date")
    fill = {"action": "fillna", "column": "date", "value": "2026-03-04", "format": date_format}
    with patch("app.llm_provider._llm_instance", _mock_llm(json.dumps(fill))):
        with pytest.raises(ValidationError, match="unambiguous date"):
            apply_correction(session_id, "Fill the empty date")


@pytest.mark.parametrize("response", [
    *(f'For instance {_DROP_A}\n```{opening}```' for opening in (
        f"json (corrected action) {_DROP_B}", f"JSON (corrected action)\n{_DROP_B}\n",
        f"jsonc: the fix\n{_DROP_B}\n", f"json5: the fix\n{_DROP_B}\n", f"Here's the right one.\r\n{_DROP_B}\r\n", f"json: the fix\r\n{_DROP_B}\r\n",
        f"Here's the correct one!\n{_DROP_B}\n", f"Here’s the correct one!\n{_DROP_B}\n",
    )),
    f'{_DROP_A}\nCorrection: {_DROP_B[:-1]}',
    f'{_DROP_A}\nCorrection: {{ "action": "drop"',
    f'{_DROP_A}\nCorrection: {{"action"\t: "drop"',
    f'{_DROP_A}\nNote {{"a\\"b": 1',
    f'[[1, {_DROP_A}],]',
    f'For instance {_DROP_A}\n```(corrected action) {_DROP_B}```',
    f'For instance {_DROP_A}\n```JSON: the fix\n{_DROP_B}\n```',
    f'{_DROP_A}\nCorrection: [{_DROP_B[:-1]}',
    f'{_DROP_A}\n```json\n{_DROP_B[:-1]}',
    f'{_DROP_A}\n```json (fix) {_DROP_B[:-1]}```',
    f'For instance {_DROP_A}\n```\n\njson: the fix\n{_DROP_B}\n```',
    f'For instance {_DROP_A}\n```// note\njson: the fix\n{_DROP_B}\n```',
    f"For instance {_DROP_A}\n```here's the correct one!\n{_DROP_B}\n```",
    f"For instance {_DROP_A}\n```**Here's the correct one!**\n{_DROP_B}\n```",
    f"For instance {_DROP_A}\n```Here's the correct one! {_DROP_B}```",
    f'For instance {_DROP_A}\n```json\n[{_DROP_B[:-1]}',
    f'[{{"a" : {_DROP_A}',
    f'{{"a"\t: [{_DROP_A}',
    f'{{ "a\\"b": {_DROP_A}',
    f'{_DROP_A}\nWait {{"a":' + '{"a":' * 100_000,
    f'[{{"x": 1,}}, {_DROP_A}]',
    f'{{"x": [1,], "example": {_DROP_A}}}',
    f'{{"x": [[1], 2,], "example": {_DROP_A}}}',
    f'Not\t{_DROP_A}',
    f'**Not** {_DROP_A}',
    *(f'For instance {_DROP_A}\n```{opening}\nhere\n{_DROP_B}\n```' for opening in (
        "¡Aquí va la buena!", "¿Usamos esta otra?", "Use this one instead:", "Shall we use this?",
        "Well, this works.", "This works, then.", "Follow-up fix here.", "The follow-up.", "# note\njson: the fix",
    )),
    f'{{"reason": "Unsure"}}\n```json: the fix\n{_DROP_B}\n```',
])
def test_correction_runs_nothing_that_another_part_may_contradict(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


_ROWS = '[\n  {"a": 1},\n  {"a": 2}\n]'


@pytest.mark.parametrize("response", [
    *(f'{valid}\n```{opening}\n{content}\n```'
      for valid in (_DROP_B, f"```json\n{_DROP_B}\n```")
      for opening, content in (
          ("json (before)", _ROWS),
          ("json schema", '{"properties": {"action": {"type": "string"}}}'),
          ('json title="preview"', _ROWS),
          ("json // rows after", _ROWS),
          ("json (before)", "[" * 100_000),
      )),
    f'{_DROP_B}\n```json (again)\n{_DROP_B}\n```',
    f'{_DROP_B}\n```json — schema\n{{"properties": {{"action": {{"type": "string"}}}}}}\n```',
    *(f'{_DROP_B}\n{label}\n```json\n{_DROP_A}\n```' for label in (
        "Example only\t:", "Example\t:", "Example only :", "Example :", "Don’t run:",
    )),
    f'{_DROP_B}\n```json\n{{"note": 1,}}\n```',
    f'{_DROP_B}\n```json\n{{ rows\n```',
    f'Example:\t{_DROP_A}\n{_DROP_B}',
    *(f'```Result: {_DROP_B}{note}```' for note in (
        " <- drops b", " <br>", " [applied]", " => drops b", " => done", " | drops column b", " = drop of b",
    )),
    *(f'```{intro}: {_DROP_B}```' for intro in (
        "Drop the sample column", "Removing the mistake column", "Drop the `sample` column",
        "Result (column a is not affected)", "Result (b is no longer needed)",
    )),
    *(f'{intro}: {_DROP_B}' for intro in ("Why not", "Whether you want it or not", "A knot")),
    f'```json\n{_DROP_B}\n```\nColumn a is kept, not {{"a": 1}}',
])
def test_correction_applies_the_action_with_harmless_text_around(read_edited_table, response):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(response)):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("opening", ["json = fix", "json — the fix", "json | final answer", "(the fix):", "(final answer) -"])
@pytest.mark.parametrize("order", [
    '{"action": "drop", "column": "b",}',
    '{"action": "drop", // the fix\n"column": "b"}',
    f'{{"fix": {_DROP_B}}}',
    f'[{_DROP_B},\n]',
    f'[{_DROP_B}, // the fix\n]',
    f'[{_DROP_B} // the fix, for b\n]',
    f'[{_DROP_B},\n] # nota',
    f'[{_DROP_B}, # nota\n]',
    f'[{_DROP_B}, /* nota */\n]',
    f'[{_DROP_B}, /* nota\nmore */]',
    f'[{_DROP_B} # the fix, for b\n]',
    f'[{_DROP_B} /* the fix, for b */]',
    f'[{_DROP_B} /* the fix, for b ]',
    f'{{"fix": {_DROP_B}, "why": "x"}}',
    f'[{{"fix": {_DROP_B}}}]',
    '{"action" : "drop", "column": "b",}',
])
def test_correction_runs_nothing_when_an_unread_block_hides_the_action(read_edited_table, opening, order):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(f"{_DROP_A}\n```{opening}\n{order}\n```")):
        with pytest.raises(ValidationError, match="Could not interpret"):
            apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1, "b": 2}]


@pytest.mark.parametrize("opening", ["json = fix", "json — the fix"])
def test_correction_applies_the_action_repeated_in_an_unread_block(read_edited_table, opening):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(f"{_DROP_B}\n```{opening}\n{_DROP_B}\n```")):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]


@pytest.mark.parametrize("content", [
    '[{"action": "login"}, {"action": "logout"}]',
    '[{"action": "login"}, {"action": "logout"}]\n// two rows',
    '[{"action": "login"}, {"action": "logout"},]',
    '[{"action": "login"}, ...]',
    '[{"action": "login"}, // then more\n{"action": "logout"}]',
    '[{"action": "login"}, {"tags": [1, 2]},]',
    '[{"action": "login"}, {"action": "logout"},]\nTwo rows, as listed]',
    '{"rows": [{"action": "login"}, {"action": "logout"}]}',
])
@pytest.mark.parametrize("opening", ["json (rows)", "json = fix"])
def test_correction_applies_the_action_beside_rows_with_an_action_column(read_edited_table, opening, content):
    session_id = load_csv(b"a,b\n1,2\n", "editable.csv")["session_id"]

    with patch("app.llm_provider._llm_instance", _mock_llm(f"{_DROP_B}\n```{opening}\n{content}\n```")):
        apply_correction(session_id, "Drop b")

    assert read_edited_table(session_id) == [{"a": 1}]
