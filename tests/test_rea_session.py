"""Live REA sessions (alias/rea_session.py) with the fake REA's MCP mode: the target is opened and
analyzed once, later commands reuse it, and the CLI still runs everything else."""

import json

import pytest

from alias.rea import GBA_LOAD, ReaError, raw_load_options
from alias.rea_session import session_tool, split_options, tool_arguments
from tests.conftest import add_fake_ghidra
from tests.fake_rea import MCP_TOOLS

STATEMENT = "I own this program or am authorized to inspect it."
ROM_LOAD = {"target-format": "raw-binary", "architecture": "arm", "entry-point": "0x08000000"}


@pytest.fixture
def rom(tmp_path):
    """A file with a GBA cartridge header (Nintendo logo start at 0x04, 0x96 at 0xB2)."""
    data = bytearray(1024)
    data[0:4] = b"\x2e\x00\x00\xea"
    data[4:8] = b"\x24\xff\xae\x51"
    data[0xB2] = 0x96
    path = tmp_path / "game.gba"
    path.write_bytes(bytes(data))
    return path


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def mcp_calls(rea):
    return [c for c in rea.calls() if c["command"].startswith("mcp:") or c["command"] == "--mcp"]


def test_the_target_is_opened_once_and_reused(fake_rea, rom, workspace):
    add_fake_ghidra(fake_rea)
    t = fake_rea.add_target(str(rom), STATEMENT)
    first = fake_rea.run("decompile", t["id"], workspace, args={"address": "0x080000c0"}, options=ROM_LOAD)
    assert first.ok and first.via == "session" and first.opened_s >= 0
    procs = fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD)
    raw = fake_rea.run("read-bytes", t["id"], workspace, args={"address": "0x08000000"},
                       options={**ROM_LOAD, "length": "192"})
    assert procs.ok and raw.ok and procs.via == raw.via == "session"

    calls = mcp_calls(fake_rea)
    assert [c["command"] for c in calls] == ["--mcp", "mcp:open_binary", "mcp:procedure_pseudo_code",
                                             "mcp:list_procedures", "mcp:read_bytes"]     # one process, one open
    assert calls[1]["arguments"] == {"path": str(rom), "format": "raw-binary", "architecture": "arm",
                                     "entry_point": "0x08000000"}
    assert calls[2]["arguments"] == {"procedure": "0x080000c0", "detail": "complete"}   # CLI 'address' -> 'procedure'
    assert calls[4]["arguments"] == {"address": "0x08000000", "length": 192}            # typed by the tool's schema
    assert calls[0]["startup_ms"] == str(3600 * 1000)                                    # Ghidra may analyze for long

    names = [f.name for f in first.evidence_files]
    assert names[0].endswith("-open-binary.json") and names[1].endswith("-decompile.json")
    saved = json.loads(first.evidence_files[1].read_text(encoding="utf-8"))
    assert saved["normalized_result"]["pseudocode"].startswith("int main")
    assert len({f.name[:3] for f in workspace.glob("rea/evidence/*.json")}) == 4             # unique numbers
    # Commands whose tool opens a file of its own still run through the CLI.
    assert fake_rea.run("inspect-artifact", t["id"], workspace).via == "cli"


def test_another_target_or_load_closes_the_first(fake_rea, rom, workspace, tmp_path):
    add_fake_ghidra(fake_rea)
    t = fake_rea.add_target(str(rom), STATEMENT)
    other = tmp_path / "other.gba"
    other.write_bytes(rom.read_bytes() + b"\x01")
    o = fake_rea.add_target(str(other), STATEMENT)
    fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD)
    fake_rea.run("list-procedures", o["id"], workspace, options=ROM_LOAD)
    fake_rea.run("list-procedures", o["id"], workspace, options={**ROM_LOAD, "entry-point": "0x08000100"})
    seq = [c["command"] for c in mcp_calls(fake_rea)]
    assert seq.count("--mcp") == 1 and seq.count("mcp:open_binary") == 3 and seq.count("mcp:close_binary") == 2


