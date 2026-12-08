"""Memory hygiene, the journal module for /retro, and the eval harness (SPEC §6e.7-8)."""

import json

from fastapi.testclient import TestClient

from alias.agent import unbacked_memory_claim
from alias.evals import check_run, looks_like_json_dump, run_eval
from alias.llm import ModelClient
from alias.modules import ToolContext
from alias.modules.journal import read_job
from tests.conftest import content_chunks, fake_lmstudio, make_app, parse_sse, text_chunks, tool_call_chunks


def _chat(c, cid, text):
    return dict(parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": text}).text))


def test_unbacked_memory_claims():
    saved = [{"name": "remember", "ok": True}]
    assert unbacked_memory_claim("Done! I've saved that to your notes.", [])
    assert unbacked_memory_claim("Got it. I'll remember that you drive an E46.", [])
    assert unbacked_memory_claim("I have stored this in your profile.", [])
    assert unbacked_memory_claim("I've saved that to your notes.", saved) is None
    assert unbacked_memory_claim("I have added a function to calc.py.", []) is None          # not about memory
    assert unbacked_memory_claim("I remember you mentioned the E46 in your notes.", []) is None
    assert unbacked_memory_claim("I couldn't save it to your notes: the vault is read-only.", []) is None
    assert unbacked_memory_claim("I didn't save anything to your vault.", []) is None


def test_memory_warning_reaches_the_message(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio(script=[content_chunks("Sure, I've saved that to your notes.")])
    c = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = c.post("/api/conversations").json()["id"]
    ev = _chat(c, cid, "my car is an E46")
    assert "saved that to your notes" in ev["done"]["message"]["meta"]["memory_warning"]
    job = ev["done"]["message"]["meta"]["job_id"]
    assert any(e["kind"] == "memory_claim_unbacked" for e in c.get(f"/api/jobs/{job}").json()["events"])


def test_profile_cap(store, settings_box, tmp_path):
    settings_box["settings"].profile_max_chars = 1200              # the starter profile is ~700 characters
    big = "x" * 600
    transport, seen = fake_lmstudio(script=[
        tool_call_chunks("remember", {"text": "Prefers metric units.", "title": "about_you", "folder": "_profile"}),
        text_chunks("ok"),
        tool_call_chunks("remember", {"text": big, "title": "about_you", "folder": "_profile"}, "call_2"),
        text_chunks("ok"),
    ])
    c = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = c.post("/api/conversations").json()["id"]
    ev = _chat(c, cid, "I prefer metric units")
    assert ev["done"]["message"]["meta"]["tools"][0]["ok"]
    ev = _chat(c, cid, "and this long thing")
    t = ev["done"]["message"]["meta"]["tools"][0]
    assert not t["ok"] and t["error"]["code"] == "brain.profile_full" and "regular note" in t["error"]["hint"]
    assert big not in (tmp_path / "vault" / "_profile" / "about_you.md").read_text(encoding="utf-8")
    # The prompt carries at most the cap.
    assert len(seen[-1]["messages"][0]["content"]) < 20000


def test_journal_for_retro(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(script=[
        tool_call_chunks("read_file", {"path": "missing.txt"}), text_chunks("Couldn't."),     # a run with a tool error
        tool_call_chunks("recent_jobs", {"only_problems": True}), text_chunks("Looked."),
    ])
    c = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = c.post("/api/conversations").json()["id"]
    first = _chat(c, cid, "read missing.txt please")
    bad_job = first["done"]["message"]["meta"]["job_id"]
    _chat(c, cid, "/retro")
    listing = seen[3]["messages"][-1]["content"]
    assert bad_job in listing and "tool error" in listing and "read missing.txt" in listing
    assert "started the procedure /retro" in seen[2]["messages"][0]["content"]     # the journal module unblocks /retro

    ctx = ToolContext(services=c.app.state.core.registry.services, conversation_id=cid, job_id="j_other",
                      workspace=tmp_path)
    text = read_job(ctx, bad_job).output
    assert "-> read_file" in text and "<- ERROR read_file" in text and "Final reply:" in text
    assert read_job(ctx, "j_nope").error["code"] == "journal.unknown_job"


def test_eval_harness(tmp_path, settings_box, monkeypatch):
    monkeypatch.setenv("ALIAS_DATA_DIR", str(tmp_path / "data"))
    cases = {"runs": 2, "cases": [
        {"id": "write", "prompt": "write hi.py", "expect_tools": ["write_file"]},
        {"id": "dump", "prompt": "write x.py", "expect_tools": ["write_file"]},
        {"id": "recall", "prompt": "oil interval?", "notes": {"03_Resources/oil.md": "# Oil\n15,000 km"},
         "expect_any_tools": ["recall"], "expect_text": ["15,000"]},
    ]}
    path = tmp_path / "core.json"
    path.write_text(json.dumps(cases), encoding="utf-8")
    dump = '{"name": "write_file", "arguments": {"path": "x.py", "content": "1"}}'
    transport, seen = fake_lmstudio(script=[
        tool_call_chunks("write_file", {"path": "hi.py", "content": "print(1)\n"}), text_chunks("Done."),
        tool_call_chunks("write_file", {"path": "hi.py", "content": "print(1)\n"}), text_chunks("Done."),
        content_chunks(dump), content_chunks(dump),
        tool_call_chunks("recall", {"query": "oil"}), content_chunks("Every 15,000 km."),
        content_chunks("I don't know."),
    ])
    lines = []
    report = run_eval(path, settings=settings_box["settings"], client_factory=lambda url: ModelClient(url, transport=transport),
                      out=lines.append)
    by_id = {c["id"]: c for c in report["cases"]}
    assert by_id["write"]["passed"] == 2 and by_id["dump"]["passed"] == 0
    assert by_id["dump"]["failures"] == {"wrote a tool call as text": 2, "did not call write_file": 2}
    assert by_id["recall"]["passed"] == 1
    assert report["pass_rate"] == 0.5 and any(l.startswith("overall 3/6") for l in lines)
    assert (tmp_path / "data" / "evals").exists() and report["saved_to"].endswith("_core.json")
    assert not (tmp_path / "vault").exists()                          # sandboxed: nothing written outside temp


def test_each_eval_run_starts_from_a_fresh_sandbox(tmp_path, settings_box, monkeypatch):
    """A note saved in run 1 must not make run 2 answer "already saved" (seen live with Qwen4)."""
    monkeypatch.setenv("ALIAS_DATA_DIR", str(tmp_path / "data"))
    path = tmp_path / "core.json"
    path.write_text(json.dumps({"runs": 2, "cases": [{"id": "save", "prompt": "save: car is an E46",
                                                       "expect_tools": ["remember"]}]}), encoding="utf-8")
    transport, seen = fake_lmstudio(script=[
        tool_call_chunks("remember", {"text": "The car is a 2004 BMW E46."}), text_chunks("Saved."),
        tool_call_chunks("recall", {"query": "car"}), text_chunks("Nothing yet."),
    ])
    report = run_eval(path, settings=settings_box["settings"], client_factory=lambda url: ModelClient(url, transport=transport),
                      out=lambda line: None)
    run2_tool_result = json.dumps(seen[3]["messages"][-1])
    assert "E46" not in run2_tool_result                                # run 2 can't see run 1's note
    assert report["cases"][0]["passed"] == 1


def test_json_dump_detection_and_checks():
    assert looks_like_json_dump('{"name": "remember", "arguments": {"text": "x"}}')
    assert looks_like_json_dump("<tool_call>\n{...}")
    assert looks_like_json_dump('```json\n{"name": "write_file", "arguments": {}}\n```')
    assert not looks_like_json_dump('Here is the config:\n```json\n{"port": 8080}\n```')
    msg = {"content": "ok", "meta": {"tools": [{"name": "write_file", "ok": False}]}}
    assert check_run({"expect_tools": ["write_file"]}, msg) == ["write_file failed"]
    assert check_run({"forbid_tools": ["write_file"]}, msg) == ["called write_file"]
