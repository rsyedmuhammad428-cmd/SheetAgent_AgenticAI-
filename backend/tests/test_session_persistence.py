"""Conversation memory survives restarts and is shared across workers (DB-backed)."""
from app.agents.sheet_ops import Workbook
from app.services.conversation_store import ActiveFile, ChatState, ConversationStore


def _run(client, fn, *args):
    return client.portal.call(fn, *args)


def test_state_round_trip_with_new_store_instance(app_client):
    state = ChatState(session_id="persist-1", user_id="u1")
    state.add_turn("user", "make a sheet")
    state.add_turn("assistant", "done")
    state.workbook = Workbook(title="T", columns=["A"], rows=[{"A": 1}], formulas={"B": "[A]*2"})
    state.active_file = ActiveFile(path="/x/y.png", name="y.png", extracted=True, rows=[{"A": 1}])
    state.preferences = {"theme_id": "green"}
    state.log_ops(["Created T"])

    _run(app_client, ConversationStore().save, state)
    # A different store instance = another worker / a restarted process.
    loaded = _run(app_client, ConversationStore().load, "persist-1")
    assert loaded is not None
    assert [t.content for t in loaded.history] == ["make a sheet", "done"]
    assert loaded.workbook.rows == [{"A": 1}] and loaded.workbook.formulas == {"B": "[A]*2"}
    assert loaded.active_file.name == "y.png" and loaded.active_file.rows == [{"A": 1}]
    assert loaded.preferences["theme_id"] == "green"
    assert loaded.operations == ["Created T"]


def test_update_overwrites_and_delete_removes(app_client):
    store = ConversationStore()
    s = ChatState(session_id="persist-2", user_id="u1")
    _run(app_client, store.save, s)
    s.preferences["chart_type"] = "pie"
    _run(app_client, store.save, s)
    assert _run(app_client, store.load, "persist-2").preferences == {"chart_type": "pie"}
    _run(app_client, store.delete, "persist-2")
    assert _run(app_client, store.load, "persist-2") is None


def test_history_is_capped(app_client):
    s = ChatState(session_id="persist-3")
    for i in range(100):
        s.add_turn("user", f"m{i}")
    assert len(s.history) == 40 and s.history[-1].content == "m99"


def test_old_chats_rebuild_memory_from_messages(app_client, user, fake_llm):
    """Chats stored before memory existed get their history from chat_messages."""
    fake_llm.router_queue += [{"action": "answer"}, {"action": "answer"}]
    fake_llm.default = "Sure."
    h = user["headers"]
    sid = app_client.post("/api/chat/", headers=h, json={"message": "my name is Raza"}).json()["session_id"]
    _run(app_client, ConversationStore().delete, sid)  # simulate missing memory
    app_client.post("/api/chat/", headers=h, json={"message": "what is my name?", "session_id": sid})
    router_prompt = [c for c in fake_llm.calls if c["system"] and "planner" in c["system"]][-1]["prompt"]
    assert "USER: my name is Raza" in router_prompt
