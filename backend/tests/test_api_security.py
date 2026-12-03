"""Authentication and per-user file isolation."""
import io

from tests.conftest import make_user


def _upload(client, user, name="data.csv", content=b"Name,Score\nAli,80\n"):
    return client.post("/api/upload/", headers=user["headers"],
                       files={"file": (name, io.BytesIO(content), "text/csv")})


def test_endpoints_require_auth(app_client):
    assert app_client.post("/api/chat/", json={"message": "hi"}).status_code == 401
    assert app_client.post("/api/upload/", files={"file": ("a.csv", b"a,b\n1,2", "text/csv")}).status_code == 401
    assert app_client.get("/api/download/excel/x.xlsx").status_code == 401
    assert app_client.get("/api/download/list").status_code == 401
    assert app_client.get("/api/chat/history").status_code == 401
    bad = {"Authorization": "Bearer not-a-token"}
    assert app_client.post("/api/chat/", json={"message": "hi"}, headers=bad).status_code == 401


def test_legacy_routes_disabled_by_default(app_client, user):
    assert app_client.get("/api/workspace/", headers=user["headers"]).status_code == 404
    assert app_client.post("/api/agent/run", json={}).status_code == 404


def test_upload_goes_to_user_folder(app_client, user):
    r = _upload(app_client, user, name="../../evil name.csv")
    assert r.status_code == 200, r.text
    body = r.json()
    assert user["id"] in body["file_path"]
    assert ".." not in body["file_name"] and "/" not in body["file_name"]


def test_upload_rejects_bad_type_and_empty(app_client, user):
    assert _upload(app_client, user, name="x.exe").status_code == 400
    assert _upload(app_client, user, content=b"").status_code == 400


def test_cannot_use_another_users_upload(app_client, user, other_user):
    path = _upload(app_client, other_user).json()["file_path"]
    r = app_client.post("/api/chat/", headers=user["headers"],
                        json={"message": "extract this", "uploaded_file_path": path})
    assert r.status_code == 403


def test_cannot_read_arbitrary_paths(app_client, user, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    for path in (str(secret), "/etc/passwd", "C:/Windows/win.ini"):
        r = app_client.post("/api/chat/", headers=user["headers"],
                            json={"message": "read this", "uploaded_file_path": path})
        assert r.status_code == 403, path


def test_download_is_owner_only(app_client, user, other_user):
    from app.services.workspace_service import workspace_service
    d = workspace_service.user_dir("excels", other_user["id"])
    (d / "Report_abc.xlsx").write_bytes(b"PK fake")
    assert app_client.get("/api/download/excel/Report_abc.xlsx", headers=other_user["headers"]).status_code == 200
    assert app_client.get("/api/download/excel/Report_abc.xlsx", headers=user["headers"]).status_code == 404
    names = [f["filename"] for f in app_client.get("/api/download/list", headers=user["headers"]).json()["files"]]
    assert "Report_abc.xlsx" not in names


def test_download_rejects_traversal(app_client, user):
    for name in ("..%2F..%2Fsecret.xlsx", "evil.txt", "a..b.xlsx"):
        assert app_client.get(f"/api/download/excel/{name}", headers=user["headers"]).status_code in (400, 404)


def test_chat_sessions_are_private(app_client, user, other_user, fake_llm):
    fake_llm.router_queue.append({"action": "answer"})
    sid = app_client.post("/api/chat/", headers=user["headers"], json={"message": "hello"}).json()["session_id"]
    for method, url in (("get", f"/api/chat/history/{sid}"), ("get", f"/api/chat/session/{sid}"),
                        ("delete", f"/api/chat/history/{sid}")):
        r = getattr(app_client, method)(url, headers=other_user["headers"])
        assert r.status_code == 403, url
    r = app_client.post("/api/chat/", headers=other_user["headers"], json={"message": "hi", "session_id": sid})
    assert r.status_code == 403


def test_production_requires_real_secret(monkeypatch):
    import pytest
    from app.config import Settings
    with pytest.raises(Exception):
        Settings(environment="production", secret_key="dev-secret-change-in-production")
    s = Settings(environment="production", secret_key="x" * 40, cors_origins="https://a.com, https://b.com")
    assert s.cors_origin_list == ["https://a.com", "https://b.com"]
    assert Settings(cors_origins='["http://x"]').cors_origin_list == ["http://x"]
