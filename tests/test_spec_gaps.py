"""Rebuild phase 2, the gap loop (SPEC §6h.4): a build asks about its spec instead of guessing; a small REA
investigation answers; the answer becomes a cited addendum to SPEC.md; the build carries on."""

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from alias.modules import spec_gaps
from alias.rea import EVIDENCE_DIR, addendum_answered, check_addendum, check_spec, merge_addendum
from alias.worker import Worker
from tests.conftest import content_chunks, fake_lmstudio, make_app, text_chunks, tool_call_chunks
from tests.fake_rea import ev_id
from tests.test_rebuild import EV, GOOD_SPEC, STATEMENT, core_with, finished_rebuild, save_evidence, target  # noqa: F401

QUESTION = "How is the checksum at the end of a save computed: which bytes, what sum, how many bytes wide?"


def addendum(ev):
    return (f"# Answer to spec question 1\n\n## Answer\nThe checksum is the 16-bit sum of all bytes before it, little "
            f"endian ({ev}).\n\n## Acceptance examples\n- A save with bytes `01 02` ends in `03 00` ({ev}).\n\n"
            "## Unknowns\nNothing else.\n")


NOT_FOUND = "## Answer\nNot found. I read the save routine and its callers.\n\n## Unknowns\nThe checksum.\n"


def held_build(core, store, fake_rea, target, tmp_path):  # noqa: F811
    """A rebuild investigation, done, and a running build of it with one step."""
    src = finished_rebuild(core, store, fake_rea, target, tmp_path)
    b = core.projects.build_from(src["id"], "A save editor for my own game", "python_tk")
    store.run("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, blocked_by) "
              "VALUES ('s_b1', ?, 0, 'Build the save editor', 'Make the tests pass.', '[]', 'build', '[]')", (b["id"],))
    store.run("UPDATE projects SET status='running' WHERE id=?", (b["id"],))
    return src, core.projects.get(b["id"])


