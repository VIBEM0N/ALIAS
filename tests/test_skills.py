"""Skills: library, gating, prompt index, use_skill/propose_skill, /commands (alias/skills, SPEC §6e.5)."""

from pathlib import Path

from fastapi.testclient import TestClient

from alias.config import Settings
from alias.skills import SkillLibrary, parse_frontmatter
from tests.conftest import content_chunks, fake_lmstudio, make_app, parse_sse, text_chunks, tool_call_chunks


def test_frontmatter_subset():
    meta, body = parse_frontmatter(
        "---\nname: triage-exe\ndescription: 'Look at an EXE: strings, imports'\nsticky: yes\n"
        "platforms: [windows, linux]\nrequires-bins:\n  - ghidra\n  - strings\n# comment\n---\n\nSteps here.\n")
    assert meta["name"] == "triage-exe" and meta["description"] == "Look at an EXE: strings, imports"
    assert meta["sticky"] is True and meta["platforms"] == ["windows", "linux"]
    assert meta["requires-bins"] == ["ghidra", "strings"] and body.strip() == "Steps here."
    assert parse_frontmatter("no frontmatter") == ({}, "no frontmatter")


class FakeBrain:
    def __init__(self, root: Path):
        self.vault = root

    def write(self, rel, content, message, ai_written=True, source="alias"):
        p = self.vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return rel

    def read(self, rel):
        return (self.vault / rel).read_text(encoding="utf-8")

    def delete(self, rel, message):
        (self.vault / rel).unlink()


def test_library_gating_override_and_index(tmp_path):
    brain = FakeBrain(tmp_path)
    lib = SkillLibrary(brain, module_enabled=lambda m: m != "journal", which=lambda b: None)
    skills = lib.all()
    assert {"grill", "spec", "research", "retro", "handoff"} <= set(skills)
    assert lib.blocked(skills["retro"]) == "needs the journal module turned on"
    assert not skills["handoff"].user_invocable and not skills["grill"].model_invocable and skills["grill"].sticky

    index = lib.index_text(1500)
    assert "- research:" in index and "- spec:" in index
    assert "grill" not in index and "handoff" not in index and "retro" not in index     # user-only / internal / blocked
    tight = lib.index_text(120)
    assert len(tight) <= 120 and "research" in tight

    # A user skill with the same name replaces the shipped one; gating by program and platform.
    brain.write("_skills/research/SKILL.md", "---\nname: research\ndescription: My own research steps.\n---\nMine.\n", "x")
    brain.write("_skills/ghidra-triage/SKILL.md",
                "---\nname: ghidra-triage\ndescription: Triage with Ghidra.\nrequires-bins: [ghidra]\n---\nUse Ghidra.\n", "x")
    brain.write("_skills/mac-only/SKILL.md",
                "---\nname: mac-only\ndescription: Only on macOS.\nplatforms: [macos]\n---\nx\n", "x")
    brain.write("_skills/broken/SKILL.md", "---\nname: Bad Name!\n---\nx\n", "x")
    skills = lib.all()
    assert skills["research"].source == "user" and lib.load("research")[1].endswith("Mine.")
    assert lib.blocked(skills["ghidra-triage"]) == "needs ghidra on PATH"
    assert lib.blocked(skills["mac-only"]) == "only for macos"
    assert "_skills/broken/SKILL.md" in lib.errors

    assert lib.slash("/grill a CAN logger") == ("grill", "a CAN logger")
    assert lib.slash("/end") == ("end", "") and lib.slash("/handoff") == ("handoff", "")
    assert lib.slash("/nope") is None and lib.slash("not a command") is None


def _chat(c, cid, text):
    return dict(parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": text}).text))


def test_sticky_skill_runs_until_end(store, settings_box, tmp_path):
    transport, seen = fake_lmstudio(script=[text_chunks("Q1?"), text_chunks("Q2?"), text_chunks("Summary."),
                                            text_chunks("Plain.")])
    c = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = c.post("/api/conversations").json()["id"]
    _chat(c, cid, "/grill a CAN bus logger")
    assert "started the procedure /grill with: a CAN bus logger" in seen[0]["messages"][0]["content"]
    assert "Shared understanding" in seen[0]["messages"][0]["content"]
    _chat(c, cid, "it should log at 500 kbps")
    assert "Active procedure /grill" in seen[1]["messages"][0]["content"]
    _chat(c, cid, "/end")
    assert "typed /end" in seen[2]["messages"][0]["content"]
    _chat(c, cid, "thanks")
    assert "/grill" not in seen[3]["messages"][0]["content"].split("Skills (")[0]


def test_use_skill_and_proposals(store, settings_box, tmp_path):
    proposal = {"name": "triage-exe", "description": "Look at an unknown EXE before running it.",
                "instructions": "1. List strings.\n2. Check imports.\n3. Report what it probably does."}
    transport, seen = fake_lmstudio(script=[
        tool_call_chunks("use_skill", {"name": "research"}), text_chunks("Found it."),
        tool_call_chunks("propose_skill", proposal, "call_2"), text_chunks("I proposed a skill."),
    ])
    c = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = c.post("/api/conversations").json()["id"]
    ev = _chat(c, cid, "what do my notes say about the ECU?")
    system = seen[0]["messages"][0]["content"]
    assert "Skills (procedures you can load with use_skill" in system and "- research:" in system
    tool_result = seen[1]["messages"][-1]["content"]
    assert "# Skill: research" in tool_result and "Not sure" in tool_result
    assert ev["done"]["message"]["meta"]["tools"][0]["ok"]

    _chat(c, cid, "remember how to triage an exe as a skill")
    listed = {s["name"]: s for s in c.get("/api/skills").json()["skills"]}
    assert listed["triage-exe"]["status"] == "proposed" and not listed["triage-exe"]["usable"]
    assert (tmp_path / "vault" / "_skills" / "triage-exe" / "SKILL.md").exists()

    # Not usable until approved: /triage-exe answers without calling the model.
    n = len(seen)
    ev = _chat(c, cid, "/triage-exe setup.exe")
    assert len(seen) == n and "can't run right now" in ev["done"]["message"]["content"]
    assert c.post("/api/skills/triage-exe/approve").json()["usable"]
    assert {s["name"]: s for s in c.get("/api/skills").json()["skills"]}["triage-exe"]["status"] == "active"
    assert c.post("/api/skills/triage-exe/reject").status_code == 404       # only proposals can be rejected
    assert c.post("/api/skills/spec/approve").status_code == 404             # shipped skills need no approval


def test_builtin_commands_compact_and_handoff(store, settings_box, tmp_path):
    brief = "Brief written today.\n## Goal\n- finish the logger\n## Useful skills\n- /spec"
    transport, seen = fake_lmstudio(script=[text_chunks("One."), text_chunks("Two."), content_chunks(brief)])
    c = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = c.post("/api/conversations").json()["id"]
    _chat(c, cid, "first")
    ev = _chat(c, cid, "/compact")
    assert "nothing to compact" in ev["done"]["message"]["content"] and len(seen) == 1
    _chat(c, cid, "second")
    ev = _chat(c, cid, "/handoff")
    new_id = ev["done"]["message"]["meta"]["handoff_to"]
    assert "## Useful skills" in seen[2]["messages"][0]["content"]          # the handoff skill is the brief's template
    assert "{today}" not in seen[2]["messages"][0]["content"]
    assert "/compact" not in seen[2]["messages"][1]["content"]           # housekeeping isn't in the transcript
    msgs = c.get(f"/api/conversations/{new_id}").json()["messages"]
    assert "finish the logger" in msgs[0]["content"]
