"""The + button (alias.attachments) and the thinking level under the chat box."""

from fastapi.testclient import TestClient

from alias.config import RoleConfig
from alias.runtime import Target, with_reasoning
from tests.conftest import fake_lmstudio, make_app, parse_sse


def new_chat(client):
    return client.post("/api/conversations", json={}).json()["id"]


def upload(client, cid, name, data, folder=""):
    q = {"name": name} | ({"folder": folder} if folder else {})
    return client.post(f"/api/conversations/{cid}/attachments", params=q, content=data)


def test_attached_text_file_reaches_the_model_and_is_kept_with_the_message(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(reply="Got it.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = new_chat(client)
    r = upload(client, cid, "notes.txt", b"torque spec: 45 Nm\n")
    assert r.status_code == 200
    a = r.json()
    assert a["path"] == "attachments/notes.txt" and a["kind"] == "file" and a["size"] == 19
    assert (tmp_path / "workspaces" / cid / "attachments" / "notes.txt").read_bytes() == b"torque spec: 45 Nm\n"

    # the same name again gets a free name instead of overwriting
    assert upload(client, cid, "notes.txt", b"other").json()["path"] == "attachments/notes (2).txt"

    events = parse_sse(client.post(f"/api/conversations/{cid}/messages",
                                   json={"text": "what is the torque?", "attachments": [a["path"]]}).text)
    user = dict(events)["user_saved"]["message"]
    assert user["content"] == "what is the torque?"
    assert user["meta"]["attachments"][0]["name"] == "notes.txt"
    sent = seen[0]["messages"][-1]
    assert sent["role"] == "user" and "attachments/notes.txt" in sent["content"] and "torque spec: 45 Nm" in sent["content"]


def test_attached_folder_is_listed_for_the_model(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(reply="Ok.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = new_chat(client)
    folder = client.post(f"/api/conversations/{cid}/attachments/folder", params={"name": "proj"}).json()["path"]
    assert folder == "attachments/proj"
    assert upload(client, cid, "src/main.py", b"print(1)\n", folder).status_code == 200
    assert upload(client, cid, "README.md", b"# proj\n", folder).status_code == 200
    # a second folder with the same name doesn't mix with the first
    assert client.post(f"/api/conversations/{cid}/attachments/folder", params={"name": "proj"}).json()["path"] == "attachments/proj (2)"

    parse_sse(client.post(f"/api/conversations/{cid}/messages",
                          json={"text": "review it", "attachments": [folder + "/"]}).text)
    sent = seen[0]["messages"][-1]["content"]
    assert "folder attachments/proj/ (2 files" in sent and "attachments/proj/src/main.py" in sent


def test_attachment_paths_stay_inside_the_chat(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = new_chat(client)
    folder = client.post(f"/api/conversations/{cid}/attachments/folder", params={"name": "f"}).json()["path"]
    r = upload(client, cid, "../../../evil.txt", b"x", folder)        # ".." parts are dropped
    assert r.status_code == 200 and r.json()["path"] == "attachments/f/evil.txt"
    assert upload(client, cid, "x.txt", b"x", "../elsewhere").status_code == 422
    assert upload(client, cid, "..\\..\\up.txt", b"x").json()["path"] == "attachments/up.txt"
    # only attachments can be sent or removed this way
    assert client.post(f"/api/conversations/{cid}/messages", json={"text": "hi", "attachments": ["../settings.json"]}).status_code == 422
    assert client.post(f"/api/conversations/{cid}/messages", json={"text": "hi", "attachments": ["attachments/gone.txt"]}).status_code == 422
    assert client.delete(f"/api/conversations/{cid}/attachments", params={"path": "hello.py"}).status_code == 422


def test_remove_an_unsent_attachment(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = new_chat(client)
    path = upload(client, cid, "a.txt", b"x").json()["path"]
    assert client.delete(f"/api/conversations/{cid}/attachments", params={"path": path}).json()["removed"] is True
    assert not (tmp_path / "workspaces" / cid / "attachments" / "a.txt").exists()


def test_reasoning_level_is_sent_and_recorded(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(reply="Ok.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = new_chat(client)
    events = parse_sse(client.post(f"/api/conversations/{cid}/messages", json={"text": "hi", "reasoning": "none"}).text)
    assert seen[0]["reasoning_effort"] == "none" and "thinking_budget_tokens" not in seen[0]   # LM Studio: effort only
    assert events[-1][1]["message"]["meta"]["reasoning_level"] == "none"
    parse_sse(client.post(f"/api/conversations/{cid}/messages", json={"text": "again", "reasoning": "auto"}).text)
    assert "reasoning_effort" not in seen[1]                     # Auto: the role's setting (none set here)
    assert client.post(f"/api/conversations/{cid}/messages", json={"text": "x", "reasoning": "max"}).status_code == 422


def test_with_reasoning_for_llama_server():
    t = Target("chat", "llamacpp", "http://127.0.0.1:8080/v1", "qwen", "qwen", RoleConfig(), False,
               {"reasoning_effort": "medium"}, True)
    assert with_reasoning(t, "") == {"reasoning_effort": "medium"}
    assert with_reasoning(t, "none") == {"reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}}
    assert with_reasoning(t, "low") == {"reasoning_effort": "low", "thinking_budget_tokens": 1024}
    assert with_reasoning(t, "high")["thinking_budget_tokens"] == 16384
