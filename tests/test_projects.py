"""Projects run by the worker: plan, approve, steps with a verifier gate, retries, recovery."""

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from alias.core import build_core
from alias.llm import ModelClient
from alias.projects import ProjectError
from alias.worker import Worker, pid_alive, status as worker_status
from tests.conftest import content_chunks, fake_lmstudio, make_app, text_chunks, tool_call_chunks

PLAN = {"steps": [
    {"title": "Write the script", "instructions": "Create conv.py that converts km to miles.", "outputs": ["conv.py"]},
    {"title": "Write the readme", "instructions": "Create README.md explaining conv.py.", "outputs": ["README.md"]},
]}


def make_core(store, tmp_path, settings_box, script):
    transport, seen = fake_lmstudio(script=script)
    core = build_core(store, tmp_path, lambda: settings_box["settings"],
                      lambda url: ModelClient(url, transport=transport), git_exe=None)
    return core, seen


def happy_script():
    return [content_chunks(json.dumps(PLAN)),
            tool_call_chunks("write_file", {"path": "conv.py", "content": "print(1.609)\n"}),
            text_chunks("Wrote conv.py."),
            tool_call_chunks("write_file", {"path": "README.md", "content": "# conv\nConverts km.\n"}, "call_2"),
            text_chunks("Wrote README.md.")]


def test_full_project_lifecycle(store, tmp_path, settings_box):
    core, seen = make_core(store, tmp_path, settings_box, happy_script())
    worker = Worker(core)
    assert worker.acquire()
    p = core.projects.create("Converter", "A km to miles converter with a README.")
    assert p["status"] == "planning" and p["conversation_id"]

    assert worker.tick()                                          # plans
    p = core.projects.get(p["id"])
    assert p["status"] == "awaiting_approval"
    assert [s["title"] for s in p["steps"]] == ["Write the script", "Write the readme"]
    assert seen[0]["response_format"]["type"] == "json_schema"
    assert not worker.tick() or core.projects.get(p["id"])["status"] == "awaiting_approval"   # nothing runs unapproved

    core.projects.approve(p["id"])
    assert worker.tick()                                          # step 1
    p = core.projects.get(p["id"])
    assert [s["status"] for s in p["steps"]] == ["done", "pending"]
    assert p["steps"][0]["summary"] == "Wroteconv.py."              # text_chunks drops spaces
    brief = seen[1]["messages"][1]["content"]
    assert "YOUR STEP NOW (1 of 2)" in brief and "conv.py" in brief and "Goal:" in brief
    assert seen[1]["messages"][0]["role"] == "system" and len(seen[1]["messages"]) == 2   # fresh context

    assert worker.tick()                                          # step 2 -> project done
    p = core.projects.get(p["id"])
    assert p["status"] == "done" and all(s["status"] == "done" for s in p["steps"])
    assert "conv.py" in seen[3]["messages"][1]["content"]           # step 2 sees step 1's file

    files = core.artifacts.list_for(p["conversation_id"])
    assert {f["relpath"] for f in files} == {"conv.py", "README.md"}
    assert all(f["project_id"] == p["id"] and f["status"] == "verified" for f in files)
    ws = tmp_path / "projects" / p["id"]
    assert (ws / "conv.py").exists()
    msgs = [m["content"] for m in store.list_messages(p["conversation_id"])]
    assert any("Here is the plan" in m for m in msgs) and any("Project complete" in m for m in msgs)


def test_gate_retries_then_needs_review(store, tmp_path, settings_box):
    settings_box["settings"].step_max_attempts = 2
    lazy = text_chunks("I did it.")             # claims success, writes nothing
    core, seen = make_core(store, tmp_path, settings_box, [content_chunks(json.dumps(PLAN)), lazy, lazy])
    w = Worker(core)
    w.acquire()
    pid = core.projects.create("X", "goal")["id"]
    w.tick()
    core.projects.approve(pid)
    w.tick()
    step = core.projects.get(pid)["steps"][0]
    assert step["status"] == "pending" and step["attempts"] == 1 and "conv.py" in step["error"]
    w.tick()
    p = core.projects.get(pid)
    assert p["status"] == "needs_review" and p["steps"][0]["status"] == "failed"
    assert "previous attempt at this step failed" in seen[2]["messages"][1]["content"]   # repair feedback
    core.projects.retry_step(pid, p["steps"][0]["id"])
    p = core.projects.get(pid)
    assert p["status"] == "running" and p["steps"][0]["attempts"] == 0


def test_failed_file_check_fails_the_step(store, tmp_path, settings_box):
    settings_box["settings"].step_max_attempts = 1
    script = [content_chunks(json.dumps(PLAN)),
              tool_call_chunks("write_file", {"path": "conv.py", "content": "def broken(:\n"}),
              text_chunks("done")]
    core, _ = make_core(store, tmp_path, settings_box, script)
    w = Worker(core)
    w.acquire()
    pid = core.projects.create("X", "goal")["id"]
    w.tick(); core.projects.approve(pid); w.tick()
    p = core.projects.get(pid)
    assert p["status"] == "needs_review" and "failed its check" in p["steps"][0]["error"]