def test_an_identical_copy_reuses_the_open_target(fake_rea, rom, workspace, tmp_path):
    # Live: rom/X.gba and extract/X.gba (same bytes) each cost a 9-minute analysis.
    add_fake_ghidra(fake_rea)
    t = fake_rea.add_target(str(rom), STATEMENT)
    copy = tmp_path / "copy.gba"
    copy.write_bytes(rom.read_bytes())
    c = fake_rea.add_target(str(copy), STATEMENT)
    fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD)
    again = fake_rea.run("list-procedures", c["id"], workspace, options=ROM_LOAD)
    assert again.ok and again.via == "session" and again.opened_s == 0
    assert [x["command"] for x in mcp_calls(fake_rea)].count("mcp:open_binary") == 1


def test_a_small_side_file_does_not_evict_a_long_analysis(fake_rea, rom, workspace, tmp_path, monkeypatch):
    import alias.rea as rea_mod
    monkeypatch.setattr(rea_mod, "KEEP_ANALYZED_S", 0.0)      # the fake analyzes instantly; live it took 541 s
    add_fake_ghidra(fake_rea)
    t = fake_rea.add_target(str(rom), STATEMENT)
    note = tmp_path / "placeholder.gba"
    note.write_bytes(b"not really a rom")
    n = fake_rea.add_target(str(note), STATEMENT)
    fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD)
    side = fake_rea.run("list-procedures", n["id"], workspace, options=ROM_LOAD)
    back = fake_rea.run("read-bytes", t["id"], workspace, args={"address": "0x08000000"}, options=ROM_LOAD)
    assert side.via == "cli" and back.via == "session" and back.opened_s == 0
    seq = [x["command"] for x in mcp_calls(fake_rea)]
    assert seq.count("mcp:open_binary") == 1 and "mcp:close_binary" not in seq


def test_an_archive_never_evicts_the_open_program(fake_rea, rom, workspace, tmp_path):
    # Live: native commands on a zipped GBA ROM closed the analyzed ROM 3 times (9 minutes each to come back).
    import zipfile
    add_fake_ghidra(fake_rea)
    t = fake_rea.add_target(str(rom), STATEMENT)
    archive = tmp_path / "game.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(rom, "game.gba")
    a = fake_rea.add_target(str(archive), STATEMENT)
    fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD)
    on_zip = fake_rea.run("list-procedures", a["id"], workspace)
    back = fake_rea.run("read-bytes", t["id"], workspace, args={"address": "0x08000000"}, options=ROM_LOAD)
    assert on_zip.via == "cli" and back.via == "session" and back.opened_s == 0


def test_the_brief_points_at_the_rom_extracted_from_an_archive(tmp_path, rom):
    from alias.rea import extracted_images
    ws = tmp_path / "w"
    (ws / "rom").mkdir(parents=True)
    (ws / "extract").mkdir()
    (ws / "rea" / "evidence").mkdir(parents=True)
    (ws / "rom" / "game.gba").write_bytes(rom.read_bytes())
    (ws / "extract" / "game.gba").write_bytes(rom.read_bytes())       # the same bytes: listed once
    (ws / "rom" / "notes.gba").write_bytes(b"placeholder")
    assert extracted_images(ws) == ["extract/game.gba"]


def test_a_retry_is_told_which_evidence_earlier_attempts_saved(tmp_path):
    from alias.projects import Projects
    from alias.rea import EVIDENCE_DIR, record_call
    folder = tmp_path / EVIDENCE_DIR
    record_call(folder, "inspect-artifact", {}, {}, True, ["001-inspect-artifact.json"])
    import time as _t
    _t.sleep(0.03)
    done_at = _t.time()                     # ledger times are rounded to 0.01 s
    _t.sleep(0.03)
    record_call(folder, "decompile", {"address": "0x080003a4"}, {**ROM_LOAD}, True, ["027-decompile.json"])
    record_call(folder, "xrefs", {"address": "bad"}, {}, False, ["028-xrefs.result.json"])
    p = {"steps": [{"id": "a", "status": "done", "finished_at": done_at},
                   {"id": "b", "status": "pending", "finished_at": None}]}
    text = Projects._earlier_evidence(p, p["steps"][1], tmp_path)
    assert "027-decompile.json: decompile {\"address\": \"0x080003a4\"}" in text     # load options left out
    assert "001-inspect" not in text and "028-xrefs" not in text                       # earlier step / failed call


