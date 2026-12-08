"""Archive and delete for chats and projects (alias.cleanup)."""

from fastapi.testclient import TestClient

from tests.conftest import fake_lmstudio, make_app, parse_sse, text_chunks, tool_call_chunks


def chat(client, text):
    cid = client.post("/api/conversations", json={}).json()["id"]
    parse_sse(client.post(f"/api/conversations/{cid}/messages", json={"text": text}).text)
    return cid


def test_archive_hides_a_chat_and_restore_brings_it_back(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(reply="Hi.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    keep, hide = chat(client, "first"), chat(client, "second")

    assert client.post(f"/api/conversations/{hide}/archive").json()["archived_at"]
    assert [c["id"] for c in client.get("/api/conversations").json()] == [keep]
    assert [c["id"] for c in client.get("/api/conversations?archived=1").json()] == [hide]
    assert len(client.get(f"/api/conversations/{hide}").json()["messages"]) == 2     # nothing deleted

    assert client.post(f"/api/conversations/{hide}/unarchive").json()["archived_at"] is None
    assert {c["id"] for c in client.get("/api/conversations").json()} == {keep, hide}


def test_writing_in_an_archived_chat_restores_it(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(reply="Hi.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = chat(client, "first")
    client.post(f"/api/conversations/{cid}/archive")
    parse_sse(client.post(f"/api/conversations/{cid}/messages", json={"text": "again"}).text)
    assert [c["id"] for c in client.get("/api/conversations").json()] == [cid]


def test_rename(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(reply="Hi.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = chat(client, "first")
    assert client.post(f"/api/conversations/{cid}/rename", json={"title": " Car notes "}).json()["title"] == "Car notes"
    assert client.post("/api/conversations/c_nope/rename", json={"title": "x"}).status_code == 404


def test_delete_removes_the_chat_its_records_transcript_and_files(store, settings_box, tmp_path):
    script = [tool_call_chunks("write_file", {"path": "hello.py", "content": "print('hello')\n"}), text_chunks("Wrote it.")]
    transport, _ = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = chat(client, "write a hello world script")
    other = chat(client, "unrelated")
    workspace = tmp_path / "workspaces" / cid
    assert (workspace / "hello.py").is_file()
    [note] = store.rows("SELECT dst_id FROM links WHERE src_id=? AND kind='captured_as'", (cid,))
    assert (tmp_path / "vault" / note["dst_id"]).is_file()

    info = client.get(f"/api/conversations/{cid}/info").json()
    assert info["messages"] == 2 and info["files"] == 1 and info["project"] is None

    r = client.delete(f"/api/conversations/{cid}")
    assert r.status_code == 200 and r.json()["recycled"] is True
    assert client.get(f"/api/conversations/{cid}").status_code == 404
    assert not workspace.exists()
    assert not (tmp_path / "vault" / note["dst_id"]).exists()
    assert not store.rows("SELECT * FROM notes WHERE path=?", (note["dst_id"],))
    for table in ("messages", "jobs", "artifacts", "compactions"):
        assert not store.rows(f"SELECT * FROM {table} WHERE conversation_id=?", (cid,)), table
    assert not store.rows("SELECT * FROM links WHERE src_id=? OR dst_id=?", (cid, cid))
    assert not store.rows("SELECT * FROM events WHERE job_id NOT IN (SELECT id FROM jobs)")
    # the other chat is untouched
    assert len(client.get(f"/api/conversations/{other}").json()["messages"]) == 2
    assert client.delete(f"/api/conversations/{cid}").status_code == 404


def test_a_failed_recycle_deletes_nothing(store, settings_box, tmp_path):
    script = [tool_call_chunks("write_file", {"path": "a.txt", "content": "x"}), text_chunks("Done.")]
    transport, _ = fake_lmstudio(script=script)
    app = make_app(store, settings_box, transport, tmp_path)
    client = TestClient(app)
    cid = chat(client, "write a file")

    def locked(path):
        raise OSError("in use")
    app.state.cleanup.trash = locked
    r = client.delete(f"/api/conversations/{cid}")
    assert r.status_code == 409 and "Recycle Bin" in r.json()["detail"]
    assert len(client.get(f"/api/conversations/{cid}").json()["messages"]) == 2


def project(client, store, status="cancelled"):
    p = client.post("/api/projects", json={"name": "Converter", "goal": "A unit converter."}).json()
    store.run("UPDATE projects SET status=? WHERE id=?", (status, p["id"]))
    return p


def test_a_project_chat_is_deleted_with_its_project_only(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(reply="Hi.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    p = project(client, store)
    r = client.delete(f"/api/conversations/{p['conversation_id']}")
    assert r.status_code == 409 and "Converter" in r.json()["detail"]
    assert client.get(f"/api/conversations/{p['conversation_id']}/info").json()["project"]["id"] == p["id"]


def test_delete_project_removes_steps_chat_and_folder(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(reply="Hi.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    p = project(client, store)
    client.put(f"/api/projects/{p['id']}/plan", json={"steps": [{"title": "a", "instructions": "do a"}]})
    store.run("UPDATE projects SET status='cancelled' WHERE id=?", (p["id"],))
    folder = tmp_path / "projects" / p["id"]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "x.txt").write_text("x")

    r = client.delete(f"/api/projects/{p['id']}")
    assert r.status_code == 200 and r.json()["recycled"] is True
    assert client.get(f"/api/projects/{p['id']}").status_code == 404
    assert client.get(f"/api/conversations/{p['conversation_id']}").status_code == 404
    assert not store.rows("SELECT * FROM project_steps WHERE project_id=?", (p["id"],))
    assert not store.rows("SELECT * FROM links WHERE src_id=? OR dst_id=?", (p["id"], p["id"]))
    assert not folder.exists()


def test_a_working_project_cant_be_deleted_or_archived(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(reply="Hi.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    p = project(client, store, status="running")
    assert client.delete(f"/api/projects/{p['id']}").status_code == 409
    assert client.post(f"/api/projects/{p['id']}/archive").status_code == 409
    assert client.get(f"/api/projects/{p['id']}").status_code == 200


def test_archive_project_hides_it_and_its_chat(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(reply="Hi.")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    p = project(client, store, status="done")
    r = client.post(f"/api/projects/{p['id']}/archive")
    assert r.status_code == 200 and r.json()["archived_at"]
    assert client.get("/api/projects").json() == []
    assert [x["id"] for x in client.get("/api/projects?archived=1").json()] == [p["id"]]
    assert p["conversation_id"] not in [c["id"] for c in client.get("/api/conversations").json()]
    client.post(f"/api/projects/{p['id']}/unarchive")
    assert [x["id"] for x in client.get("/api/projects").json()] == [p["id"]]
    assert p["conversation_id"] in [c["id"] for c in client.get("/api/conversations").json()]
