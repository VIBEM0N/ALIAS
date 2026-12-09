"""Rebuild hand-off (SPEC §6h): rebuild investigations end in a gated SPEC.md, and "Build from this" starts a
project that sees only the spec, writes the spec's examples as tests, and is done only when they pass."""

import json
import sys

import pytest
from fastapi.testclient import TestClient

from alias.core import build_core
from alias.llm import ModelClient
from alias.projects import ProjectError, _insert_step
from alias.rea import EVIDENCE_DIR, check_spec
from alias.worker import Worker
from tests.conftest import content_chunks, fake_lmstudio, make_app

STATEMENT = "I own this program or am authorized to inspect it. I wrote it."
EV = ["ev_" + c * 24 for c in "abc"]
PSEUDO = ("void FUN_08001234(int param_1)\n{\n  int iVar1;\n  iVar1 = *(int *)(param_1 + 4);\n  DAT_03005008 = iVar1 + 1;\n"
          "  result = value * 2 + offset;\n  table[index] = result;\n  index = index + 1;\n}\n")

GOOD_SPEC = f"""# Rebuild spec: save files

## Scope
The save-file format. The editor UI is out of scope.

## Behaviour
A save holds a name and a score. The program reads it at start.

## Data formats
Bytes 0-3: magic `SAV1`; byte 4: name length n; then n ASCII bytes; then the score as a 2-byte little-endian number ({EV[0]}).

## Algorithms
To read: check the magic, read the length, read the name, read the score.

```
read magic; if it isn't SAV1, stop
name_length = next byte
```

## Constants
Magic `SAV1` ({EV[0]}). Longest name: 12 ({EV[1]}).

## Acceptance examples
- `53 41 56 31 03 41 42 43 0A 00` decodes to name "ABC", score 10 ({EV[0]}).
- `53 41 56 31 01 5A FF 00` decodes to name "Z", score 255 ({EV[1]}).
- `53 41 56 31 00 00 01` decodes to name "", score 256 ({EV[2]}). The routine at FUN_08001234 reads it.

## Unknowns
What happens with a name longer than 12.
"""


def save_evidence(workspace, pseudo=False):
    folder = workspace / EVIDENCE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    for i, ev in enumerate(EV):
        (folder / f"00{i + 1}-x.json").write_text(json.dumps({"evidence_id": ev, "pseudo": PSEUDO if pseudo else ""}),
                                                  encoding="utf-8")


# ---------------------------------------------------------------- the spec gate
def test_a_cited_spec_with_examples_passes(tmp_path):
    save_evidence(tmp_path, pseudo=True)
    assert check_spec(GOOD_SPEC, tmp_path) == []          # FUN_ in prose is a reference, not copied code


def test_the_spec_gate_names_what_is_missing(tmp_path):
    save_evidence(tmp_path)
    problems = check_spec("# Spec\n\n## Scope\nAll of it.\n\n## Behaviour\nIt works.\n", tmp_path)
    assert any("'Data formats'" in p for p in problems) and any("'Unknowns'" in p for p in problems)
    assert any("at least 3 acceptance examples" in p for p in problems)
    two = GOOD_SPEC.replace(f"score 256 ({EV[2]})", "score 256")
    assert any("found 2" in p for p in check_spec(two, tmp_path))
    made_up = GOOD_SPEC.replace(EV[2], "ev_" + "f" * 24)
    assert any("never saved" in p for p in check_spec(made_up, tmp_path))
    uncited = GOOD_SPEC.replace(f"number ({EV[0]})", "number")
    assert any("Data formats section cites no Evidence" in p for p in check_spec(uncited, tmp_path))


def test_decompiled_code_never_crosses_into_a_spec(tmp_path):
    save_evidence(tmp_path, pseudo=True)
    ghidra = GOOD_SPEC.replace("read magic; if it isn't SAV1, stop", "uVar1 = FUN_08001234(param_1);")
    assert any("Ghidra names" in p and "FUN_08001234" in p for p in check_spec(ghidra, tmp_path))
    # Copied lines without Ghidra names are found by comparing with the decompiler output saved as Evidence.
    copied = GOOD_SPEC.replace("read magic; if it isn't SAV1, stop",
                               "result = value * 2 + offset;\n    table[index] = result;\n   index = index + 1;")
    problems = check_spec(copied, tmp_path)
    assert not any("Ghidra names" in p for p in problems)
    assert any("copies 3 lines of decompiler output" in p for p in problems)
    two_lines = GOOD_SPEC.replace("read magic; if it isn't SAV1, stop", "result = value * 2 + offset;\ntable[index] = result;")
    assert check_spec(two_lines, tmp_path) == []           # a couple of common lines isn't a copy


