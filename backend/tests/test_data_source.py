"""Real data always beats a template, even when the planner gets the source wrong."""
import io
import os

WEATHER = (b"Date,City,Min_Temperature_C,Max_Temperature_C,Weather_Condition,Wind_Speed_kmh,Rainfall_mm\n"
           b"2026-10-01,Karachi,25,33,Sunny,,2.31\n2026-10-02,Karachi,25,34,Sunny,,10.29\n"
           b"2026-10-03,Karachi,25,34,Sunny,,0.18\n2026-10-04,Karachi,27,33,Sunny,,1.00\n")


def _chat(client, user, message, sid=None, **extra):
    r = client.post("/api/chat/", headers=user["headers"],
                    json={"message": message, "session_id": sid, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _upload(client, user, name="karachi_weather.csv", content=WEATHER):
    return client.post("/api/upload/", headers=user["headers"],
                       files={"file": (name, io.BytesIO(content), "text/csv")}).json()


def test_file_from_earlier_message_is_used_when_router_says_none(app_client, user, fake_llm):
    up = _upload(app_client, user)
    fake_llm.router_queue.append({"action": "answer"})
    sid = _chat(app_client, user, "here is my file", uploaded_file_path=up["file_path"],
                attached_file_name=up["file_name"])["session_id"]
    # The small model forgets the file: source "none" -> must still use it, not a template.
    fake_llm.router_queue.append({"action": "create", "source": "none"})
    r = _chat(app_client, user, "create a karachi weather analysis report", sid)
    prev = r["action"]["preview"]
    assert prev["columns"][:3] == ["Date", "City", "Min_Temperature_C"]
    assert prev["rows"][0][3] == 33 and "Sample rows" not in r["text"]
    assert r["action"]["chart"]["yKeys"] == ["Max_Temperature_C"]


def test_pasted_csv_wins_even_if_router_says_file(app_client, user, fake_llm):
    fake_llm.router_queue.append({"action": "create", "source": "file"})
    r = _chat(app_client, user, WEATHER.decode())
    assert r["action"]["preview"]["rows"][0][:2] == ["2026-10-01", "Karachi"]


def test_unrelated_new_sheet_does_not_reuse_old_file(app_client, user, fake_llm):
    up = _upload(app_client, user)
    fake_llm.router_queue.append({"action": "create", "source": "file"})
    sid = _chat(app_client, user, "make a sheet", uploaded_file_path=up["file_path"],
                attached_file_name=up["file_name"])["session_id"]
    fake_llm.router_queue.append({"action": "create", "source": "none"})
    fake_llm.rules.append(("Design a complete, professional workbook", {
        "title": "Monthly Budget", "sheets": [{"name": "Budget", "columns": [
            {"name": "Category", "type": "text"}, {"name": "Amount", "type": "currency"}],
            "sample_rows": 3}], "charts": []}))
    r = _chat(app_client, user, "create a monthly budget sheet", sid)
    assert r["action"]["preview"]["columns"] == ["Category", "Amount"]
    assert "Karachi" not in str(r["action"]["preview"]["rows"])


def test_existing_sheet_is_reused_for_a_dashboard_request(app_client, user, fake_llm):
    fake_llm.router_queue.append({"action": "create", "source": "message"})
    sid = _chat(app_client, user, WEATHER.decode())["session_id"]
    fake_llm.router_queue.append({"action": "create", "source": "none"})
    r = _chat(app_client, user, "now create a dashboard of it", sid)
    assert r["action"]["preview"]["rows"][0][1] == "Karachi"


def test_missing_upload_asks_to_reupload_instead_of_sample_data(app_client, user, fake_llm):
    up = _upload(app_client, user)
    fake_llm.router_queue.append({"action": "ask_clarification",
                                  "clarification_question": "What should I build?"})
    sid = _chat(app_client, user, "hi", uploaded_file_path=up["file_path"],
                attached_file_name=up["file_name"])["session_id"]  # file not read yet
    os.remove(up["file_path"])  # server restart wiped temporary uploads
    fake_llm.router_queue.append({"action": "create", "source": "file"})
    r = _chat(app_client, user, "create a dashboard from this file", sid)
    assert "upload the file again" in r["text"]
    assert r["action"].get("trigger") != "download"
