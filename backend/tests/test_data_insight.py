"""The agent picks the right main column, chart type and dashboard for the data."""
import io

import pytest
from openpyxl import load_workbook

from app.agents.data_insight import build_plan, resolve_mentioned_column, tokens
from app.agents.sheet_ops import SheetOp, Workbook, apply_ops
from app.utils.data import parse_csv_text

WEATHER = """Date,Time,City,Temperature_C,Feels_Like_C,Humidity_%,Wind_Speed_kmh,Pressure_hPa,Precipitation_mm,Weather_Condition
2026-12-03,22:51,Karachi,20,20,68,14,1014,0,Mostly cloudy
2026-12-04,09:00,Karachi,24,25,62,12,1015,0,Partly cloudy
2026-12-04,12:00,Karachi,28,29,55,16,1013,0,Sunny intervals
2026-12-04,15:00,Karachi,29,30,52,18,1012,0,Mostly sunny
2026-12-04,12:00,Lahore,19,19,48,9,1018,0,Sunny
2026-12-04,12:00,Quetta,12,10,38,17,1020,0,Windy"""

STUDENTS = """Roll No,Name,Department,Remarks,Math,Physics,CGPA
1,Ali,CS,Good,80,70,3.2
2,Sara,SE,Excellent,95,88,3.9
3,Omar,CS,Weak,40,55,2.1
4,Hamza,SE,Average,60,65,2.7"""

COMPANIES = """Company,Revenue,Profit,Employees
Alpha,1000,200,10
Beta,500,-50,5
Gamma,800,100,8"""

SHARES = """Region,Market Share %
North,40%
South,35%
East,25%"""


def test_tokens_are_whole_words():
    assert tokens("Feels_Like_C") == ["feels", "like", "c"]
    assert tokens("EmployeeID") == ["employee", "id"]
    assert tokens("CGPA") == ["cgpa"]
    assert "fee" not in tokens("Feels_Like_C")  # the old bug: weather read as money


def test_weather_is_a_temperature_line_chart_not_finance():
    plan = build_plan(parse_csv_text(WEATHER))
    assert plan.domain == "measure"
    assert plan.metric == "Temperature_C"
    assert plan.chart_type == "line"
    assert plan.label_col == "City" and plan.time_cols == ["Date", "Time"]
    assert plan.points[0] == ("Karachi 2026-12-03 22:51", 20.0)
    assert not plan.additive  # a "total temperature" makes no sense


def test_student_focus_on_named_column_and_bar_chart():
    rows = parse_csv_text(STUDENTS)
    focus = resolve_mentioned_column("create a dashboard and chart according to CGPA", list(rows[0]))
    assert focus == "CGPA"
    plan = build_plan(rows, focus=focus)
    assert (plan.metric, plan.chart_type, plan.label_col) == ("CGPA", "bar", "Name")
    assert plan.points[0] == ("Sara", 3.9)
    assert "Roll No" not in plan.secondary  # ID columns are never metrics


def test_student_without_focus_still_prefers_cgpa():
    assert build_plan(parse_csv_text(STUDENTS)).metric == "CGPA"


def test_finance_bar_and_shares_pie():
    plan = build_plan(parse_csv_text(COMPANIES))
    assert (plan.domain, plan.metric, plan.chart_type, plan.additive) == ("finance", "Revenue", "bar", True)
    plan = build_plan(parse_csv_text(SHARES))
    assert (plan.metric, plan.chart_type) == ("Market Share %", "pie")


def test_user_chart_choice_wins():
    assert build_plan(parse_csv_text(WEATHER), chart_type="bar").chart_type == "bar"


def test_repeated_labels_are_grouped_for_bar_charts():
    rows = parse_csv_text("Region,Sales\nNorth,10\nSouth,5\nNorth,7")
    plan = build_plan(rows)
    assert plan.points == [("North", 17), ("South", 5)]


def test_set_chart_focus_op_and_rename_follow():
    wb = Workbook(columns=["Name", "Math", "CGPA"],
                  rows=[{"Name": "A", "Math": 1, "CGPA": 3.0}, {"Name": "B", "Math": 2, "CGPA": 2.5}])
    new, notes = apply_ops(wb, [SheetOp(op="set_chart", column="cgpa")])
    assert new.focus_column == "CGPA" and new.chart_type == "auto"
    assert "focus on **CGPA**" in notes[0]
    new, _ = apply_ops(new, [SheetOp(op="rename_column", column="CGPA", new_name="GPA")])
    assert new.focus_column == "GPA"


