"""The tool-calling loop end to end, with a scripted fake LM Studio."""

import json

from fastapi.testclient import TestClient

from tests.conftest import content_chunks, fake_lmstudio, make_app, parse_sse, text_chunks, tool_call_chunks


def chat(client, text):
    cid = client.post("/api/conversations", json={}).json()["id"]
    events = parse_sse(client.post(f"/api/conversations/{cid}/messages", json={"text": text}).text)
    return cid, events


def test_tool_call_writes_verified_artifact(store, settings_box, tmp_path):
    script = [tool_call_chunks("write_file", {"path": "hello.py", "content": "print('hello')\n"}),
              text_chunks("Wrote hello.py for you.")]
    transport, seen = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid, events = chat(client, "write a hello world python script")

    kinds = [e for e, _ in events]
    assert kinds.index("tool_start") < kinds.index("tool_end") < kinds.index("done")
    end = dict(events)["tool_end"]
    assert end["ok"] and end["name"] == "write_file"

    final = events[-1][1]["message"]
    meta = final["meta"]
    assert meta["steps"] == 2 and len(meta["tools"]) == 1
    [art] = meta["artifacts"]
    assert art["relpath"] == "hello.py" and art["status"] == "verified" and art["verification"]["kind"] == "python"
    assert "abspath" not in art

    # The model got the tool result back as a tool message tied to its call.
    second = seen[1]["messages"]
    assert second[-2]["role"] == "assistant" and second[-2]["tool_calls"][0]["function"]["name"] == "write_file"
    assert second[-1]["role"] == "tool" and second[-1]["tool_call_id"] == "call_1"
    assert json.loads(second[-1]["content"])["ok"] is True

    dl = client.get(f"/api/artifacts/{art['id']}/download")
    assert dl.status_code == 200 and dl.content == b"print('hello')\n"
    assert "attachment" in dl.headers["content-disposition"]
    preview = client.get(f"/api/artifacts/{art['id']}/preview")
    assert preview.headers["content-type"].startswith("text/plain") and "sandbox" in preview.headers["content-security-policy"]

    assert [a["id"] for a in client.get(f"/api/conversations/{cid}/artifacts").json()] == [art["id"]]
    job = client.get(f"/api/jobs/{meta['job_id']}").json()
    assert job["status"] == "done"
    assert [e["kind"] for e in job["events"]] == ["tool_call", "tool_result"]


def test_failed_verification_is_reported(store, settings_box, tmp_path):
    script = [tool_call_chunks("write_file", {"path": "bad.py", "content": "def broken(:\n"}),
              text_chunks("Done.")]
    transport, seen = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    _, events = chat(client, "write code")
    [art] = events[-1][1]["message"]["meta"]["artifacts"]
    assert art["status"] == "failed"
    tool_msg = json.loads(seen[1]["messages"][-1]["content"])
    assert tool_msg["files"][0]["verification"] == "failed"


def test_bad_arguments_go_back_to_the_model(store, settings_box, tmp_path):
    script = [tool_call_chunks("write_file", '{"path": "a.txt", "content": '),   # truncated JSON
              text_chunks("Sorry.")]
    transport, seen = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    _, events = chat(client, "x")
    end = dict(events)["tool_end"]
    assert not end["ok"] and end["error"]["code"] == "tool.bad_arguments"
    assert json.loads(seen[1]["messages"][-1]["content"])["retriable"] is True
    assert events[-1][0] == "done"


def test_path_escape_is_refused(store, settings_box, tmp_path):
    script = [tool_call_chunks("write_file", {"path": "../../evil.txt", "content": "x"}), text_chunks("ok")]
    transport, _ = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    _, events = chat(client, "x")
    assert dict(events)["tool_end"]["error"]["code"] == "path.invalid"
    assert not (tmp_path / "evil.txt").exists() and not (tmp_path.parent / "evil.txt").exists()


def test_disabled_module_tool_is_refused(store, settings_box, tmp_path):
    script = [tool_call_chunks("run_python", {"code": "print(1)"}), text_chunks("ok")]
    transport, _ = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    _, events = chat(client, "x")
    assert dict(events)["tool_end"]["error"]["code"] == "module.disabled"


def test_step_limit_stops_a_looping_model(store, settings_box, tmp_path):
    settings_box["settings"].agent_max_steps = 2
    loop = tool_call_chunks("list_files", {})
    transport, seen = fake_lmstudio(script=[loop, loop, loop, loop])
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    _, events = chat(client, "x")
    assert events[-1][0] == "error"
    assert events[-1][1]["message"]["meta"]["error"]["code"] == "agent.step_limit"
    assert len(seen) == 2


def test_the_model_is_told_to_wrap_up_before_the_round_limit(store, settings_box, tmp_path):
    settings_box["settings"].agent_max_steps = 6
    loop = tool_call_chunks("list_files", {})
    transport, seen = fake_lmstudio(script=[loop] * 8)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    chat(client, "x")
    assert len(seen) == 6
    notes = [[m for m in req["messages"] if "turns left for this task" in str(m.get("content"))] for req in seen]
    assert [len(n) for n in notes] == [0, 0, 0, 1, 1, 1]          # from round 4 of 6: 3 turns left
    assert notes[3][0]["role"] == "user"


def test_python_runner_when_enabled(store, settings_box, tmp_path):
    script = [tool_call_chunks("run_python", {"code": "open('out.txt','w').write('42')\nprint('done')"}),
              text_chunks("ok")]
    transport, _ = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    client.put("/api/modules/python_runner", json={"enabled": True})
    settings_box["settings"].always_allow = ["run_python"]     # as if the user chose "Always allow" (see test_approvals)
    _, events = chat(client, "run it")
    end = dict(events)["tool_end"]
    assert end["ok"] and "done" in end["output"]
    assert [a["relpath"] for a in events[-1][1]["message"]["meta"]["artifacts"]] == ["out.txt"]


def test_remember_then_recall_across_chats(store, settings_box, tmp_path):
    script = [tool_call_chunks("remember", {"text": "My favourite synth is the Juno-106.", "title": "Favourite synth"}),
              text_chunks("Saved."),
              tool_call_chunks("recall", {"query": "favourite synth"}),
              text_chunks("The Juno-106.")]
    transport, seen = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    chat(client, "remember my favourite synth is the Juno-106")
    _, events = chat(client, "what is my favourite synth?")
    end = dict(events)["tool_end"]
    assert end["ok"] and "00_Inbox/Favourite_synth.md" in end["output"]
    # The first chat was captured into the vault's inbox.
    notes = [n["path"] for n in client.get("/api/brain/notes", params={"folder": "00_Inbox/Conversations"}).json()]
    assert len(notes) == 2


def test_profile_goes_into_system_prompt(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(reply="ok")
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    chat(client, "hi")
    system = seen[0]["messages"][0]["content"]
    assert "About you" in system and "Memory (second brain)" in system


def test_imitated_history_annotation_is_stripped(store, settings_box, tmp_path):
    script = [tool_call_chunks("write_file", {"path": "a.md", "content": "# A\n"}),
              content_chunks("Created a.md.\n[Files from this reply: a.md (verified)]")]
    transport, _ = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    _, events = chat(client, "x")
    msg = events[-1][1]["message"]
    assert msg["content"] == "Created a.md." and msg["meta"]["artifacts"][0]["relpath"] == "a.md"
