from fastapi.testclient import TestClient

from tests.conftest import fake_lmstudio, make_app, parse_sse


def test_health_and_ui_served(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    assert client.get("/api/health").json()["app"] == "alias"
    page = client.get("/")
    assert page.status_code == 200 and "ALIAS" in page.text
    js = client.get("/static/app.js")
    assert js.status_code == 200 and js.headers["cache-control"] == "no-cache"


def test_status_reports_model_availability(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(models=("other-model",))
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    s = client.get("/api/status").json()
    assert s["lmstudio"]["ok"] is True
    assert s["model_available"] is False
    assert s["model_loaded"] is False
    assert "files" in s["active_modules"] and "python_runner" not in s["active_modules"]


def test_chat_round_trip_is_persisted_and_titled(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(reply="Hi from ALIAS")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = client.post("/api/conversations", json={}).json()["id"]
    resp = client.post(f"/api/conversations/{cid}/messages", json={"text": "Say hello please"})
    events = parse_sse(resp.text)
    kinds = [e for e, _ in events]
    assert kinds[0] == "user_saved" and kinds[-1] == "done" and "token" in kinds
    final = events[-1][1]["message"]
    assert final["content"] == "HifromALIAS"
    assert final["meta"]["steps"] == 1 and final["meta"]["tools"] == []

    conv = client.get(f"/api/conversations/{cid}").json()
    assert conv["conversation"]["title"] == "Say hello please"
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant"]
    assert seen[0]["messages"][0]["role"] == "system"
    tool_names = {t["function"]["name"] for t in seen[0]["tools"]}
    assert {"write_file", "read_file", "remember", "recall"} <= tool_names
    assert "run_python" not in tool_names          # off until the user enables it


def test_model_failure_is_recorded_not_lost(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(status=404, error_body={"error": {"message": "No models loaded."}})
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = client.post("/api/conversations", json={}).json()["id"]
    events = parse_sse(client.post(f"/api/conversations/{cid}/messages", json={"text": "hi"}).text)
    assert events[-1][0] == "error"
    saved = client.get(f"/api/conversations/{cid}").json()["messages"][-1]
    assert saved["meta"]["error"]["code"] == "model.not_loaded"
    job = client.get(f"/api/jobs/{saved['meta']['job_id']}").json()
    assert job["status"] == "failed"


def test_history_is_sent_on_follow_up(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(reply="ok")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = client.post("/api/conversations", json={}).json()["id"]
    client.post(f"/api/conversations/{cid}/messages", json={"text": "first"})
    client.post(f"/api/conversations/{cid}/messages", json={"text": "second"})
    roles = [m["role"] for m in seen[1]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]


def test_settings_validation(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    s = client.get("/api/settings").json()
    s["theme"]["accent"] = "not-a-color"
    assert client.put("/api/settings", json=s).status_code == 422
    s["theme"]["accent"] = "#ff8800"
    assert client.put("/api/settings", json=s).json()["theme"]["accent"] == "#ff8800"


def test_settings_put_does_not_clobber_modules(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    client.put("/api/modules/python_runner", json={"enabled": True})
    s = client.get("/api/settings").json()
    s["modules"] = {}
    client.put("/api/settings", json=s)
    assert settings_box["settings"].modules["python_runner"].enabled is True


def test_unknown_conversation_404(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    assert client.post("/api/conversations/c_nope/messages", json={"text": "x"}).status_code == 404


def test_modules_api(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    mods = {m["id"]: m for m in client.get("/api/modules").json()}
    assert {"files", "python_runner", "brain"} <= set(mods)
    assert mods["files"]["enabled"] and mods["files"]["healthy"]
    assert not mods["python_runner"]["enabled"] and mods["python_runner"]["warning"]

    on = client.put("/api/modules/python_runner", json={"enabled": True}).json()
    assert on["enabled"] is True
    changed = client.put("/api/modules/python_runner", json={"settings": {"max_timeout_s": 30}}).json()
    assert changed["settings"]["max_timeout_s"]["value"] == 30
    assert client.put("/api/modules/python_runner", json={"settings": {"nope": 1}}).status_code == 422
    assert client.put("/api/modules/not_a_module", json={"enabled": True}).status_code == 404


def test_brain_api(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    folders = {n["folder"] for n in client.get("/api/brain/notes").json()}
    assert "_profile" in folders

    path = client.post("/api/brain/remember", json={"text": "The MS43 ECU uses a C167 CPU.",
                                                    "title": "MS43 hardware", "folder": "03_Resources"}).json()["path"]
    assert path == "03_Resources/MS43_hardware.md"
    hits = client.get("/api/brain/search", params={"q": "C167"}).json()
    assert hits and hits[0]["path"] == path

    note = client.get("/api/brain/note", params={"path": path}).json()
    assert "C167" in note["content"]
    client.put("/api/brain/note", json={"path": path, "content": note["content"] + "\nEdited by hand.\n"})
    assert "Edited by hand" in client.get("/api/brain/note", params={"path": path}).json()["content"]

    assert client.get("/api/brain/note", params={"path": "../outside.md"}).status_code == 404
    assert client.put("/api/brain/note", json={"path": "_sources/x.md", "content": "x"}).status_code == 422
    assert client.put("/api/brain/note", json={"path": "notes.txt", "content": "x"}).status_code == 422
