"""Approval gate: risky operations ask in Chat, follow the plan in projects, hardline never runs."""

import json
import threading
import time

from fastapi.testclient import TestClient

from alias import approvals
from alias.config import ModuleConfig
from tests.conftest import fake_lmstudio, make_app, parse_sse, text_chunks, tool_call_chunks


def test_hardline_blocks_disk_wipes_but_ordinary_code_asks(tmp_path):
    def verdict(code, always=()):
        return approvals.check("run_python", "exec", {"code": code}, tmp_path, list(always)).action

    for bad in ["import shutil; shutil.rmtree('C:/')", "import os; os.system('format C: /q')",
                "subprocess.run(['powershell', 'Remove-Item -Recurse -Force C:\\\\'])",
                "os.system('shutdown /s /t 0')", "os.system('vssadmin delete shadows /all')",
                "subprocess.run('Clear-Disk -Number 0', shell=True)"]:
        assert verdict(bad) == "block", bad
    assert verdict("print(sum(range(10)))") == "ask"
    assert verdict("import shutil; shutil.rmtree('build')") == "ask"        # deleting a workspace folder is fine to ask
    assert verdict("print(1)", always=["run_python"]) == "allow"
    assert verdict("os.system('format C:')", always=["run_python"]) == "block"   # "always" never overrides hardline
    assert approvals.check("read_file", "read", {"path": "a"}, tmp_path, []).action == "allow"


def test_hardline_reads_the_script_a_path_points_to(tmp_path):
    (tmp_path / "wipe.py").write_text("import shutil\nshutil.rmtree('D:\\\\')\n", encoding="utf-8")
    assert approvals.check("run_python", "exec", {"path": "wipe.py"}, tmp_path, []).action == "block"
    assert "shutil.rmtree" in approvals.preview("run_python", {"path": "wipe.py"}, tmp_path)


def test_broker_times_out_closed():
    broker = approvals.ApprovalBroker()
    rid = broker.open({"name": "run_python", "conversation_id": "c"})
    assert [p["id"] for p in broker.pending("c")] == [rid]
    assert broker.wait(rid, timeout_s=0.05) == "timeout"
    assert broker.pending() == [] and broker.resolve(rid, "once") is None


def _chat_with_approval(store, settings_box, tmp_path, decision):
    settings_box["settings"].modules["python_runner"] = ModuleConfig(enabled=True)
    script = [tool_call_chunks("run_python", {"code": "print('ran-' + 'ok')"}), text_chunks("Finished.")]
    transport, seen = fake_lmstudio(script=script)
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = client.post("/api/conversations", json={}).json()["id"]
    answered = {}

    def click():
        for _ in range(200):
            pending = client.get("/api/approvals", params={"conversation_id": cid}).json()
            if pending:
                assert "ran-" in pending[0]["preview"]
                answered["r"] = client.post(f"/api/approvals/{pending[0]['id']}", json={"decision": decision})
                return
            time.sleep(0.02)

    t = threading.Thread(target=click)
    t.start()
    events = parse_sse(client.post(f"/api/conversations/{cid}/messages", json={"text": "run it"}).text)
    t.join(5)
    assert answered["r"].status_code == 200
    return events, seen, client


def test_chat_asks_and_runs_after_approval(store, settings_box, tmp_path):
    events, seen, client = _chat_with_approval(store, settings_box, tmp_path, "always")
    kinds = [e for e, _ in events]
    assert kinds.index("approval_request") < kinds.index("approval_resolved") < kinds.index("tool_end")
    end = dict(events)["tool_end"]
    assert end["ok"] and "ran-ok" in end["output"]
    assert settings_box["settings"].always_allow == ["run_python"]


def test_chat_deny_is_reported_to_the_model_and_nothing_runs(store, settings_box, tmp_path):
    events, seen, _ = _chat_with_approval(store, settings_box, tmp_path, "deny")
    end = dict(events)["tool_end"]
    assert not end["ok"] and end["error"]["code"] == "approval.denied"
    tool_msg = json.loads(seen[1]["messages"][-1]["content"])
    assert tool_msg["error"]["code"] == "approval.denied"


def test_unattended_step_follows_the_approved_plan(store, settings_box, tmp_path):
    settings_box["settings"].modules["python_runner"] = ModuleConfig(enabled=True)
    script = [tool_call_chunks("run_python", {"code": "print(42)"}), text_chunks("ok"),
              tool_call_chunks("run_python", {"code": "print(42)"}), text_chunks("ok")]
    transport, _ = fake_lmstudio(script=script)
    app = make_app(store, settings_box, transport, tmp_path)
    agent = app.state.core.agent
    cid = store.create_conversation(title="t")["id"]

    def run(approver):
        job = store.create_job("step", {}, cid, None)
        gen = agent.loop([{"role": "user", "content": "x"}], agent.context_for(cid, job),
                         settings_box["settings"], approver=approver)
        try:
            while True:
                next(gen)
        except StopIteration as stop:
            return stop.value

    refused = run(approvals.PlanApprover([]))
    assert refused.trace[0]["error"]["code"] == "approval.denied"
    allowed = run(approvals.PlanApprover(["run_python"]))
    assert allowed.trace[0]["ok"] and "42" in allowed.trace[0]["output"]