def test_inserting_the_spec_step_before_the_report_keeps_the_order():
    steps = [{"title": "a", "outputs": [], "blocked_by": []}, {"title": "b", "outputs": [], "blocked_by": [0]},
             {"title": "report", "outputs": ["REPORT.md"], "blocked_by": [1]}]
    out = _insert_step(steps, 2, {"title": "spec", "outputs": ["SPEC.md"]})
    assert [s["title"] for s in out] == ["a", "b", "spec", "report"]
    assert out[2]["blocked_by"] == [0, 1] and out[3]["blocked_by"] == [1, 2]
    assert [s["title"] for s in _insert_step(steps[:2], 2, {"title": "spec", "outputs": []})] == ["a", "b", "spec"]


# ---------------------------------------------------------------- a rebuild investigation
@pytest.fixture
def target(tmp_path):
    exe = tmp_path / "apps" / "saver.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ" + b"\0" * 200)
    return exe


def core_with(store, tmp_path, settings_box, fake_rea, script):
    transport, seen = fake_lmstudio(script=script)
    core = build_core(store, tmp_path, lambda: settings_box["settings"], lambda url: ModelClient(url, transport=transport),
                      git_exe=None, rea=fake_rea)
    return core, seen


PLAN = {"steps": [{"title": "Find the save format", "kind": "research", "instructions": "Read the save code.",
                   "outputs": ["findings/save.md"]}]}


def test_a_rebuild_investigation_plans_the_spec_before_the_report(store, tmp_path, settings_box, fake_rea, target):
    core, seen = core_with(store, tmp_path, settings_box, fake_rea, [content_chunks(json.dumps(PLAN))])
    t = fake_rea.add_target(str(target), STATEMENT)
    with pytest.raises(ProjectError):
        core.projects.create("x", "How are saves stored?", "rea", t["id"], purpose="rebuild")      # no parts named
    with pytest.raises(ProjectError):
        core.projects.create("x", "q", "main", purpose="rebuild")
    p = core.projects.create("saves", "How are saves stored?", "rea", t["id"], purpose="rebuild", systems="save files")
    assert p["purpose"] == "rebuild" and p["systems"] == "save files"
    w = Worker(core)
    w.acquire()
    assert w.tick("rea")
    p = core.projects.get(p["id"])
    assert [s["title"] for s in p["steps"]] == ["Find the save format", "Write the rebuild spec", "Write the report"]
    assert p["steps"][1]["outputs"] == ["SPEC.md"] and p["steps"][2]["blocked_by"] == [0, 1]
    assert "REBUILD something like this program" in seen[0]["messages"][0]["content"]
    assert "save files" in seen[0]["messages"][0]["content"]
    brief = core.projects._brief(p, p["steps"][1], tmp_path / "projects" / p["id"])
    assert "Acceptance examples" in brief and "Never paste decompiled code" in brief and "save files" in brief


def finished_rebuild(core, store, fake_rea, target, tmp_path, spec=GOOD_SPEC, systems="save files"):
    t = fake_rea.add_target(str(target), STATEMENT)
    p = core.projects.create("saves", "How are saves stored?", "rea", t["id"], purpose="rebuild", systems=systems)
    ws = tmp_path / "projects" / p["id"]
    save_evidence(ws, pseudo=True)
    (ws / "SPEC.md").write_text(spec, encoding="utf-8")
    store.run("UPDATE projects SET status='done' WHERE id=?", (p["id"],))
    return core.projects.get(p["id"])


def test_build_from_this_copies_only_the_spec(store, tmp_path, settings_box, fake_rea, target):
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    src = finished_rebuild(core, store, fake_rea, target, tmp_path)
    assert core.projects.spec_status(src)["ready"]
    b = core.projects.build_from(src["id"], "A save editor for my own game", "python_tk")
    assert b["purpose"] == "build" and b["source_project_id"] == src["id"] and b["app_type"] == "python_tk"
    assert b["systems"] == "save files" and b["lane"] == "main" and b["target_id"] is None
    ws = tmp_path / "projects" / b["id"]
    assert sorted(f.relative_to(ws).as_posix() for f in ws.rglob("*") if f.is_file()) == ["spec/SPEC.md"]
    assert (ws / "spec" / "SPEC.md").read_text(encoding="utf-8") == GOOD_SPEC
    links = store.rows("SELECT * FROM links WHERE src_id=? AND kind='built_from'", (b["id"],))
    assert links and links[0]["dst_id"] == src["id"]


