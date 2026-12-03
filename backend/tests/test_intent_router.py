"""LLM intent routing, validation/repair, and the keyword fallback."""
import pytest

from app.agents.intent_router import fallback_route, has_inline_data, route
from app.agents.sheet_ops import Workbook


WB = Workbook(title="Marks", columns=["Name", "Math"], rows=[{"Name": "Ali", "Math": 80}])


async def _route(msg, workbook=None, file_info=None, inline=False):
    return await route(msg, history=[], workbook=workbook, file_info=file_info,
                       has_inline_data=inline)


async def test_llm_edit_decision_is_parsed(fake_llm):
    fake_llm.router_queue.append({
        "action": "edit", "summary": "add total",
        "operations": [{"op": "add_column", "column": "Total", "expression": "[Math]*2"}]})
    d = await _route("add a Total column", workbook=WB)
    assert d.action == "edit" and d.via == "llm"
    assert d.operations[0].op == "add_column" and d.operations[0].expression == "[Math]*2"
    prompt = fake_llm.calls[0]["prompt"]
    assert "ACTIVE WORKBOOK" in prompt and "'Marks'" in prompt


async def test_context_includes_history_and_file(fake_llm):
    from app.services.conversation_store import ChatTurn
    fake_llm.router_queue.append({"action": "answer"})
    await route("and the second one?", history=[ChatTurn(role="user", content="first question")],
                workbook=None, file_info={"name": "scan.png", "type": "png", "extracted": False},
                has_inline_data=False)
    prompt = fake_llm.calls[0]["prompt"]
    assert "USER: first question" in prompt and "scan.png" in prompt


async def test_edit_without_workbook_becomes_create(fake_llm):
    fake_llm.router_queue.append({"action": "edit", "operations": [{"op": "add_total_row"}]})
    assert (await _route("add totals")).action == "create"


async def test_edit_without_ops_asks_for_clarification(fake_llm):
    fake_llm.router_queue.append({"action": "edit", "operations": []})
    d = await _route("change it", workbook=WB)
    assert d.action == "ask_clarification" and d.clarification_question


async def test_style_only_edit_becomes_ops(fake_llm):
    fake_llm.router_queue.append({"action": "edit", "theme": "green", "chart_type": "pie"})
    d = await _route("make it green with a pie chart", workbook=WB)
    assert [o.op for o in d.operations] == ["set_theme", "set_chart"]


async def test_invalid_theme_is_dropped(fake_llm):
    fake_llm.router_queue.append({"action": "create", "theme": "neon"})
    assert (await _route("make a sheet")).theme is None


async def test_invalid_output_uses_fallback(fake_llm):
    fake_llm.router_queue.append("this is not json")
    fake_llm.router_queue.append("still not json")
    d = await _route("Can you make me a budget sheet?")
    assert d.via == "fallback" and d.action == "create"


async def test_provider_outage_uses_fallback(fake_llm):
    fake_llm.router_queue.append(Exception("All providers exhausted (gemini: HTTP 500)"))
    d = await _route("hello there")
    assert d.via == "fallback" and d.action == "answer"


async def test_quota_error_is_not_swallowed(fake_llm):
    fake_llm.router_queue.append(Exception("All providers exhausted (gemini: 429 rate limited)"))
    with pytest.raises(Exception):
        await _route("hello")


@pytest.mark.parametrize("msg,has_file,wb,expected", [
    ("Can you make me a budget sheet?", False, None, "create"),
    ("What can you do?", False, None, "answer"),
    ("(process this file)", True, None, "extract"),
    ("convert this image to excel", True, None, "extract"),
    ("remove the Age column", False, WB, "ask_clarification"),
    ("create an inventory tracker", False, None, "create"),
])
def test_fallback_cases(msg, has_file, wb, expected):
    assert fallback_route(msg, workbook=wb, has_file=has_file, has_inline_data=False).action == expected


def test_inline_data_detection():
    assert has_inline_data("Name,Math\nAli,80\nSara,90")
    assert has_inline_data("Ali 85\nSara 92\nAhmed 78")
    assert not has_inline_data("make me a sheet for 3 students")
    assert not has_inline_data("hello")


async def test_small_model_quirks_are_normalised(fake_llm):
    fake_llm.router_queue.append({
        "action": "analyze",
        "analysis": [{"func": "highest", "column": "Math", "n": None, "group_by": None}]})
    d = await _route("who scored highest in math?", workbook=WB)
    assert d.action == "analyze" and d.analysis[0].func == "top" and d.analysis[0].n == 5

    fake_llm.router_queue.append({"action": "edit", "operations": [
        {"op": "sort", "columns": "Math", "ascending": "desc"},
        {"op": "remove_rows", "where": [{"column": "Name", "op": "equals", "value": "Ali"}]}]})
    d = await _route("sort by math desc and drop Ali", workbook=WB)
    assert d.operations[0].columns == ["Math"] and d.operations[0].ascending is False
    assert d.operations[1].where[0].op == "=="


async def test_question_about_file_is_answered_not_extracted(fake_llm):
    info = {"name": "receipt.png", "type": "png", "extracted": False}
    fake_llm.router_queue.append({"action": "extract", "source": "file"})
    assert (await _route("what's in this image?", file_info=info)).action == "answer"
    fake_llm.router_queue.append({"action": "extract", "source": "file"})
    assert (await _route("can you convert this to excel?", file_info=info)).action == "extract"


async def test_dropped_style_op_is_restored(fake_llm):
    fake_llm.router_queue.append({"action": "edit", "operations": [{"op": "set_theme", "theme": "green"}]})
    d = await _route("make it green with a pie chart", workbook=WB)
    assert [o.op for o in d.operations] == ["set_theme", "set_chart"]
    assert d.operations[1].chart_type == "pie"


async def test_unrequested_style_ops_are_dropped(fake_llm):
    fake_llm.router_queue.append({"action": "edit", "theme": "blue", "chart_type": "bar", "operations": [
        {"op": "remove_rows", "where": [{"column": "Name", "op": "==", "value": "Ali"}]},
        {"op": "set_theme", "theme": "blue"}, {"op": "set_chart", "chart_type": "bar"}]})
    d = await _route("remove Ali", workbook=WB)
    assert [o.op for o in d.operations] == ["remove_rows"]


async def test_colour_word_keeps_mapped_theme(fake_llm):
    fake_llm.router_queue.append({"action": "edit", "operations": [{"op": "set_theme", "theme": "pink"}]})
    d = await _route("make it red", workbook=WB)
    assert [(o.op, o.theme) for o in d.operations] == [("set_theme", "pink")]


async def test_highest_first_forces_descending(fake_llm):
    fake_llm.router_queue.append({"action": "edit", "operations": [{"op": "sort", "columns": ["Math"]}]})
    d = await _route("sort by math, highest first", workbook=WB)
    assert d.operations[0].ascending is False


async def test_numeric_question_on_workbook_is_computed(fake_llm):
    fake_llm.router_queue.append({"action": "answer"})
    d = await _route("what's the grand total?", workbook=WB)
    assert d.action == "analyze" and d.analysis[0].func == "describe"


def test_fallback_explains_reason():
    unavailable = fallback_route("remove row 2", workbook=WB, has_file=False, has_inline_data=False)
    unparsed = fallback_route("remove row 2", workbook=WB, has_file=False, has_inline_data=False,
                              reason="unparsed")
    assert "unavailable" in unavailable.clarification_question
    assert "rephrase" in unparsed.clarification_question