def test_arguments_a_session_tool_does_not_take_are_refused(fake_rea, rom, workspace):
    add_fake_ghidra(fake_rea)
    t = fake_rea.add_target(str(rom), STATEMENT)
    with pytest.raises(ReaError) as info:
        fake_rea.run("decompile", t["id"], workspace, args={"address": "main"}, options={**ROM_LOAD, "colour": "red"})
    assert info.value.code == "rea.bad_arguments" and "procedure" in info.value.message


def test_a_missing_engine_blocks_the_open_and_a_new_engine_restarts_the_session(fake_rea, rom, workspace, settings_box):
    t = fake_rea.add_target(str(rom), STATEMENT)
    blocked = fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD)
    assert blocked.blocked and blocked.via == "session"
    assert blocked.evidence_files[0].name.endswith("-open-binary.result.json")
    add_fake_ghidra(fake_rea)
    assert fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD).ok
    assert [c["command"] for c in mcp_calls(fake_rea)].count("--mcp") == 2


def test_a_session_that_dies_is_replaced(fake_rea, rom, workspace, monkeypatch):
    add_fake_ghidra(fake_rea)
    t = fake_rea.add_target(str(rom), STATEMENT)
    assert fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD).ok
    session = fake_rea.sessions.current
    ok, _ = session.call_tool("list_procedures", {}, 30)
    assert ok
    with pytest.raises(Exception):
        session.call_tool("crash", {}, 30)
    assert not session.alive
    again = fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD)
    assert again.ok and fake_rea.sessions.current is not session


def test_a_timed_out_call_drops_the_session(fake_rea, rom, workspace, settings_box, monkeypatch):
    add_fake_ghidra(fake_rea)
    monkeypatch.setenv("FAKE_REA_OPEN_S", "5")
    settings_box["settings"].rea_open_timeout_s = 60
    t = fake_rea.add_target(str(rom), STATEMENT)
    import alias.rea_session as rs
    real = rs.ReaSession.open
    monkeypatch.setattr(rs.ReaSession, "open", lambda self, path, load, timeout, key=None: real(self, path, load, 1, key))
    call = fake_rea.run("list-procedures", t["id"], workspace, options=ROM_LOAD)
    assert not call.ok and call.timed_out and call.error["code"] == "rea.timeout"
    assert fake_rea.sessions.current is None                       # its state is unknown: never reused


def test_sessions_can_be_switched_off(fake_rea, rom, workspace, settings_box):
    add_fake_ghidra(fake_rea)
    settings_box["settings"].rea_sessions = False
    t = fake_rea.add_target(str(rom), STATEMENT)
    call = fake_rea.run("decompile", t["id"], workspace, args={"address": "main"}, options=ROM_LOAD)
    assert call.ok and call.via == "cli" and not mcp_calls(fake_rea)
    assert fake_rea.calls()[-1]["flags"]["target-format"] == "raw-binary"


def test_mapping_cli_commands_to_session_tools():
    tools = MCP_TOOLS
    assert session_tool("decompile", {}, tools) == "procedure_pseudo_code"
    assert session_tool("list-procedures", {}, tools) == "list_procedures"
    assert session_tool("inspect-artifact", {}, tools) is None          # takes a path: not a session tool
    assert session_tool("nonsense", {}, tools) is None
    load, rest = split_options({**ROM_LOAD, "provider": "ghidra", "no-retain": True, "evidence_output": "x",
                                "detail": "summary"})
    assert load == {"format": "raw-binary", "architecture": "arm", "entry_point": "0x08000000", "provider_id": "ghidra"}
    assert rest == {"detail": "summary"}
    assert tool_arguments("procedure_pseudo_code", "decompile", {"procedure": "main", **rest},
                          tools["procedure_pseudo_code"]) == {"procedure": "main", "detail": "summary"}


def test_gba_roms_are_recognized(rom, tmp_path):
    assert raw_load_options(rom) == GBA_LOAD == ROM_LOAD
    exe = tmp_path / "tool.exe"
    exe.write_bytes(b"MZ" + b"\0" * 400)
    assert raw_load_options(exe) is None and raw_load_options(tmp_path / "missing.gba") is None
