"""Context discipline: meter, compaction and hand-off (alias/context.py, SPEC §6e.4)."""

import httpx
from fastapi.testclient import TestClient

from alias.config import Settings
from tests.conftest import content_chunks, fake_lmstudio, make_app, parse_sse, text_chunks

SUMMARY = "## Goal\n- build the ECU logger\n## Decisions\n- use 500 kbps CAN"


def seeded(store, n=6, size=2000):
    conv = store.create_conversation("Long chat")
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        store.add_message(conv["id"], role, f"turn {i} " + ("word " * (size // 5)))
    return conv["id"]


def client_for(store, settings_box, tmp_path, transport, **settings):
    settings_box["settings"] = Settings(**settings)
    return TestClient(make_app(store, settings_box, transport, tmp_path))


def test_long_chat_is_compacted_not_dropped(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(script=[content_chunks(SUMMARY), text_chunks("Sure.")])
    c = client_for(store, settings_box, tmp_path, transport, context_tokens=6000)
    cid = seeded(store)
    before = c.get(f"/api/conversations/{cid}/context").json()
    assert before["window"] == 6000 and before["source"] == "settings" and before["will_compact"]

    events = parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": "next question"}).text)
    names = [e for e, _ in events]
    assert names.index("compacting") < names.index("compacted") < names.index("done")
    compacted = dict(events)["compacted"]
    assert compacted["compacted"] == 4 and compacted["kept"] == 3

    # The summary request: fixed template, thinking off, old turns in, the newest turn not.
    ask = seen[0]["messages"]
    assert "## Constraints and preferences" in ask[0]["content"] and seen[0]["reasoning_effort"] == "none"
    assert "turn 0" in ask[1]["content"] and "next question" not in ask[1]["content"]
    # The real request: summary in the system prompt, recent turns verbatim, starting with the user.
    real = seen[1]["messages"]
    assert "use 500 kbps CAN" in real[0]["content"] and "compacted" in real[0]["content"]
    assert [m["role"] for m in real[1:]] == ["user", "assistant", "user"]
    assert real[1]["content"].startswith("turn 4") and real[-1]["content"] == "next question"

    meter = dict(events)["done"]["context"]
    assert meter["compactions"] == 1 and not meter["will_compact"]
    rows = store.rows("SELECT * FROM compactions WHERE conversation_id=?", (cid,))
    assert len(rows) == 1 and rows[0]["summary"] == SUMMARY

    # The next turn reuses the stored summary and doesn't compact again.
    parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": "and then?"}).text)
    assert len(seen) == 3 and "use 500 kbps CAN" in seen[2]["messages"][0]["content"]


def test_failed_compaction_falls_back_to_trimming(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(script=[content_chunks("Still here.")])
    calls = {"n": 0}

    def handler(request):
        if request.url.path.endswith("/chat/completions"):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(500, json={"error": {"message": "engine crashed"}})
        return transport.handle_request(request)

    c = client_for(store, settings_box, tmp_path, httpx.MockTransport(handler), context_tokens=6000)
    cid = seeded(store)
    events = dict(parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": "next question"}).text))
    assert events["compacted"]["error"]["code"] == "model.http_error"
    assert events["done"]["message"]["content"] == "Still here."
    sent = seen[-1]["messages"]
    assert sent[1]["role"] == "user" and len(sent) < 8          # oldest turns left out, newest kept
    job = events["done"]["message"]["meta"]["job_id"]
    assert any(e["kind"] == "history_trimmed" for e in c.get(f"/api/jobs/{job}").json()["events"])


def test_meter_without_a_known_window(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    c = client_for(store, settings_box, tmp_path, transport)
    cid = store.create_conversation("x")["id"]
    m = c.get(f"/api/conversations/{cid}/context").json()
    assert m["source"] == "default" and m["window"] == 8192 and m["history"] == 0 and m["fixed"] > 200
    assert c.post(f"/api/conversations/{cid}/compact").json()["compacted"] is None     # nothing to compact
    assert c.get("/api/conversations/nope/context").status_code == 404


def test_hand_off_starts_a_linked_chat(store, settings_box, tmp_path):
    brief = "## Goal\n- finish the logger\n## Next step\n- wire the CAN reader"
    transport, seen = fake_lmstudio(script=[content_chunks(brief), text_chunks("On it.")])
    c = client_for(store, settings_box, tmp_path, transport)
    cid = seeded(store, n=4, size=200)
    new = c.post(f"/api/conversations/{cid}/handoff").json()
    assert new["id"] != cid and new["title"] == "Continued: Long chat"
    assert "## Open questions" in seen[0]["messages"][0]["content"]
    msgs = c.get(f"/api/conversations/{new['id']}").json()["messages"]
    assert len(msgs) == 1 and "wire the CAN reader" in msgs[0]["content"]
    assert msgs[0]["meta"]["handoff_from"] == cid
    links = store.rows("SELECT * FROM links WHERE src_id=? AND dst_id=?", (new["id"], cid))
    assert links and links[0]["kind"] == "continues"
    # The fresh chat carries the brief into its first real turn.
    parse_sse(c.post(f"/api/conversations/{new['id']}/messages", json={"text": "go"}).text)
    assert "wire the CAN reader" in seen[1]["messages"][0]["content"]       # system prompt
    assert [m["role"] for m in seen[1]["messages"][1:]] == ["user"]
    empty = store.create_conversation("empty")["id"]
    assert c.post(f"/api/conversations/{empty}/handoff").status_code == 422