async def _excel(rows, tmp_path, **kw):
    from app.agents.excel_generator import generate_excel
    from app.agents.intelligence_engine import intelligence_engine
    cols = list(rows[0])
    design = intelligence_engine._build_design_from_real_data(
        task={"workbook_title": "T"}, real_columns=cols, real_data=rows)
    path = await generate_excel(design=design, session_id="test0000", real_data=rows,
                                graph_type=kw.pop("graph_type", "auto"), output_dir=tmp_path, **kw)
    return load_workbook(path)


def _text(ws):
    return " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value is not None)


async def test_weather_dashboard_and_chart(tmp_path):
    wb = await _excel(parse_csv_text(WEATHER), tmp_path)
    dash = _text(wb["Dashboard"])
    assert "Temperature_C" in dash and "Revenue" not in dash and "Profit" not in dash
    assert "For Karachi, Temperature_C rose" in dash
    chart = wb["Charts"]._charts[0]
    assert type(chart).__name__ == "LineChart"
    data = wb[wb.sheetnames[2]]
    totals = [data.cell(data.max_row, c).value for c in range(1, data.max_column + 1)]
    assert totals[0] == "TOTAL / AVERAGE" and totals[3].startswith("=ROUND(AVERAGE(")


async def test_student_dashboard_keeps_all_rows_and_focus(tmp_path):
    rows = parse_csv_text(STUDENTS)  # Hamza's Remarks says "Average" — still a real row
    wb = await _excel(rows, tmp_path, focus_column="CGPA")
    dash = _text(wb["Dashboard"])
    assert "Focus: CGPA" in dash and "4 records" in dash and "Hamza" in dash
    assert "Sara has the highest CGPA (3.9)" in dash
    assert type(wb["Charts"]._charts[0]).__name__ == "BarChart"


def test_chat_create_uses_named_focus_and_smart_chart(app_client, user, fake_llm):
    fake_llm.router_queue.append({"action": "create", "source": "message"})
    msg = "create a dashboard and chart according to CGPA\n" + STUDENTS
    r = app_client.post("/api/chat/", headers=user["headers"], json={"message": msg}).json()
    chart = r["action"]["chart"]
    assert chart["type"] == "bar" and chart["yKeys"] == ["CGPA"]
    assert chart["data"][0] == {"label": "Sara", "CGPA": 3.9}
    assert "Dashboard focus" in r["text"] and "CGPA" in r["text"]

    # Follow-up on the same sheet: "make it about Math" → focus edit, no new data
    fake_llm.router_queue.append({"action": "answer"})
    r = app_client.post("/api/chat/", headers=user["headers"], json={
        "message": "now make the chart according to Math", "session_id": r["session_id"]}).json()
    assert r["action"]["chart"]["yKeys"] == ["Math"]

    dl = app_client.get(r["action"]["download_url"], headers=user["headers"])
    dash = _text(load_workbook(io.BytesIO(dl.content))["Dashboard"])
    assert "Focus: Math" in dash


@pytest.mark.parametrize("text,expected", [
    ("chart by temperature", "Temperature_C"),
    ("show humidity trend", "Humidity_%"),
    ("make a dashboard", None),
])
def test_resolve_mentioned_column(text, expected):
    cols = list(parse_csv_text(WEATHER)[0])
    assert resolve_mentioned_column(text, cols) == expected


def test_pasted_csv_header_is_not_a_focus_request():
    msg = "Create a marksheet from this data\nName,Math,Physics,English\nAli,80,70,65"
    assert resolve_mentioned_column(msg, ["Name", "Math", "Physics", "English"]) is None


def test_ai_focus_guess_needs_the_users_words(app_client, user, fake_llm):
    # The model suggests Physics, but the user never asked for it -> smart choice.
    fake_llm.router_queue.append({"action": "create", "source": "message", "focus_column": "Physics"})
    msg = "Create a marksheet from this data\nName,Math,Physics,CGPA\nAli,80,70,3.1\nSara,95,88,3.8"
    r = app_client.post("/api/chat/", headers=user["headers"], json={"message": msg}).json()
    assert r["action"]["chart"]["yKeys"] == ["CGPA"]
    assert "you asked for" not in r["text"]
