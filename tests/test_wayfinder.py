"""Projects v2 / Wayfinder (SPEC §6e.6): planner questions, step kinds, blocked_by, frontier, tasks for the
user, decisions so far, and blocking edges on the Map."""

import json

import pytest
from fastapi.testclient import TestClient

from alias.graph import MapBuilder
from alias.projects import ProjectError, _validate_plan, frontier
from alias.worker import Worker
from tests.conftest import content_chunks, fake_lmstudio, make_app, parse_sse, tool_call_chunks
from tests.test_projects import make_core

QUESTIONS = {"questions": ["Which bus speed?", "Windows or Linux?"], "steps": []}
PLAN = {"questions": [], "steps": [
    {"title": "Find CAN libraries", "kind": "research", "instructions": "List Python CAN libraries.",
     "outputs": [], "blocked_by": []},
    {"title": "Plug in the adapter", "kind": "task", "instructions": "Connect the USB-CAN adapter.",
     "outputs": ["ignored.txt"], "blocked_by": [1]},
    {"title": "Write the logger", "kind": "build", "instructions": "Write logger.py.",
     "outputs": ["logger.py"], "blocked_by": [2, 3]},
    {"title": "Pick a storage format", "kind": "decision", "instructions": "CSV or SQLite?",
     "outputs": [], "blocked_by": [1, 9]},
]}


def test_validate_plan_kinds_and_edges():
    q, steps = _validate_plan(PLAN)
    assert q == [] and [s["kind"] for s in steps] == ["research", "task", "build", "decision"]
    assert steps[1]["outputs"] == []                                  # a step for the user produces no files
    assert steps[2]["blocked_by"] == [1]                              # 3 is not earlier than step 3: dropped
    assert steps[3]["blocked_by"] == [0]                              # 9 doesn't exist: dropped
    q, steps = _validate_plan(QUESTIONS, may_ask=True)
    assert q == QUESTIONS["questions"] and steps == []
    with pytest.raises(ValueError):
        _validate_plan(QUESTIONS, may_ask=False)                      # questions only once; then a plan is required
    _, steps = _validate_plan({"steps": [{"title": "a", "instructions": "b", "kind": "dance"}]})
    assert steps[0]["kind"] == "build" and steps[0]["blocked_by"] == []


