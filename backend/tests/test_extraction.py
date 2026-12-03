"""CSV / Excel / text extraction and the local CSV parser."""
import pandas as pd
import pytest

from app.agents.file_extractor import file_extractor
from app.utils.data import clean_rows, coerce, parse_csv_text



async def test_csv_semicolon_and_latin1(tmp_path):
    p = tmp_path / "data.csv"
    p.write_bytes("Name;City;Amount\nJosé;Málaga;1200\nAna;Lima;\n".encode("latin-1"))
    r = await file_extractor.extract(str(p))
    assert r["extracted_columns"] == ["Name", "City", "Amount"]
    assert r["extracted_data"][0] == {"Name": "José", "City": "Málaga", "Amount": 1200.0}
    assert r["extracted_data"][1]["Amount"] is None  # NaN -> None (JSON-safe)
    assert r["row_count"] == 2


async def test_excel_only_merges_matching_sheets(tmp_path):
    p = tmp_path / "book.xlsx"
    with pd.ExcelWriter(p) as w:
        pd.DataFrame({"Name": ["A"], "Score": [1]}).to_excel(w, sheet_name="Jan", index=False)
        pd.DataFrame({"Name": ["B"], "Score": [2]}).to_excel(w, sheet_name="Feb", index=False)
        pd.DataFrame({"Item": ["x"], "Qty": [3]}).to_excel(w, sheet_name="Other", index=False)
    r = await file_extractor.extract(str(p))
    assert r["extracted_data"] == [{"Name": "A", "Score": 1}, {"Name": "B", "Score": 2}]
    assert "Sheet 'Other'" in r["extracted_text"]


async def test_text_file_with_delimiters(tmp_path):
    p = tmp_path / "t.txt"
    p.write_text("Product\tPrice\nPen\t1.5\nBook\t12\n")
    r = await file_extractor.extract(str(p))
    assert r["extracted_data"] == [{"Product": "Pen", "Price": 1.5}, {"Product": "Book", "Price": 12}]


async def test_missing_file():
    r = await file_extractor.extract("/definitely/not/here.csv")
    assert r["success"] is False


def test_parse_csv_text_ignores_instructions():
    msg = "Please create a sheet from this:\nName,Math,Physics\nAli,80,70\nSara,90,\"1,200\""
    rows = parse_csv_text(msg)
    assert rows == [{"Name": "Ali", "Math": 80, "Physics": 70},
                    {"Name": "Sara", "Math": 90, "Physics": 1200}]


def test_parse_csv_text_rejects_prose():
    assert parse_csv_text("I need a sheet, with columns, for my class") == []


def test_coerce_and_clean_rows():
    assert coerce("1,250") == 1250 and coerce("-3.5") == -3.5 and coerce("A1") == "A1"
    import numpy as np
    assert clean_rows([{"a": np.int64(3), "b": float("nan"), 1: "x"}]) == [{"a": 3, "b": None, "1": "x"}]
