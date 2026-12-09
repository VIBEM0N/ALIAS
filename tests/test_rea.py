"""REA lane (SPEC §6g) with a fake REA: targets, the static-only allowlist, authorization,
Evidence on disk, BLOCKED, the report gate, the tools, investigations and their lane."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from alias.artifacts import ArtifactRegistry
from alias.brain import Brain
from alias.core import build_core
from alias.graph import MapBuilder
from alias.llm import ModelClient
from alias.modules import ModuleRegistry, Services, ToolContext
from alias.projects import ProjectError
from alias.rea import EVIDENCE_DIR, Rea, ReaError, check_report, running_programs, workspace_evidence_ids
from alias.worker import Worker, status as worker_status
from tests.conftest import add_fake_ghidra, content_chunks, fake_lmstudio, make_app, text_chunks, tool_call_chunks
from tests.fake_rea import ev_id

STATEMENT = "I own this program or am authorized to inspect it. I wrote it."


@pytest.fixture
def target(tmp_path):
    exe = tmp_path / "apps" / "tool.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ" + b"\0" * 200)
    return exe


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def codes(fn):
    with pytest.raises(ReaError) as info:
        fn()
    return info.value.code


# ---------------------------------------------------------------- targets
def test_targets_need_a_full_existing_path_and_your_statement(fake_rea, target, tmp_path):
    assert codes(lambda: fake_rea.add_target("tool.exe", STATEMENT)) == "rea.bad_target"
    assert codes(lambda: fake_rea.add_target(str(tmp_path / "nope.exe"), STATEMENT)) == "rea.bad_target"
    assert codes(lambda: fake_rea.add_target(str(target), "  ")) == "rea.not_authorized"
    t = fake_rea.add_target(f'"{target}"', STATEMENT, "browse")
    assert t["id"].startswith("t_") and t["kind"] == "file" and t["size"] == 202 and len(t["sha256"]) == 64
    assert t["statement"] == STATEMENT and t["source"] == "browse"
    assert fake_rea.add_target(str(target).upper(), STATEMENT)["id"] == t["id"]          # same file, no duplicate
    folder = fake_rea.add_target(str(target.parent), STATEMENT)
    assert folder["kind"] == "folder" and folder["sha256"] == ""
    assert [x["id"] for x in fake_rea.targets()] == [folder["id"], t["id"]]
    assert fake_rea.remove_target(folder["id"]) and not fake_rea.remove_target(folder["id"])


# ---------------------------------------------------------------- runs
def test_run_saves_complete_evidence_in_the_workspace(fake_rea, target, workspace):
    t = fake_rea.add_target(str(target), STATEMENT)
    call = fake_rea.run("rea inspect-artifact", t["id"], workspace)
    assert call.ok and not call.blocked
    names = [f.name for f in call.evidence_files]
    assert names == ["001-inspect-artifact.json", "001-inspect-artifact.summary.json"]
    bundle = json.loads((workspace / EVIDENCE_DIR / names[0]).read_text(encoding="utf-8"))
    assert bundle["records"][0]["normalized_result"]["format"] == "pe"
    assert workspace_evidence_ids(workspace) == {ev_id("inspect-artifact", str(target))}
    sent = fake_rea.calls()[-1]
    assert sent["positionals"] == [str(target.resolve())]
    assert sent["flags"]["evidence_output"] == str(workspace / EVIDENCE_DIR / names[0])
    assert sent["flags"]["no-retain"] is True and sent["flags"]["json"] is True and sent["retained"] == "0"
    again = fake_rea.run("inspect-pe-imports", str(target), workspace, options={"maxRows": 5, "detail": "full"})
    assert again.evidence_files[0].name == "003-inspect-pe-imports.json"                 # numbered after both files
    assert fake_rea.calls()[-1]["flags"]["max-rows"] == "5" and "detail" not in fake_rea.calls()[-1]["flags"]


def test_only_static_commands_run(fake_rea, target, workspace):
    t = fake_rea.add_target(str(target), STATEMENT)
    assert codes(lambda: fake_rea.run("capture-process", t["id"], workspace)) == "rea.not_allowed"
    assert codes(lambda: fake_rea.run("make-coffee", t["id"], workspace)) == "rea.unknown_command"
    assert not any(c["command"] in ("capture-process", "make-coffee") for c in fake_rea.calls())   # never reached REA


def test_reading_needs_an_authorized_target(fake_rea, target, workspace, tmp_path):
    other = tmp_path / "other.exe"
    other.write_bytes(b"MZ")
    assert codes(lambda: fake_rea.run("inspect-artifact", str(target), workspace)) == "rea.not_authorized"
    t = fake_rea.add_target(str(target), STATEMENT)
    assert codes(lambda: fake_rea.run("inspect-artifact", str(other), workspace)) == "rea.not_authorized"
    assert codes(lambda: fake_rea.run("inspect-artifact", t["id"], workspace, args={"path": str(other)})) \
        == "rea.not_authorized"                                                          # smuggled in args
    assert codes(lambda: fake_rea.run("inspect-artifact", "other.exe", None)) == "rea.bad_target"
    (workspace / "extracted.dll").write_bytes(b"MZ")                                     # the workspace is fine
    assert fake_rea.run("inspect-artifact", "extracted.dll", workspace).ok
    fake_rea.add_target(str(tmp_path / "apps"), STATEMENT)                               # a folder covers its files
    (tmp_path / "apps" / "helper.dll").write_bytes(b"MZ")
    assert fake_rea.run("inspect-artifact", str(tmp_path / "apps" / "helper.dll"), workspace).ok
    assert codes(lambda: fake_rea.run("decompile", t["id"], workspace)) == "rea.bad_arguments"   # needs a function


def test_outputs_stay_inside_the_workspace(fake_rea, target, workspace, tmp_path):
    t = fake_rea.add_target(str(target), STATEMENT)
    assert codes(lambda: fake_rea.run("extract-artifact", t["id"], workspace,
                                      options={"outputDirectory": str(tmp_path / "elsewhere")})) == "rea.bad_arguments"
    assert codes(lambda: fake_rea.run("extract-artifact", t["id"], workspace,
                                      options={"outputDirectory": "../escape"})) == "rea.bad_arguments"
    call = fake_rea.run("extract-artifact", t["id"], workspace, options={"outputDirectory": "unpacked"})
    assert call.ok and (workspace / "unpacked" / "inner.dll").is_file()
    assert call.evidence_files[0].name.endswith(".result.json")              # no --evidence_output for this command


def test_a_missing_engine_is_blocked_with_the_fix(fake_rea, target, workspace, settings_box):
    t = fake_rea.add_target(str(target), STATEMENT)
    call = fake_rea.run("decompile", t["id"], workspace, args={"address": "main"})
    assert not call.ok and call.blocked
    assert call.error["failure_kind"] == "missing_analysis_engine" and "Ghidra" in call.error["remediation"]
    assert call.error["missing"] == [{"provider": "ghidra", "reason": "GHIDRA_INSTALL_DIR is not set"}]
    saved = json.loads(call.evidence_files[-1].read_text(encoding="utf-8"))
    assert saved["code"] == "provider_unavailable"                             # REA's answer is kept as-is

    ghidra = add_fake_ghidra(fake_rea)
    ok = fake_rea.run("decompile", t["id"], workspace, args={"address": "main"})
    assert ok.ok and fake_rea.calls()[-1]["ghidra"] == str(ghidra)
    settings_box["settings"].rea_ghidra_dir = "none"                           # hidden on purpose (acceptance)
    assert fake_rea.run("decompile", t["id"], workspace, args={"address": "main"}).blocked


def test_doctor_reports_engines_and_their_fixes(fake_rea):
    d = fake_rea.doctor()
    assert d["installed"] and d["ready"] and d["problems"] == []              # other tools' registrations ignored
    assert not d["engines"]["ghidra"]["available"] and "Ghidra" in d["engines"]["ghidra"]["fix"]
    assert "Ghidra (native EXE/DLL, ROMs, firmware): NOT available" in fake_rea.engine_summary()
    add_fake_ghidra(fake_rea)
    assert fake_rea.doctor()["engines"]["ghidra"]["available"] is False       # cached for a minute
    d = fake_rea.doctor(refresh=True)
    assert d["engines"]["ghidra"] == {"available": True, "version": "12.2", "detail": "ready", "fix": ""}


def test_switched_off_rea_says_so(store, tmp_path, settings_box):
    rea = Rea(store, tmp_path, lambda: settings_box["settings"])               # ALIAS_REA=none in conftest
    assert rea.installed() == (False, "REA is switched off (ALIAS_REA=none).")
    call = rea.call("doctor")
    assert call.blocked and call.error["code"] == "rea.not_installed"
    assert rea.doctor()["installed"] is False and rea.catalog() == []


def test_a_slow_run_is_stopped(fake_rea):
    started = time.time()
    call = fake_rea.call("slow", timeout_s=1)
    assert call.timed_out and call.error["code"] == "rea.timeout" and time.time() - started < 15


def test_find_tools_lists_only_static_commands(fake_rea):
    found = fake_rea.find("which DLL functions does it import")
    assert found[0]["command"] == "inspect-pe-imports" and "max-rows" in found[0]["options"]
    assert "evidence_output" not in found[0]["options"]
    assert fake_rea.find("capture process") == [] or all(f["command"] != "capture-process"
                                                          for f in fake_rea.find("capture process"))


# ---------------------------------------------------------------- report gate
def test_report_gate(workspace, fake_rea, target):
    good_id = ev_id("inspect-artifact", str(target))
    missing = check_report("# Report\n## Target\nx\n## Findings\nIt is PE.\n", workspace)
    assert any("'Question'" in p for p in missing) and any("'Unknowns'" in p for p in missing)
    assert any("cites no Evidence" in p for p in missing)
    body = "## Target\ntool.exe\n## Question\nq\n## Findings\n{}\n## Unknowns\nnone\n"
    assert any("never saved" in p for p in check_report(body.format(f"PE ({good_id})"), workspace))
    fake_rea.run("inspect-artifact", fake_rea.add_target(str(target), STATEMENT)["id"], workspace)
    assert check_report(body.format(f"PE ({good_id})"), workspace) == []
    assert check_report(body.format("BLOCKED: Ghidra is missing; fix: install it."), workspace) == []


# ---------------------------------------------------------------- tools
@pytest.fixture
def tools(store, tmp_path, fake_rea):
    artifacts = ArtifactRegistry(store, tmp_path)
    services = Services(store, artifacts, Brain(tmp_path / "vault", store, git_exe=None), fake_rea.get_settings,
                        rea=fake_rea)
    return ModuleRegistry(services), ToolContext(services, "c_test", "j_test", artifacts.workspace("c_test"))


def test_rea_tools(tools, fake_rea, target):
    registry, ctx = tools
    assert "rea" in registry.active_modules()
    t = fake_rea.add_target(str(target), STATEMENT)
    assert registry.call("rea_find_tools", {"query": "imports"}, ctx).ok
    assert registry.call("rea_find_tools", {"query": "zzz"}, ctx).error["code"] == "rea.no_match"

    r = registry.call("rea_run", {"command": "inspect-artifact", "target": t["id"]}, ctx)
    assert r.ok and "001-inspect-artifact.json" in r.output and len(r.artifacts) == 2
    assert r.evidence["evidence_ids"] == [ev_id("inspect-artifact", str(target))]
    refused = registry.call("rea_run", {"command": "capture-process", "target": t["id"]}, ctx)
    assert refused.error["code"] == "rea.not_allowed" and not refused.retriable
    blocked = registry.call("rea_run", {"command": "decompile", "target": t["id"], "args": {"address": "main"}}, ctx)
    assert blocked.error["code"] == "rea.blocked" and blocked.error["message"].startswith("BLOCKED")
    assert "Report this as BLOCKED" in blocked.error["hint"] and "Ghidra" in blocked.error["hint"]

    view = registry.call("rea_view", {"file": "001-inspect-artifact.json",
                                      "path": "records[0].normalized_result.strings", "offset": 38, "limit": 5}, ctx)
    assert "items 38-40 of 41" in view.output and "python.exe" in view.output
    found = registry.call("rea_view", {"file": "001-inspect-artifact.json", "search": "python"}, ctx)
    assert "records[0].normalized_result.strings[40]" in found.output
    assert registry.call("rea_view", {"file": "001-inspect-artifact.json", "path": "records[0].nope"}, ctx) \
        .error["code"] == "rea.bad_path"
    assert registry.call("rea_view", {"file": "../../secrets.json"}, ctx).error["code"] == "rea.no_evidence"
    assert "Windows PE imports" in registry.call("rea_guidance", {"query": "pe imports"}, ctx).output


# ---------------------------------------------------------------- investigations and the lane
PLAN = {"steps": [{"title": "List the imports", "instructions": "Run inspect-pe-imports on the target.",
                   "outputs": ["findings.md"]}]}


def gba_rom(path):
    """A 1 KB file with a valid GBA cartridge header: logo start, title, game code, maker, checksum."""
    data = bytearray(1024)
    data[0:4] = b"\x2e\x00\x00\xea"                     # B 0x080000C0
    data[4:8] = b"\x24\xff\xae\x51"
    data[0xA0:0xAC] = b"MYGAME\0\0\0\0\0\0"
    data[0xAC:0xB0] = b"AMGE"
    data[0xB0:0xB2] = b"01"
    data[0xB2] = 0x96
    data[0xBC] = 1
    data[0xBD] = (-sum(data[0xA0:0xBD]) - 0x19) & 0xFF
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(data))
    return path


def test_gba_header_is_read_without_rea(tmp_path):
    from alias.rea import GBA_LOAD, gba_header
    h = gba_header(gba_rom(tmp_path / "game.gba"))
    assert h["title"] == "MYGAME" and h["game_code"] == "AMGE" and h["region"] == "USA/English"
    assert h["maker_code"] == "01" and h["version"] == 1 and h["header_checksum_ok"]
    assert h["start_code_address"] == "0x080000C0" and h["load_options"] == GBA_LOAD
    bad = bytearray((tmp_path / "game.gba").read_bytes())
    bad[0xBD] ^= 0xFF
    (tmp_path / "bad.gba").write_bytes(bytes(bad))
    assert gba_header(tmp_path / "bad.gba")["header_checksum_ok"] is False
    (tmp_path / "x.exe").write_bytes(b"MZ" + b"\0" * 300)
    assert gba_header(tmp_path / "x.exe") is None


def test_gba_target_gets_its_header_as_evidence_1(store, tmp_path, settings_box, fake_rea):
    # Live: REA's inspect-artifact answered "unsupported binary format" on a raw .gba, wasting Evidence 1.
    rom = gba_rom(tmp_path / "roms" / "game.gba")
    t = fake_rea.add_target(str(rom), STATEMENT)
    transport, seen = fake_lmstudio(script=[content_chunks(json.dumps(PLAN))])
    core = build_core(store, tmp_path, lambda: settings_box["settings"], lambda url: ModelClient(url, transport=transport),
                      git_exe=None, rea=fake_rea)
    p = core.projects.create("rom: what is it", "What is it?", "rea", t["id"])
    w = Worker(core)
    w.acquire()
    assert w.tick("rea")
    p = core.projects.get(p["id"])
    assert p["status"] == "awaiting_approval"
    evidence = tmp_path / "projects" / p["id"] / EVIDENCE_DIR
    assert sorted(f.name for f in evidence.iterdir()) == ["001-gba-header.json"]      # inspect-artifact never ran
    saved = json.loads((evidence / "001-gba-header.json").read_text(encoding="utf-8"))
    assert saved["header"]["game_code"] == "AMGE" and saved["sha256"] == t["sha256"]
    planner = seen[0]["messages"][1]["content"]
    assert "001-gba-header.json" in planner and "AMGE" in planner and "raw-binary" in planner
    notes = [m["content"] for m in store.list_messages(p["conversation_id"])]
    assert any("Evidence 1" in n and '"MYGAME", AMGE' in n and "checksum OK" in n for n in notes)
    assert not any("First inventory failed" in n for n in notes)


def test_investigation_from_plan_to_checked_report(store, tmp_path, settings_box, fake_rea, target):
    t = fake_rea.add_target(str(target), STATEMENT)
    imports_id = ev_id("inspect-pe-imports", str(target))
    report = (f"## Target\ntool.exe\n## Question\nWhat does it start?\n## Findings\nIt calls CreateProcessW "
              f"({imports_id}).\n## Unknowns\nThe command line.\n## Blocked\nNothing was blocked.\n")
    script = [content_chunks(json.dumps(PLAN)),
              tool_call_chunks("rea_run", {"command": "inspect-pe-imports", "target": t["id"]}),
              tool_call_chunks("write_file", {"path": "findings.md", "content": f"CreateProcessW ({imports_id})\n"},
                               "call_2"),
              text_chunks("Listed the imports."),
              tool_call_chunks("write_file", {"path": "REPORT.md", "content": report.replace(imports_id, "ev_" + "0" * 24)},
                               "call_3"),
              text_chunks("Wrote it."),
              tool_call_chunks("write_file", {"path": "REPORT.md", "content": report}, "call_4"),
              text_chunks("Fixed the citation.")]
    transport, seen = fake_lmstudio(script=script)
    core = build_core(store, tmp_path, lambda: settings_box["settings"], lambda url: ModelClient(url, transport=transport),
                      git_exe=None, rea=fake_rea)
    with pytest.raises(ProjectError):
        core.projects.create("x", "q", "rea", None)
    p = core.projects.create("tool: what does it start", "What does it start?", "rea", t["id"])
    assert p["lane"] == "rea" and p["target"]["id"] == t["id"] and json.loads(p["allowed_tools"]) == ["rea_run"]
    assert core.projects.next_work("main") is None and core.projects.next_work("rea")[0] == "plan"

    w = Worker(core)
    w.acquire()
    assert not w.tick("main") or core.projects.get(p["id"])["status"] == "planning"   # main lane leaves it alone
    assert w.tick("rea")                                                               # plan, with Evidence 1 first
    p = core.projects.get(p["id"])
    assert p["status"] == "awaiting_approval"
    assert [s["title"] for s in p["steps"]] == ["List the imports", "Write the report"]
    assert p["steps"][1]["outputs"] == ["REPORT.md"] and p["steps"][1]["blocked_by"] == [0]
    planner = seen[0]["messages"]
    assert "REPORT.md" in planner[0]["content"]
    assert t["path"] in planner[1]["content"] and "Evidence already saved" in planner[1]["content"]
    assert "Ghidra (native EXE/DLL, ROMs, firmware): NOT available" in planner[1]["content"]
    ws = tmp_path / "projects" / p["id"]
    assert (ws / EVIDENCE_DIR / "001-inspect-artifact.json").is_file()
    assert any("Evidence 1" in m["content"] for m in store.list_messages(p["conversation_id"]))

    core.projects.approve(p["id"], ["rea_run"])
    assert w.tick("rea")                                                               # step 1: REA runs
    p = core.projects.get(p["id"])
    assert p["steps"][0]["status"] == "done"
    assert imports_id in workspace_evidence_ids(ws)
    assert "rea/evidence" in seen[1]["messages"][0]["content"] or "rea_run" in seen[1]["messages"][0]["content"]
    assert t["path"] in seen[1]["messages"][1]["content"]                             # the brief names the target

    assert w.tick("rea")                                                               # report cites a made-up id
    p = core.projects.get(p["id"])
    assert p["steps"][1]["status"] == "pending" and "never saved" in p["steps"][1]["error"]
    assert w.tick("rea")                                                               # retried, real citation
    p = core.projects.get(p["id"])
    assert p["status"] == "done" and p["steps"][1]["status"] == "done"

    graph = MapBuilder(store).build(f"project:{p['id']}")
    node = next(n for n in graph["nodes"] if n["type"] == "rea_target")
    assert node["label"] == "tool.exe" and "REA target" in node["detail"]
    assert any(e["kind"] == "investigates" for e in graph["edges"])
    assert "investigation" in next(n for n in graph["nodes"] if n["type"] == "project")["detail"]


def test_lanes_are_separate(store, tmp_path, settings_box, fake_rea, target):
    transport, _ = fake_lmstudio()
    core = build_core(store, tmp_path, lambda: settings_box["settings"], lambda url: ModelClient(url, transport=transport),
                      git_exe=None, rea=fake_rea)
    t = fake_rea.add_target(str(target), STATEMENT)
    main = core.projects.create("Converter", "A converter")
    inv = core.projects.create("Look", "What is it?", "rea", t["id"])
    assert core.projects.next_work("main")[1]["id"] == main["id"]
    assert core.projects.next_work("rea")[1]["id"] == inv["id"]
    w = Worker(core)
    assert w.acquire()
    w._state("running", "Look: step 1", "rea")
    st = worker_status(store)
    assert st["state"] == "idle" and st["lanes"]["rea"]["state"] == "running" and st["lanes"]["main"]["alive"]


# ---------------------------------------------------------------- API
def test_rea_api(store, tmp_path, settings_box, fake_rea, target):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path, rea=fake_rea))
    status = client.get("/api/rea").json()
    assert status["doctor"]["installed"] and status["targets"] == [] and status["investigations"] == []
    assert client.post("/api/rea/targets", json={"path": str(target), "statement": "", "source": "path"}).status_code == 422
    bad = client.post("/api/rea/targets", json={"path": str(target), "statement": "   ", "source": "path"})
    assert bad.status_code == 422 and "authorized" in bad.json()["detail"]
    assert client.post("/api/rea/targets", json={"path": str(target), "statement": "x", "source": "evil"}).status_code == 422
    t = client.post("/api/rea/targets", json={"path": str(target), "statement": STATEMENT, "source": "process"}).json()
    assert t["source"] == "process"

    flows = client.get("/api/rea/workflows").json()
    assert [f["id"] for f in flows] == ["investigate_feature", "prepare_bounded_process_capture"]
    assert client.post("/api/rea/investigations", json={"target_id": "t_nope", "question": "what?"}).status_code == 404
    assert client.post("/api/rea/investigations", json={"target_id": t["id"], "question": "what?",
                                                        "workflow": "nope"}).status_code == 422
    p = client.post("/api/rea/investigations", json={"target_id": t["id"], "question": "What does it start?",
                                                     "workflow": "investigate_feature"}).json()
    assert p["lane"] == "rea" and p["name"] == "tool.exe: What does it start?"
    assert "`inspect-artifact`" in p["method"] and "`inspect-pe-imports`" in p["method"]   # MCP names -> CLI names
    status = client.get("/api/rea").json()
    assert [i["id"] for i in status["investigations"]] == [p["id"]] and status["targets"][0]["investigations"] == 1
    assert client.delete(f"/api/rea/targets/{t['id']}").json() == {"ok": True}
    assert client.delete(f"/api/rea/targets/{t['id']}").status_code == 404
    assert isinstance(client.get("/api/rea/processes").json(), list)


def test_running_programs_lists_files_on_disk():
    progs = running_programs()
    assert isinstance(progs, list)
    for p in progs[:5]:
        assert p["path"] and p["name"] and p["pids"]
