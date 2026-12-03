"""Deterministic spreadsheet editing and analysis."""
import pytest

from app.agents.sheet_ops import (
    AnalysisSpec, Formula, OpError, SheetOp, Workbook, apply_ops, profile, run_analysis,
)


@pytest.fixture
def wb():
    return Workbook(title="Marks", columns=["Name", "Dept", "Math", "Physics"], rows=[
        {"Name": "Ali", "Dept": "A", "Math": 80, "Physics": 70},
        {"Name": "Sara", "Dept": "B", "Math": 95, "Physics": 88},
        {"Name": "Omar", "Dept": "A", "Math": 40, "Physics": 55},
    ])


def ops(*items):
    return [SheetOp(**i) for i in items]


def test_add_formula_column_and_live_recalc(wb):
    new, notes = apply_ops(wb, ops({"op": "add_column", "column": "Total", "expression": "[Math] + [Physics]"}))
    assert [r["Total"] for r in new.rows] == [150, 183, 95]
    assert new.formulas == {"Total": "[Math] + [Physics]"}
    assert wb.rows[0].get("Total") is None  # original untouched

    new2, _ = apply_ops(new, ops({"op": "update_cells", "column": "Math", "value": 100,
                                  "where": [{"column": "Name", "op": "==", "value": "ali"}]}))
    assert new2.rows[0]["Total"] == 170  # formula followed the edit


def test_if_formula_and_excel_syntax(wb):
    new, _ = apply_ops(wb, ops({"op": "add_column", "column": "Result",
                                "expression": '=IF([Math]>=50, "Pass", "Fail")'}))
    assert [r["Result"] for r in new.rows] == ["Pass", "Pass", "Fail"]
    new, _ = apply_ops(wb, ops({"op": "add_column", "column": "Avg",
                                "expression": "ROUND(AVERAGE([Math],[Physics]),1)"}))
    assert new.rows[2]["Avg"] == 47.5


def test_rename_keeps_formula_working(wb):
    new, _ = apply_ops(wb, ops(
        {"op": "add_column", "column": "Total", "expression": "[Math]+[Physics]"},
        {"op": "rename_column", "column": "math", "new_name": "Maths"},
        {"op": "update_cells", "column": "Maths", "value": 0, "row_numbers": [2]},
    ))
    assert "Maths" in new.columns and "Math" not in new.columns
    assert new.rows[1]["Total"] == 88


@pytest.mark.parametrize("expr", [
    "__import__('os').system('echo hi')",
    "[Math].__class__",
    "open('x')",
    "(lambda: 1)()",
])
def test_unsafe_formulas_rejected(wb, expr):
    with pytest.raises(OpError):
        Formula(expr, wb.columns)


def test_remove_and_reorder_columns(wb):
    new, _ = apply_ops(wb, ops({"op": "remove_columns", "columns": ["dept"]},
                               {"op": "reorder_columns", "columns": ["Physics"]}))
    assert new.columns == ["Physics", "Name", "Math"]
    assert "Dept" not in new.rows[0]


def test_add_and_remove_rows(wb):
    new, _ = apply_ops(wb, ops({"op": "add_rows", "rows": [{"name": "Zara", "Math": "77"}]}))
    assert new.rows[-1] == {"Name": "Zara", "Dept": None, "Math": 77, "Physics": None}
    new, notes = apply_ops(new, ops({"op": "remove_rows", "where": [{"column": "Math", "op": "<", "value": 50}]}))
    assert [r["Name"] for r in new.rows] == ["Ali", "Sara", "Zara"]
    assert notes == ["Removed 1 row(s)"]
    with pytest.raises(OpError):
        apply_ops(new, ops({"op": "remove_rows", "row_numbers": [99]}))


def test_sort_filter_dedupe(wb):
    new, _ = apply_ops(wb, ops({"op": "sort", "columns": ["Math"], "ascending": False}))
    assert [r["Name"] for r in new.rows] == ["Sara", "Ali", "Omar"]
    new, _ = apply_ops(wb, ops({"op": "filter", "where": [{"column": "Dept", "op": "==", "value": "a"}]}))
    assert [r["Name"] for r in new.rows] == ["Ali", "Omar"]
    dup = wb.model_copy(deep=True)
    dup.rows.append(dict(dup.rows[0]))
    new, notes = apply_ops(dup, ops({"op": "remove_duplicates"}))
    assert len(new.rows) == 3 and notes == ["Removed 1 duplicate row(s)"]


def test_summary_rows_in_table(wb):
    new, _ = apply_ops(wb, ops({"op": "add_total_row"}, {"op": "add_average_row"}))
    _, rows = new.table()
    assert rows[-2]["Name"] == "TOTAL" and rows[-2]["Math"] == 215
    assert rows[-1]["Name"] == "AVERAGE" and rows[-1]["Physics"] == pytest.approx(71.0)
    assert len(new.rows) == 3  # summary rows are not data


def test_unknown_column_lists_available(wb):
    with pytest.raises(OpError) as e:
        apply_ops(wb, ops({"op": "sort", "columns": ["Chemistry"]}))
    assert "Available columns: Name, Dept, Math, Physics" in str(e.value)


def test_style_ops(wb):
    new, _ = apply_ops(wb, ops({"op": "set_theme", "theme": "green"},
                               {"op": "set_chart", "chart_type": "pie"},
                               {"op": "set_title", "title": "Term 1"}))
    assert (new.theme_id, new.chart_type, new.title) == ("green", "pie", "Term 1")


def test_analysis(wb):
    res = run_analysis(wb, [
        AnalysisSpec(func="average", column="Math"),
        AnalysisSpec(func="sum", column="Math", group_by="Dept"),
        AnalysisSpec(func="top", column="Physics", n=1),
        AnalysisSpec(func="count", where=[{"column": "Math", "op": ">=", "value": 50}]),
        AnalysisSpec(func="max", column="Nope"),
    ])
    assert res[0]["result"] == pytest.approx(71.67)
    assert res[1]["result"] == {"A": 120, "B": 95}
    assert res[2]["result"][0]["Name"] == "Sara"
    assert res[3]["result"] == 2
    assert "error" in res[4]


def test_profile(wb):
    p = profile(wb)
    assert p["rows"] == 3
    assert p["columns"]["Math"]["type"] == "number" and p["columns"]["Math"]["max"] == 95
    assert p["columns"]["Dept"]["top_values"] == {"A": 2, "B": 1}