def test_questions_are_answered_in_the_project_chat(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(script=[content_chunks(json.dumps(QUESTIONS)), content_chunks(json.dumps(PLAN))])
    app = make_app(store, settings_box, transport, tmp_path)
    c = TestClient(app)
    p = c.post("/api/projects", json={"name": "CAN logger", "goal": "Log CAN traffic"}).json()
    worker = Worker(app.state.core)
    worker.tick()
    assert "you may ask first" in seen[0]["messages"][0]["content"]
    detail = c.get(f"/api/projects/{p['id']}").json()
    assert detail["status"] == "clarifying" and detail["questions"]["asked"] == QUESTIONS["questions"]
    worker.tick()
    assert len(seen) == 1                                             # nothing to do until you answer
    msgs = c.get(f"/api/conversations/{p['conversation_id']}").json()["messages"]
    assert "Which bus speed?" in msgs[-1]["content"]

    n = len(seen)
    ev = dict(parse_sse(c.post(f"/api/conversations/{p['conversation_id']}/messages",
                               json={"text": "500 kbps, on Windows"}).text))
    assert len(seen) == n and "Planning with your answers" in ev["done"]["message"]["content"]
    assert c.get(f"/api/projects/{p['id']}").json()["status"] == "planning"

    worker.tick()
    planner = seen[-1]["messages"]
    assert "Don't ask questions" in planner[0]["content"]
    assert "Which bus speed?" in planner[1]["content"] and "500 kbps, on Windows" in planner[1]["content"]
    detail = c.get(f"/api/projects/{p['id']}").json()
    assert detail["status"] == "awaiting_approval"
    assert [s["blocked_by"] for s in detail["steps"]] == [[], [0], [1], [0]]
    plan_msg = c.get(f"/api/conversations/{p['conversation_id']}").json()["messages"][-1]["content"]
    assert "**(for you)**" in plan_msg and "_(after step 1)_" in plan_msg

    # Replanning never asks again; the answer endpoint only works while clarifying.
    assert c.post(f"/api/projects/{p['id']}/answer", json={"text": "x"}).status_code == 422


def test_skip_questions(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(script=[content_chunks(json.dumps(QUESTIONS)), content_chunks(json.dumps(PLAN))])
    app = make_app(store, settings_box, transport, tmp_path)
    c = TestClient(app)
    pid = c.post("/api/projects", json={"name": "X", "goal": "Y"}).json()["id"]
    Worker(app.state.core).tick()
    assert c.post(f"/api/projects/{pid}/answer", json={"text": ""}).json()["status"] == "planning"
    Worker(app.state.core).tick()
    assert "chose not to answer" in seen[-1]["messages"][1]["content"]


def test_frontier_tasks_and_decisions(store, tmp_path, settings_box):
    script = [content_chunks(json.dumps(PLAN)),
              content_chunks("python-can and cantools are the usual choices."),               # step 1 research
              content_chunks("Decision: SQLite, because queries are easier."),               # step 4 decision
              tool_call_chunks("write_file", {"path": "logger.py", "content": "print('log')\n"}),  # step 3 build
              content_chunks("Wrote logger.py.")]
    core, seen = make_core(store, tmp_path, settings_box, script)
    w = Worker(core)
    w.acquire()
    pid = core.projects.create("CAN", "Log CAN traffic")["id"]
    w.tick()
    core.projects.approve(pid)

    w.tick()                                                          # step 1 (research)
    assert "This is a research step" in seen[1]["messages"][1]["content"]
    w.tick()                                                          # step 3 waits for the task, so step 4 runs
    p = core.projects.get(pid)
    assert [s["status"] for s in p["steps"]] == ["done", "pending", "pending", "done"]
    brief4 = seen[2]["messages"][1]["content"]
    assert "Decisions so far" in brief4 and "python-can and cantools" in brief4
    assert "Start your summary with 'Decision: '" in brief4

    w.tick()                                                          # only the user's task is left
    assert len(seen) == 3
    p = core.projects.get(pid)
    assert p["status"] == "waiting" and frontier(p["steps"]) is None
    msgs = [m["content"] for m in store.list_messages(p["conversation_id"])]
    assert any("Waiting for you" in m and "Plug in the adapter" in m for m in msgs)
    with pytest.raises(ProjectError):
        core.projects.complete_task(pid, p["steps"][0]["id"])         # not a task step

    p = core.projects.complete_task(pid, p["steps"][1]["id"], "Adapter is on COM4.")
    assert p["status"] == "running" and p["steps"][1]["status"] == "done"
    assert [d["step"] for d in p["decisions"]] == [1, 4, 2]           # in the order they finished
    w.tick()                                                          # step 3 (build)
    brief3 = seen[3]["messages"][1]["content"]
    assert "Adapter is on COM4." in brief3 and "Decision: SQLite" in brief3
    assert "3. [current] Write the logger - build (after 2)" in brief3
    p = core.projects.get(pid)
    assert p["status"] == "done"


def test_plan_editing_with_kinds_blockers_and_renumbering(store, tmp_path, settings_box):
    script = [content_chunks(json.dumps(PLAN)), content_chunks("Found two."), content_chunks("Decision: CSV.")]
    core, _ = make_core(store, tmp_path, settings_box, script)
    w = Worker(core)
    w.acquire()
    pid = core.projects.create("CAN", "Log CAN traffic")["id"]
    w.tick(); core.projects.approve(pid); w.tick(); w.tick()          # steps 1 and 4 done, waiting on task 2
    assert core.projects.get(pid)["status"] == "waiting"
    with pytest.raises(ProjectError):
        core.projects.set_plan(pid, [{"title": "a", "instructions": "b", "kind": "nap"}])
    with pytest.raises(ProjectError):
        core.projects.set_plan(pid, [{"title": "a", "instructions": "b", "blocked_by": [3]}])   # itself
    # Done steps (old 1 and 4) become 1 and 2; the new step is 3 and may wait for both.
    p = core.projects.set_plan(pid, [{"title": "Log it", "instructions": "Write log.py", "kind": "build",
                                      "outputs": ["log.py"], "blocked_by": [1, 2]}])
    assert [(s["idx"], s["title"], s["status"]) for s in p["steps"]] == [
        (0, "Find CAN libraries", "done"), (1, "Pick a storage format", "done"), (2, "Log it", "pending")]
    assert p["steps"][1]["blocked_by"] == [0] and p["steps"][2]["blocked_by"] == [0, 1]
    assert frontier(p["steps"])["title"] == "Log it"

    graph = MapBuilder(store).build(f"project:{pid}")
    blocks = {(e["source"], e["target"]) for e in graph["edges"] if e["kind"] == "blocks"}
    ids = [f"step:{s['id']}" for s in p["steps"]]
    assert blocks == {(ids[0], ids[1]), (ids[0], ids[2]), (ids[1], ids[2])}
    assert any(n["detail"] == "decision step (done)" for n in graph["nodes"])


def test_task_done_endpoint(store, settings_box, tmp_path):
    plan = {"questions": [], "steps": [
        {"title": "Buy the adapter", "kind": "task", "instructions": "Buy a USB-CAN adapter.", "outputs": [],
         "blocked_by": []}]}
    transport, _ = fake_lmstudio(script=[content_chunks(json.dumps(plan))])
    app = make_app(store, settings_box, transport, tmp_path)
    c = TestClient(app)
    pid = c.post("/api/projects", json={"name": "X", "goal": "Y"}).json()["id"]
    w = Worker(app.state.core)
    w.tick()
    c.post(f"/api/projects/{pid}/approve")
    w.tick()
    p = c.get(f"/api/projects/{pid}").json()
    assert p["status"] == "waiting"
    sid = p["steps"][0]["id"]
    assert c.post(f"/api/projects/{pid}/steps/{sid}/done", json={"note": "Bought it."}).json()["status"] == "done"
    assert c.post(f"/api/projects/{pid}/steps/{sid}/done").status_code == 422