def test_recovery_reruns_only_the_interrupted_step(store, tmp_path, settings_box):
    core, _ = make_core(store, tmp_path, settings_box, happy_script())
    w = Worker(core)
    w.acquire()
    pid = core.projects.create("X", "goal")["id"]
    w.tick(); core.projects.approve(pid); w.tick()                  # step 1 done
    step2 = core.projects.get(pid)["steps"][1]
    # Simulate a worker killed in the middle of step 2.
    store.run("UPDATE project_steps SET status='running' WHERE id=?", (step2["id"],))
    store.create_job("step", {}, None, pid, step2["id"])
    jobs_step1 = store.rows("SELECT COUNT(*) AS n FROM jobs WHERE kind='step' AND step_id=?",
                            (core.projects.get(pid)["steps"][0]["id"],))[0]["n"]
    w2 = Worker(core)
    w2.acquire()
    assert core.projects.recover() == 1
    assert store.rows("SELECT status FROM jobs WHERE step_id=? ORDER BY created_at DESC LIMIT 1",
                      (step2["id"],))[0]["status"] == "interrupted"
    w2.tick()
    p = core.projects.get(pid)
    assert p["status"] == "done"
    assert store.rows("SELECT COUNT(*) AS n FROM jobs WHERE kind='step' AND step_id=?",
                      (p["steps"][0]["id"],))[0]["n"] == jobs_step1    # step 1 never re-ran


def test_pause_stops_before_the_next_round(store, tmp_path, settings_box):
    core, seen = make_core(store, tmp_path, settings_box, happy_script())
    w = Worker(core)
    w.acquire()
    pid = core.projects.create("X", "goal")["id"]
    w.tick(); core.projects.approve(pid)
    core.projects.pause(pid)
    assert not w.tick() or core.projects.get(pid)["steps"][0]["status"] == "pending"
    # A step stopped from inside goes back to pending without using an attempt.
    store.run("UPDATE projects SET status='running' WHERE id=?", (pid,))
    core.projects.run_step(pid, should_stop=lambda: True)
    s = core.projects.get(pid)["steps"][0]
    assert s["status"] == "pending" and s["attempts"] == 0


def test_plan_editing_rules(store, tmp_path, settings_box):
    core, _ = make_core(store, tmp_path, settings_box, [content_chunks(json.dumps(PLAN))])
    w = Worker(core)
    w.acquire()
    pid = core.projects.create("X", "goal")["id"]
    with pytest.raises(ProjectError):
        core.projects.approve(pid)                               # still planning
    w.tick()
    with pytest.raises(ValueError):
        core.projects.set_plan(pid, [{"title": "", "instructions": "x"}])
    with pytest.raises(ValueError):
        core.projects.set_plan(pid, [{"title": "a", "instructions": "b", "outputs": ["../../evil.py"]}])
    p = core.projects.set_plan(pid, [{"title": "Only", "instructions": "Do it", "outputs": ["a.txt"]}])
    assert [s["title"] for s in p["steps"]] == ["Only"] and p["steps"][0]["outputs"] == ["a.txt"]
    core.projects.replan(pid)
    assert core.projects.get(pid)["status"] == "planning" and not core.projects.get(pid)["steps"]


def test_bad_plan_from_model_fails_cleanly(store, tmp_path, settings_box):
    core, _ = make_core(store, tmp_path, settings_box, [content_chunks("not json"), content_chunks('{"steps": []}')])
    w = Worker(core)
    w.acquire()
    pid = core.projects.create("X", "goal")["id"]
    w.tick()
    p = core.projects.get(pid)
    assert p["status"] == "failed" and "not a valid plan" in p["error"]


def test_worker_lock(store, tmp_path, settings_box):
    core, _ = make_core(store, tmp_path, settings_box, [])
    other = os.getppid()                                          # a live process that isn't us
    assert pid_alive(other) and not pid_alive(999_999_999)
    store.run("INSERT INTO workers (id, pid, started_at, heartbeat) VALUES ('main', ?, ?, ?)",
              (other, time.time(), time.time()))
    assert not Worker(core).acquire()                            # another live worker holds the lock
    store.run("UPDATE workers SET heartbeat=? WHERE id='main'", (time.time() - 60,))
    w = Worker(core)
    assert w.acquire() and w.still_owner()                       # stale lock is taken over
    st = worker_status(store)
    assert st["alive"] and st["pid"] == os.getpid()


def test_projects_api_and_project_chat(store, settings_box, tmp_path):
    script = [content_chunks(json.dumps(PLAN)), text_chunks("Sure.")]
    transport, seen = fake_lmstudio(script=script)
    app = make_app(store, settings_box, transport, tmp_path)
    client = TestClient(app)
    p = client.post("/api/projects", json={"name": "Conv", "goal": "Build a converter"}).json()
    assert client.get("/api/projects").json()[0]["id"] == p["id"]
    assert client.post(f"/api/projects/{p['id']}/approve").status_code == 422       # not planned yet
    assert client.post(f"/api/projects/{p['id']}/explode").status_code == 404
    assert client.get("/api/projects/p_missing").status_code == 404

    Worker(app.state.core).tick()
    detail = client.get(f"/api/projects/{p['id']}").json()
    assert detail["status"] == "awaiting_approval" and len(detail["steps"]) == 2 and "worker" in detail
    bad = client.put(f"/api/projects/{p['id']}/plan", json={"steps": [{"title": "a", "instructions": "b",
                                                                        "outputs": ["C:/x.py"]}]})
    assert bad.status_code == 422

    # Chat inside the project's conversation: project context in the prompt.
    client.post(f"/api/conversations/{p['conversation_id']}/messages", json={"text": "how is it going?"})
    system = seen[-1]["messages"][0]["content"]
    assert "belongs to the project 'Conv'" in system and "Write the script" in system