def test_build_from_this_needs_a_finished_passing_rebuild(store, tmp_path, settings_box, fake_rea, target):
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    src = finished_rebuild(core, store, fake_rea, target, tmp_path, spec="# Spec\n\n## Scope\nAll.\n")
    with pytest.raises(ProjectError, match="spec check"):
        core.projects.build_from(src["id"], "An editor", "python_tk")
    good = finished_rebuild(core, store, fake_rea, target, tmp_path)
    with pytest.raises(ProjectError, match="at most 3"):
        core.projects.build_from(good["id"], "An editor", "python_tk", "maps, encounters, battles and menus")
    with pytest.raises(ProjectError, match="app type"):
        core.projects.build_from(good["id"], "An editor", "exe")
    store.run("UPDATE projects SET status='running' WHERE id=?", (good["id"],))
    with pytest.raises(ProjectError, match="isn't finished"):
        core.projects.build_from(good["id"], "An editor", "python_tk")
    plain = core.projects.create("plain", "What does it do?", "rea", fake_rea.targets()[0]["id"])
    store.run("UPDATE projects SET status='done' WHERE id=?", (plain["id"],))
    with pytest.raises(ProjectError, match="rebuild investigation"):
        core.projects.build_from(plain["id"], "An editor", "python_tk")


def test_a_build_project_never_gets_rea_and_gets_python_only_when_allowed(store, tmp_path, settings_box, fake_rea, target):
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    src = finished_rebuild(core, store, fake_rea, target, tmp_path)
    b = core.projects.build_from(src["id"], "A save editor", "python_tk")
    assert "python_runner" not in core.agent.registry.active_modules()          # off on the Modules page
    mods = core.projects.modules_for(b)
    assert "rea" not in mods and "python_runner" not in mods and "files" in mods
    ops = core.projects.approval_operations(b["id"])
    names = [o["name"] for o in ops]
    assert "run_python" in names and "rea_run" not in names
    run = next(o for o in ops if o["name"] == "run_python")
    assert "NOT a sandbox" in run["warning"] and "this project only" in run["note"]
    store.run("UPDATE projects SET allowed_tools=? WHERE id=?", (json.dumps(["run_python"]), b["id"]))
    assert "python_runner" in core.projects.modules_for(core.projects.get(b["id"]))
    assert core.projects.modules_for(src) is None                                # investigations keep the usual modules
    from alias.modules import ToolContext
    ctx = core.agent.context_for(b["conversation_id"], "j")
    ctx.modules = mods
    r = core.agent.registry.call("rea_run", {"command": "inspect-artifact", "target": src["target_id"]}, ctx)
    assert not r.ok and r.error["code"] == "tool.unavailable"


def test_the_build_plan_starts_from_the_spec_and_ends_with_how_to_run(store, tmp_path, settings_box, fake_rea, target):
    plan = {"steps": [{"title": "Write the spec tests", "kind": "build", "instructions": "Turn the examples into tests.",
                       "outputs": ["tests/test_spec.py"]}]}
    core, seen = core_with(store, tmp_path, settings_box, fake_rea, [content_chunks(json.dumps(plan))])
    src = finished_rebuild(core, store, fake_rea, target, tmp_path)
    b = core.projects.build_from(src["id"], "A save editor", "python_tk")
    w = Worker(core)
    w.acquire()
    assert w.tick("main")
    b = core.projects.get(b["id"])
    assert [s["title"] for s in b["steps"]] == ["Write the spec tests", "Write HOW_TO_RUN.md"]
    system, user = seen[0]["messages"][0]["content"], seen[0]["messages"][1]["content"]
    assert "BUILDS A NEW APP" in system and "unittest" in system and "app.py --smoke" in system
    assert "rea_run" not in system and "run_python" in system
    assert "SAV1" in user and "Acceptance examples" in user
    brief = core.projects._brief(b, b["steps"][0], tmp_path / "projects" / b["id"])
    assert "only source" in brief and "Never change files in spec/" in brief


def test_a_changed_spec_is_put_back(store, tmp_path, settings_box, fake_rea, target):
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    src = finished_rebuild(core, store, fake_rea, target, tmp_path)
    b = core.projects.build_from(src["id"], "A save editor", "python_tk")
    copy = tmp_path / "projects" / b["id"] / "spec" / "SPEC.md"
    assert core.projects._keep_spec(b) == []
    copy.write_text("# my own spec", encoding="utf-8")
    assert "read-only" in core.projects._keep_spec(b)[0]
    assert copy.read_text(encoding="utf-8") == GOOD_SPEC


