"""The Map: edges come only from recorded facts."""

from fastapi.testclient import TestClient

from tests.conftest import fake_lmstudio, make_app, parse_sse, text_chunks, tool_call_chunks


def chat(client, text):
    cid = client.post("/api/conversations", json={}).json()["id"]
    parse_sse(client.post(f"/api/conversations/{cid}/messages", json={"text": text}).text)
    return cid


def test_map_records_what_happened(store, settings_box, tmp_path):
    script = [tool_call_chunks("remember", {"text": "The Juno-106 has a chorus.", "title": "Synth notes"}),
              tool_call_chunks("write_file", {"path": "patch.txt", "content": "chorus II"}, "call_2"),
              text_chunks("Saved."),
              tool_call_chunks("recall", {"query": "juno chorus"}),
              text_chunks("It has a chorus.")]
    transport, _ = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    c1 = chat(client, "remember my synth and save a patch")
    c2 = chat(client, "what does my synth have?")

    overview = client.get("/api/map").json()
    ids = {n["id"] for n in overview["nodes"]}
    assert f"conversation:{c1}" in ids and f"conversation:{c2}" in ids
    kinds = {(e["source"].split(":")[0], e["kind"], e["target"].split(":")[0]) for e in overview["edges"]}
    assert ("conversation", "wrote", "note") in kinds
    assert ("conversation", "recalled", "note") in kinds
    assert ("conversation", "produced", "artifact") in kinds
    assert ("conversation", "captured_as", "note") in kinds

    note = "note:00_Inbox/Synth_notes.md"
    focus = client.get("/api/map", params={"node": note}).json()
    by_id = {n["id"]: n for n in focus["nodes"]}
    assert by_id[note]["distance"] == 0 and "ai_written" in by_id[note]["flags"]
    users = {e["source"] for e in focus["edges"] if e["target"] == note}
    assert users == {f"conversation:{c1}", f"conversation:{c2}"}
    assert any(n["type"] == "transcript" for n in overview["nodes"])

    art = next(n for n in overview["nodes"] if n["type"] == "artifact")
    assert art["label"] == "patch.txt"
    assert client.get(f"/api/artifacts/{art['ref']}").json()["relpath"] == "patch.txt"
    assert client.get("/api/map", params={"node": "nonsense"}).status_code == 422


def test_orphan_flag(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    app = make_app(store, settings_box, transport, tmp_path)
    brain = app.state.core.brain
    lonely = brain.remember("nobody links here", title="Lonely", folder="03_Resources")
    data = TestClient(app).get("/api/map", params={"node": f"note:{lonely}"}).json()
    assert "orphan" in data["nodes"][0]["flags"]


def test_files_gallery(store, settings_box, tmp_path):
    script = [tool_call_chunks("write_file", {"path": "a.py", "content": "x = 1\n"}), text_chunks("ok"),
              tool_call_chunks("write_file", {"path": "b.json", "content": "{}"}), text_chunks("ok")]
    transport, _ = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    chat(client, "make a python file")
    chat(client, "make a json file")
    allf = client.get("/api/artifacts").json()
    assert [a["relpath"] for a in allf] == ["b.json", "a.py"] and allf[0]["conversation_title"]
    assert [a["relpath"] for a in client.get("/api/artifacts", params={"kind": "python"}).json()] == ["a.py"]
    assert [a["relpath"] for a in client.get("/api/artifacts", params={"q": "b.js"}).json()] == ["b.json"]