def test_the_gap_round_trip(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    tid = fake_rea.add_target(str(target), STATEMENT)["id"]       # the same target finished_rebuild uses
    ev = ev_id("inspect-pe-imports", str(target))
    script = [tool_call_chunks("report_spec_gap", {"question": QUESTION, "needed_for": "Saving edited files."}),
              text_chunks("Asked about the checksum."),
              # the gap investigation
              tool_call_chunks("rea_run", {"command": "inspect-pe-imports", "target": tid}, "call_2"),
              tool_call_chunks("write_file", {"path": "ADDENDUM.md", "content": addendum(ev)}, "call_3"),
              text_chunks("Answered."),
              # the build step again
              text_chunks("Built it with the checksum from Addendum 1.")]
    core, seen = core_with(store, tmp_path, settings_box, fake_rea, script)
    src, b = held_build(core, store, fake_rea, target, tmp_path)
    assert src["target_id"] == tid
    mods = core.projects.modules_for(b)
    assert "spec_gaps" in mods and "rea" not in mods

    w = Worker(core)
    w.acquire()
    assert w.tick("main")                                        # the build step asks instead of guessing
    b = core.projects.get(b["id"])
    assert b["status"] == "waiting" and "spec question 1" in b["error"]
    assert b["steps"][0]["status"] == "pending" and b["steps"][0]["attempts"] == 0
    gaps = core.projects.gaps(b["id"])
    assert len(gaps) == 1 and gaps[0]["status"] == "open" and gaps[0]["can_ask"] and gaps[0]["source_project_id"] == src["id"]
    held = store.list_messages(b["conversation_id"])[-1]
    assert "held: a question about the spec" in held["content"] and held["meta"]["gaps"] == [1]
    assert not w.tick("main")                                    # nothing runs while it waits

    b = core.projects.ask_gap(b["id"], 1)                        # Ask REA
    gap = core.projects.gaps(b["id"])[0]
    assert gap["status"] == "asking" and not gap["can_ask"]
    g = core.projects.get(gap["gap_project_id"])
    assert g["purpose"] == "gap" and g["lane"] == "rea" and g["status"] == "running"
    assert g["target_id"] == tid and g["source_project_id"] == src["id"]
    assert [s["outputs"] for s in g["steps"]] == [["ADDENDUM.md"]]
    assert core.projects.gaps(src["id"])[0]["id"] == gap["id"]   # shown on the investigation too

    assert w.tick("rea")                                         # the gap investigation answers
    brief = seen[2]["messages"][1]["content"]
    assert QUESTION in brief and "ADDENDUM.md answers ONE question" in brief and "## Data formats" in brief
    g = core.projects.get(g["id"])
    assert g["status"] == "done", g["error"]
    spec = (tmp_path / "projects" / src["id"] / "SPEC.md").read_text(encoding="utf-8")
    assert spec.startswith(GOOD_SPEC.rstrip()) and f"## Addendum 1: {QUESTION}" in spec and "### Answer" in spec
    copy = (tmp_path / "projects" / b["id"] / "spec" / "SPEC.md").read_text(encoding="utf-8")
    assert copy == spec                                          # the build's copy got the addendum
    assert core.projects.spec_status(core.projects.get(src["id"]))["ok"]   # cites the gap's Evidence: still passes
    assert core.projects.gaps(b["id"])[0]["status"] == "answered"
    b = core.projects.get(b["id"])
    assert b["status"] == "running"

    assert w.tick("main")                                        # the held step runs again, with the answer
    brief = seen[-1]["messages"][1]["content"]
    assert "answered: read its Addendum in the spec" in brief
    b = core.projects.get(b["id"])
    assert b["steps"][0]["status"] == "done" and b["status"] == "done"
    assert fake_rea.calls()                                      # REA really ran for the answer


def test_an_unanswerable_question_and_a_dismissed_one_let_the_build_go_on(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    src, b = held_build(core, store, fake_rea, target, tmp_path)
    ctx = SimpleNamespace(services=SimpleNamespace(store=store), project_id=b["id"])
    assert spec_gaps.report_spec_gap(ctx, QUESTION).ok
    assert spec_gaps.report_spec_gap(ctx, "What is the longest save name, in bytes?").ok
    store.run("UPDATE projects SET status='waiting' WHERE id=?", (b["id"],))
    assert spec_gaps.report_spec_gap(ctx, QUESTION.upper()).output.startswith("Spec question 1 is already recorded")

    core.projects.ask_gap(b["id"], 1)
    g = core.projects.get(core.projects.gaps(b["id"])[0]["gap_project_id"])
    gws = core.projects._workspace(g)
    gws.mkdir(parents=True, exist_ok=True)
    (gws / "ADDENDUM.md").write_text(NOT_FOUND, encoding="utf-8")
    store.run("UPDATE project_steps SET status='done' WHERE project_id=?", (g["id"],))
    core.projects._advance(g["id"])                              # finishes: REA couldn't tell
    assert core.projects.gaps(b["id"])[0]["status"] == "not_found"
    assert "## Addendum" not in (tmp_path / "projects" / src["id"] / "SPEC.md").read_text(encoding="utf-8")
    assert core.projects.get(b["id"])["status"] == "waiting"     # question 2 is still open

    core.projects.dismiss_gap(b["id"], 2)
    assert core.projects.get(b["id"])["status"] == "running"
    msgs = [m["content"] for m in store.list_messages(b["conversation_id"])]
    assert any("REA couldn't answer spec question 1" in m for m in msgs) and any("dismissed" in m for m in msgs)
    assert "dismissed" in spec_gaps.report_spec_gap(ctx, "What is the longest save name, in bytes?").error["message"]


def test_at_most_five_questions_then_the_user_reviews(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    _, b = held_build(core, store, fake_rea, target, tmp_path)
    ctx = SimpleNamespace(services=SimpleNamespace(store=store), project_id=b["id"])
    for i in range(spec_gaps.MAX_GAPS):
        assert spec_gaps.report_spec_gap(ctx, f"Question number {i} about the save format?").ok
    over = spec_gaps.report_spec_gap(ctx, "One question too many about saves?")
    assert over.error["code"] == "gap.limit_review"
    again = spec_gaps.report_spec_gap(ctx, "Yet another question about saves?")
    assert again.error["code"] == "gap.limit"                    # the review is asked for once
    assert len(core.projects.gaps(b["id"])) == spec_gaps.MAX_GAPS

    outcome = SimpleNamespace(trace=[{"name": "report_spec_gap", "ok": False, "error": over.error}])
    job = store.create_job("step", {}, b["conversation_id"], b["id"], "s_b1")
    assert core.projects._hold_for_gaps(b, b["steps"][0], job, outcome)
    b = core.projects.get(b["id"])
    assert b["status"] == "needs_review" and "more spec questions" in b["error"]
    assert b["steps"][0]["status"] == "pending" and b["steps"][0]["attempts"] == 0

    other = core.projects.create("plain", "A plain project")
    ctx2 = SimpleNamespace(services=SimpleNamespace(store=store), project_id=other["id"])
    assert spec_gaps.report_spec_gap(ctx2, QUESTION).error["code"] == "gap.not_a_build"
    assert core.projects.modules_for(other) is None


def test_the_addendum_gate(tmp_path):
    save_evidence(tmp_path)
    assert check_addendum(addendum(EV[0]), tmp_path) == []
    assert addendum_answered(addendum(EV[0])) and not addendum_answered(NOT_FOUND)
    problems = check_addendum("## Unknowns\nall\n", tmp_path)
    assert any("no 'Answer' section" in p for p in problems)
    problems = check_addendum(addendum("ev_" + "9" * 24), tmp_path)
    assert any("never saved" in p for p in problems)
    problems = check_addendum("## Answer\nIt works like this (" + EV[0] + "):\n\n```\nuVar1 = FUN_08001234(param_1);\n```\n",
                              tmp_path)
    assert any("decompiled code" in p for p in problems)
    merged = merge_addendum(GOOD_SPEC, addendum(EV[0]), 2, "Checksum?", "Added by ALIAS.")
    assert "## Addendum 2: Checksum?" in merged and "### Acceptance examples" in merged
    assert "# Answer to spec question 1" not in merged and check_spec(merged, tmp_path) == []
    other = tmp_path / "other"                                   # Evidence may live in a second workspace
    (other / EVIDENCE_DIR).mkdir(parents=True)
    (other / EVIDENCE_DIR / "001-y.json").write_text(json.dumps({"evidence_id": "ev_" + "d" * 24}), encoding="utf-8")
    cited = addendum("ev_" + "d" * 24)
    assert check_addendum(cited, tmp_path) and check_addendum(cited, [tmp_path, other]) == []


def test_api_spec_questions(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path, rea=fake_rea))
    t = fake_rea.add_target(str(target), STATEMENT)
    src = client.post("/api/rea/investigations", json={"target_id": t["id"], "question": "How are saves stored?",
                                                       "purpose": "rebuild", "systems": "save files"}).json()
    ws = tmp_path / "projects" / src["id"]
    save_evidence(ws, pseudo=True)
    (ws / "SPEC.md").write_text(GOOD_SPEC, encoding="utf-8")
    store.run("UPDATE projects SET status='done' WHERE id=?", (src["id"],))
    b = client.post(f"/api/projects/{src['id']}/build", json={"what": "A save editor"}).json()
    ctx = SimpleNamespace(services=SimpleNamespace(store=store), project_id=b["id"])
    assert spec_gaps.report_spec_gap(ctx, QUESTION).ok
    store.run("UPDATE projects SET status='waiting' WHERE id=?", (b["id"],))
    r = client.get(f"/api/projects/{b['id']}")
    assert r.json()["gaps"][0]["question"] == QUESTION and r.json()["gaps"][0]["can_ask"]
    assert client.post(f"/api/projects/{b['id']}/gaps/7/ask").status_code == 422
    r = client.post(f"/api/projects/{b['id']}/gaps/1/ask")
    assert r.status_code == 200
    gid = r.json()["gaps"][0]["gap_project_id"]
    assert client.get(f"/api/projects/{gid}").json()["purpose"] == "gap"
    assert client.post(f"/api/projects/{b['id']}/gaps/1/ask").status_code == 422          # already asking
    src_view = client.get(f"/api/projects/{src['id']}").json()
    assert [x["id"] for x in src_view["builds"]] == [b["id"]]                                # the gap is not a build
    assert src_view["gaps"][0]["gap_project_id"] == gid
    r = client.post(f"/api/projects/{b['id']}/gaps/1/dismiss")
    assert r.status_code == 200 and r.json()["status"] == "running"
    assert client.get(f"/api/projects/{gid}").json()["status"] == "cancelled"
    assert client.post(f"/api/projects/{b['id']}/pause").status_code == 200
    assert client.delete(f"/api/projects/{b['id']}").status_code == 200
    assert not store.rows("SELECT * FROM spec_gaps WHERE build_project_id=?", (b["id"],))
