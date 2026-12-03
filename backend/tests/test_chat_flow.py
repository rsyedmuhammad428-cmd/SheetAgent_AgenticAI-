"""End-to-end conversations through the API with a scripted LLM."""
import io

from openpyxl import load_workbook
from PIL import Image

from app.services.conversation_store import ConversationStore

CSV_MSG = "Create a marksheet from this:\nName,Math,Physics\nAli,80,70\nSara,90,85\nOmar,40,55"


def _chat(client, user, message, sid=None, **extra):
    r = client.post("/api/chat/", headers=user["headers"],
                    json={"message": message, "session_id": sid, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_create_edit_analyze_restyle_and_remember(app_client, user, fake_llm):
    # 1. Create from pasted CSV (parsed locally; no LLM row extraction)
    fake_llm.router_queue.append({"action": "create", "source": "message", "summary": "build marksheet"})
    r = _chat(app_client, user, CSV_MSG)
    sid = r["session_id"]
    assert r["action"]["trigger"] == "download"
    assert r["action"]["preview"]["columns"] == ["Name", "Math", "Physics"]
    assert len(r["action"]["preview"]["rows"]) == 3
    assert not fake_llm.prompts_with("Extract ALL structured data rows")

    # The Excel file exists, belongs to the user and contains the real data
    dl = app_client.get(r["action"]["download_url"], headers=user["headers"])
    assert dl.status_code == 200
    ws = load_workbook(io.BytesIO(dl.content)).worksheets
    values = {c.value for sheet in ws for row in sheet.iter_rows() for c in row}
    assert {"Ali", "Sara", "Omar", 80, 90} <= values

    # 2. Follow-up edit with no re-upload / re-paste
    fake_llm.router_queue.append({"action": "edit", "operations": [
        {"op": "add_column", "column": "Total", "expression": "[Math]+[Physics]"},
        {"op": "sort", "columns": ["Total"], "ascending": False}]})
    r = _chat(app_client, user, "add a total column and sort by it, highest first", sid)
    prev = r["action"]["preview"]
    assert prev["columns"][-1] == "Total"
    assert [row[0] for row in prev["rows"]] == ["Sara", "Ali", "Omar"]
    assert "Added column **Total**" in r["text"]

    # 3. The router saw the conversation and the active workbook
    last_router = [c for c in fake_llm.calls if c["system"] and "planner" in c["system"]][-1]["prompt"]
    assert "ACTIVE WORKBOOK: title=" in last_router
    assert "columns=['Name', 'Math', 'Physics']" in last_router
    assert "USER: Create a marksheet" in last_router

    # 4. Analysis uses exact computed numbers
    fake_llm.router_queue.append({"action": "analyze", "analysis": [{"func": "average", "column": "Math"}]})
    fake_llm.rules.append(("Exact computed results", "The average Math score is 70."))
    r = _chat(app_client, user, "what's the average math score?", sid)
    assert r["text"] == "The average Math score is 70."
    assert '"result": 70' in fake_llm.prompts_with("Exact computed results")[-1]

    # 5. Restyle via natural language
    fake_llm.router_queue.append({"action": "edit", "theme": "green", "chart_type": "pie"})
    r = _chat(app_client, user, "make it green with a pie chart", sid)
    assert r["action"]["chart"]["type"] == "pie"

    # 6. Bad edit -> nothing changes, helpful message
    fake_llm.router_queue.append({"action": "edit", "operations": [{"op": "remove_columns", "columns": ["Chemistry"]}]})
    r = _chat(app_client, user, "remove chemistry", sid)
    assert "Nothing was modified" in r["text"] and "Available columns" in r["text"]

    # 7. Memory persisted: session endpoint and a fresh store see the workbook
    state = app_client.get(f"/api/chat/session/{sid}", headers=user["headers"]).json()
    assert state["preview"]["columns"] == ["Name", "Math", "Physics", "Total"]
    assert state["preferences"] == {"theme_id": "green", "chart_type": "pie"}
    loaded = app_client.portal.call(ConversationStore().load, sid)
    assert loaded.workbook.formulas == {"Total": "[Math]+[Physics]"}
    assert len(loaded.history) == 10  # 5 user messages + 5 replies

    # 8. History endpoint lists the conversation
    msgs = app_client.get(f"/api/chat/history/{sid}", headers=user["headers"]).json()
    assert msgs[0]["text"] == CSV_MSG and "preview" not in msgs[1]["action"]


def test_image_upload_extract_then_question(app_client, user, fake_llm):
    buf = io.BytesIO()
    Image.new("RGB", (120, 60), "white").save(buf, format="PNG")
    up = app_client.post("/api/upload/", headers=user["headers"],
                         files={"file": ("receipt.png", buf.getvalue(), "image/png")}).json()

    fake_llm.router_queue.append({"action": "extract", "source": "file"})
    fake_llm.vision_queue.append({"headers": ["Item", "Price"], "rows": [["Tea", 2.5], ["Cake", 4]],
                                  "summary": "Receipt", "description": "A café receipt."})
    r = _chat(app_client, user, "(process this file)", uploaded_file_path=up["file_path"],
              attached_file_name="receipt.png")
    sid = r["session_id"]
    assert r["action"]["preview"]["rows"] == [["Tea", 2.5], ["Cake", 4]]

    # Follow-up question about the image: no re-upload, no second vision call
    vision_calls = sum(1 for c in fake_llm.calls if c["images"])
    fake_llm.router_queue.append({"action": "answer"})
    fake_llm.rules.append(("UPLOADED FILE receipt.png", "It's a café receipt with 2 items."))
    r = _chat(app_client, user, "what is this image about?", sid)
    assert r["text"] == "It's a café receipt with 2 items."
    assert sum(1 for c in fake_llm.calls if c["images"]) == vision_calls


def test_optional_style_picker(app_client, user, fake_llm):
    fake_llm.router_queue.append({"action": "create", "source": "message", "wants_style_picker": True})
    r = _chat(app_client, user, "let me pick a theme.\n" + CSV_MSG)
    sid = r["session_id"]
    assert r["action"]["trigger"] == "hitl_theme"
    r = _chat(app_client, user, "__choice:theme_purple", sid)
    assert r["action"]["trigger"] == "hitl_graph"
    r = _chat(app_client, user, "__choice:graph_line", sid)
    assert r["action"]["trigger"] == "download" and r["action"]["chart"]["type"] == "line"
    state = app_client.get(f"/api/chat/session/{sid}", headers=user["headers"]).json()
    assert state["preferences"] == {"theme_id": "purple", "chart_type": "line"}


def test_template_from_description_is_editable(app_client, user, fake_llm):
    fake_llm.router_queue.append({"action": "create", "source": "none"})
    fake_llm.rules.append(("Design a complete workbook specification", {
        "title": "Invoice", "schema_type": "invoice", "sheets": [{"name": "Items", "sample_rows": 3, "columns": [
            {"name": "Item", "type": "text"}, {"name": "Qty", "type": "number"},
            {"name": "Price", "type": "currency"}, {"name": "Amount", "type": "currency", "formula": "=B2*C2"}]}]}))
    r = _chat(app_client, user, "make an invoice template")
    sid = r["session_id"]
    prev = r["action"]["preview"]
    assert prev["columns"] == ["Item", "Qty", "Price", "Amount"] and len(prev["rows"]) == 3
    for item, qty, price, amount in prev["rows"]:
        assert amount == qty * price  # Excel formula became a live formula

    fake_llm.router_queue.append({"action": "edit", "operations": [
        {"op": "add_rows", "rows": [{"Item": "Pen", "Qty": 2, "Price": 5}]}]})
    r = _chat(app_client, user, "add a row: Pen, 2, 5", sid)
    assert r["action"]["preview"]["rows"][-1] == ["Pen", 2, 5, 10]


def test_quota_error_message(app_client, user, fake_llm):
    fake_llm.router_queue.append(Exception("All providers exhausted (gemini: 429 rate limited)"))
    r = _chat(app_client, user, "hello")
    assert r["intent"] == "error" and r["action"]["trigger"] == "quota_exceeded"


def test_commands(app_client, user, fake_llm):
    assert "Quick Reference" in _chat(app_client, user, "/help")["text"]
    assert "No Excel file yet" in _chat(app_client, user, "/export")["text"]