# ---------------------------------------------------------------- done only when the tests pass and it starts
APP = "import sys\nif '--smoke' in sys.argv:\n    print('window built')\n    sys.exit(0)\n"
TESTS = ("import sys, pathlib, unittest\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))\n"
         "from core import decode\n\nclass Spec(unittest.TestCase):\n"
         "    def test_abc(self):\n        self.assertEqual(decode(bytes.fromhex('5341563103414243' '0A00')), ('ABC', 10))\n\n"
         "if __name__ == '__main__':\n    unittest.main()\n")
GOOD_CORE = "def decode(b):\n    n = b[4]\n    return b[5:5 + n].decode(), int.from_bytes(b[5 + n:7 + n], 'little')\n"


def running_build(core, store, fake_rea, target, tmp_path, allowed, core_code=GOOD_CORE):
    src = finished_rebuild(core, store, fake_rea, target, tmp_path)
    b = core.projects.build_from(src["id"], "A save editor", "python_tk")
    ws = tmp_path / "projects" / b["id"]
    (ws / "tests").mkdir()
    (ws / "tests" / "test_spec.py").write_text(TESTS, encoding="utf-8")
    (ws / "core.py").write_text(core_code, encoding="utf-8")
    (ws / "app.py").write_text(APP, encoding="utf-8")
    store.run("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, blocked_by, status) "
              "VALUES ('s_1', ?, 0, 'Build', 'x', '[]', 'build', '[]', 'done')", (b["id"],))
    store.run("UPDATE projects SET status='running', allowed_tools=? WHERE id=?", (json.dumps(allowed), b["id"]))
    core.projects._advance(b["id"])
    return core.projects.get(b["id"]), ws


def last_message(store, p):
    return store.list_messages(p["conversation_id"])[-1]["content"]


def test_a_build_is_done_when_its_tests_pass_and_it_starts(store, tmp_path, settings_box, fake_rea, target):
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    b, ws = running_build(core, store, fake_rea, target, tmp_path, ["run_python"])
    assert b["status"] == "done"
    text = last_message(store, b)
    assert "Spec tests (1 tests): passed" in text and "Start check: passed" in text
    assert (ws / "checks" / "final-check.txt").is_file()


def test_a_build_with_failing_tests_is_not_done(store, tmp_path, settings_box, fake_rea, target):
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    b, _ = running_build(core, store, fake_rea, target, tmp_path, ["run_python"],
                         core_code="def decode(b):\n    return ('?', 0)\n")
    assert b["status"] == "needs_review"
    assert "final check failed" in last_message(store, b) and "FAILED" in last_message(store, b)


def test_without_python_the_tests_are_never_claimed_to_pass(store, tmp_path, settings_box, fake_rea, target):
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    b, ws = running_build(core, store, fake_rea, target, tmp_path, [])
    assert b["status"] == "done"
    assert "**not run**" in last_message(store, b) and "passed" not in last_message(store, b)
    assert not (ws / "checks").exists()


# ---------------------------------------------------------------- the API
def test_api_rebuild_investigation_and_build(store, tmp_path, settings_box, fake_rea, target):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path, rea=fake_rea))
    t = fake_rea.add_target(str(target), STATEMENT)
    r = client.post("/api/rea/investigations", json={"target_id": t["id"], "question": "How are saves stored?",
                                                     "purpose": "rebuild", "systems": "save files"})
    assert r.status_code == 200 and r.json()["purpose"] == "rebuild"
    pid = r.json()["id"]
    assert client.post("/api/rea/investigations", json={"target_id": t["id"], "question": "How?",
                                                        "purpose": "rebuild"}).status_code == 422
    p = client.get(f"/api/projects/{pid}").json()
    assert p["spec"] == {"applies": True, "exists": False, "ok": False, "problems": ["SPEC.md hasn't been written yet."]}
    assert client.post(f"/api/projects/{pid}/build", json={"what": "An editor"}).status_code == 422
    ws = tmp_path / "projects" / pid
    save_evidence(ws)
    (ws / "SPEC.md").write_text(GOOD_SPEC, encoding="utf-8")
    store.run("UPDATE projects SET status='done' WHERE id=?", (pid,))
    assert client.get(f"/api/projects/{pid}").json()["spec"]["ready"] is True
    b = client.post(f"/api/projects/{pid}/build", json={"what": "A save editor", "app_type": "html"}).json()
    got = client.get(f"/api/projects/{b['id']}").json()
    assert got["source"] == {"id": pid, "name": p["name"]} and got["app_type"] == "html"
    assert [x["id"] for x in client.get(f"/api/projects/{pid}").json()["builds"]] == [b["id"]]
    names = [o["name"] for o in client.get(f"/api/projects/{b['id']}/risky-operations").json()]
    assert "run_python" in names and "rea_run" not in names
