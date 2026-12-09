"""Rebuild campaigns (SPEC §6i, M5c): survey, the user's list, per-system investigation then build into one
engine, lanes overlapping, final assembly; stops at problems; resumable."""

import json

import pytest
from fastapi.testclient import TestClient

from alias.campaigns import (CampaignError, Campaigns, campaign_context, check_systems, connection_problems,
                             parse_systems, validate_systems)
from alias.worker import Worker
from tests.conftest import content_chunks, fake_lmstudio, make_app, text_chunks, tool_call_chunks
from tests.test_rebuild import EV, GOOD_SPEC, STATEMENT, core_with, save_evidence, target  # noqa: F401

SYSTEMS = f"""# Systems

## Systems
1. **save files** - The save format: name and score. Needs: none. Size: small. ({EV[0]})
2. **settings** - The settings screen and where it stores its choices. Needs: save files. Size: small. ({EV[1]})
3. **tile map** - The tile grid and what each tile does. Needs: save files. Size: medium. ({EV[2]})

## Left out
Music: not needed for the engine.
"""


def spec_for(connections: str) -> str:
    return GOOD_SPEC + f"\n## Connections\n{connections}\n"


SPECS = {"save files": spec_for("None."),
         "settings": spec_for("Settings are stored in a save file, using the save files format."),
         "tile map": spec_for("The map's progress is kept in the save files format.")}


def fake_finish(core, store, pid, files):
    """A project whose steps ALIAS ran: the files it wrote, its Evidence, all steps done, status done."""
    p = core.projects.get(pid)
    ws = core.projects._workspace(p)
    save_evidence(ws, pseudo=True)
    for rel, text in files.items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text, encoding="utf-8")
    if not p["steps"]:
        store.run("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, blocked_by) "
                  "VALUES (?,?,0,'Research','x','[]','research','[]')", (f"s_{pid}", pid))
    store.run("UPDATE project_steps SET status='done' WHERE project_id=?", (pid,))
    store.run("UPDATE projects SET status='done' WHERE id=?", (pid,))


def fake_plan(store, pid):
    store.run("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, blocked_by) "
              "VALUES (?,?,0,'Research','x','[]','research','[]')", (f"s_{pid}", pid))
    store.run("UPDATE projects SET status='awaiting_approval' WHERE id=?", (pid,))


def surveyed(core, store, fake_rea, target, leave_out=""):  # noqa: F811
    t = fake_rea.add_target(str(target), STATEMENT)
    c = core.campaigns.create("Saver engine", "my own save-and-settings app engine", t["id"], leave_out)
    fake_finish(core, store, c["survey_project_id"], {"SYSTEMS.md": SYSTEMS})
    assert core.campaigns.tick()
    return core.campaigns.get(c["id"])


def finish_build(core, store, engine_id, slug, extra=None):
    """The engine's step for one system, done (files written, as the builder would)."""
    e = core.projects.get(engine_id)
    ws = core.projects._workspace(e)
    files = {f"engine/{slug}/__init__.py": "VALUE = 1\n",
             f"tests/test_{slug}.py": "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n"
                                      "        self.assertTrue(True)\n",
             "INTERFACES.md": ((ws / "INTERFACES.md").read_text(encoding="utf-8") if (ws / "INTERFACES.md").is_file()
                               else "# Interfaces\n") + f"\n## {slug}\nVALUE\n", **(extra or {})}
    for rel, text in files.items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text, encoding="utf-8")
    step = next(s for s in e["steps"] if s["status"] != "done")
    store.run("UPDATE project_steps SET status='done', started_at=1, finished_at=3601 WHERE id=?", (step["id"],))
    core.projects._advance(engine_id)


# ---------------------------------------------------------------- the gates
def test_the_systems_gate(tmp_path):
    save_evidence(tmp_path)
    assert check_systems(SYSTEMS, tmp_path) == []
    found = parse_systems(SYSTEMS)
    assert [s["slug"] for s in found] == ["save_files", "settings", "tile_map"]
    assert found[1]["depends_on"] == ["save_files"] and found[2]["size"] == "medium" and found[0]["depends_on"] == []
    assert "Music" not in json.dumps(found) and found[0]["scope"].startswith("The save format")
    swapped = SYSTEMS.replace("1. **save files**", "9. **save files**")
    lines = swapped.splitlines()
    i, j = next(k for k, ln in enumerate(lines) if "save files**" in ln), next(k for k, ln in enumerate(lines) if "**settings**" in ln)
    lines[i], lines[j] = lines[j], lines[i]
    assert any("later in the list" in p for p in check_systems("\n".join(lines), tmp_path))
    assert any("not in the list" in p for p in check_systems(SYSTEMS.replace("Needs: save files. Size: small",
                                                                              "Needs: sound. Size: small"), tmp_path))
    assert any("cites no Evidence" in p for p in check_systems(SYSTEMS.replace(f" ({EV[2]})", ""), tmp_path))
    assert any("never saved" in p for p in check_systems(SYSTEMS.replace(EV[2], "ev_" + "7" * 24), tmp_path))
    many = "## Systems\n" + "\n".join(f"{i}. **s{i}** - x. Needs: none. Size: small. ({EV[0]})" for i in range(1, 14))
    assert any("at most 12" in p for p in check_systems(many, tmp_path))
    assert check_systems("# nothing here", tmp_path) == ["SYSTEMS.md has no '## Systems' section"]


def test_a_spec_must_say_how_it_connects():
    systems = [{"idx": i, "slug": s, "name": s.replace("_", " "), "stage": "waiting", "depends_on": d}
               for i, (s, d) in enumerate([("save_files", []), ("settings", ["save_files"]), ("tile_map", ["save_files"])])]
    assert connection_problems(SPECS["settings"], systems[1], systems) == []
    assert connection_problems(SPECS["save files"], systems[0], systems) == []
    assert "no 'Connections' section" in connection_problems(GOOD_SPEC, systems[1], systems)[0]
    assert "doesn't mention 'save files'" in connection_problems(spec_for("None."), systems[1], systems)[0]
    later = connection_problems(spec_for("Uses the save files format and the tile map grid."), systems[1], systems)
    assert len(later) == 1 and "'tile map', which is built after this one" in later[0]


def test_a_bad_dependency_order_is_refused():
    ok = validate_systems([{"name": "Save Files"}, {"name": "settings", "depends_on": ["save files"], "size": "huge"}])
    assert ok[1]["depends_on"] == ["save_files"] and ok[1]["size"] == "medium"
    with pytest.raises(CampaignError, match="must come before it"):
        validate_systems([{"name": "settings", "depends_on": ["save files"]}, {"name": "save files"}])
    with pytest.raises(CampaignError, match="isn't in the list"):
        validate_systems([{"name": "settings", "depends_on": ["sound"]}])
    with pytest.raises(CampaignError, match="can't need itself"):
        validate_systems([{"name": "maps", "depends_on": ["maps"]}])
    with pytest.raises(CampaignError, match="twice"):
        validate_systems([{"name": "maps"}, {"name": "Maps"}])
    with pytest.raises(CampaignError, match="At most 12"):
        validate_systems([{"name": f"s{i}"} for i in range(13)])


# ---------------------------------------------------------------- survey and approval
def test_the_survey_plans_a_systems_list_then_waits_for_the_user(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    plan = {"steps": [{"title": "Find the main loop", "kind": "research", "instructions": "x", "outputs": ["findings/loop.md"]}]}
    core, seen = core_with(store, tmp_path, settings_box, fake_rea, [content_chunks(json.dumps(plan))])
    t = fake_rea.add_target(str(target), STATEMENT)
    with pytest.raises(CampaignError):
        core.campaigns.create("x", "an engine", "t_missing")
    c = core.campaigns.create("Saver engine", "my own save-and-settings app engine", t["id"], leave_out="tile map")
    assert c["status"] == "surveying" and c["survey"]["status"] == "planning"
    sp = core.projects.get(c["survey_project_id"])
    assert sp["purpose"] == "survey" and sp["lane"] == "rea" and sp["campaign_id"] == c["id"]
    w = Worker(core)
    w.acquire()
    assert w.tick("rea")                                          # plans the survey
    sp = core.projects.get(sp["id"])
    assert [s["title"] for s in sp["steps"]] == ["Find the main loop", "Write the systems list", "Write the report"]
    assert sp["steps"][1]["outputs"] == ["SYSTEMS.md"]
    assert "SURVEY of a rebuild campaign" in seen[0]["messages"][0]["content"] and "Leave out: tile map" in seen[0]["messages"][0]["content"]
    brief = core.projects._brief(sp, sp["steps"][1], core.projects._workspace(sp))
    assert "SYSTEMS.md lists the program's systems" in brief
    assert core.campaigns.tick()                                  # starting the campaign approved the survey
    assert core.projects.get(sp["id"])["status"] == "running"

    fake_finish(core, store, sp["id"], {"SYSTEMS.md": SYSTEMS})
    assert core.campaigns.tick()
    c = core.campaigns.get(c["id"])
    assert c["status"] == "awaiting_approval"
    assert [(s["name"], s["depends_on"], s["stage"]) for s in c["systems"]] == [
        ("save files", [], "proposed"), ("settings", ["save_files"], "proposed")]        # tile map left out
    assert not core.campaigns.tick()                                                     # waits for the user


def test_review_mode_waits_after_a_spec_and_the_lanes_overlap(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    c = surveyed(core, store, fake_rea, target)
    with pytest.raises(CampaignError):
        core.campaigns.approve(c["id"], "review", ["run_python"])                        # nothing runs without REA
    c = core.campaigns.approve(c["id"], "review", ["rea_run"])
    engine = core.projects.get(c["engine_project_id"])
    assert engine["purpose"] == "build" and engine["status"] == "waiting" and engine["campaign_id"] == c["id"]
    assert (core.projects._workspace(engine) / "run_tests.py").is_file()
    assert json.loads(engine["allowed_tools"]) == []

    assert core.campaigns.tick()                                  # system 1's investigation starts
    c = core.campaigns.get(c["id"])
    s1 = c["systems"][0]
    assert [s["stage"] for s in c["systems"]] == ["investigating", "waiting", "waiting"]
    inv1 = core.projects.get(s1["investigation_project_id"])
    assert inv1["purpose"] == "rebuild" and inv1["systems"] == "save files" and inv1["campaign_id"] == c["id"]
    fake_plan(store, inv1["id"])
    core.campaigns.tick()
    assert core.projects.get(inv1["id"])["status"] == "running"   # its plan is approved with the campaign's approvals

    fake_finish(core, store, inv1["id"], {"SPEC.md": SPECS["save files"]})
    assert core.campaigns.tick()
    c = core.campaigns.get(c["id"])
    assert [s["stage"] for s in c["systems"]] == ["spec_ready", "investigating", "waiting"]   # review: no build yet
    assert not core.projects.get(engine["id"])["steps"]
    inv2 = core.projects.get(c["systems"][1]["investigation_project_id"])
    context = campaign_context(core.projects, inv2)
    assert "The spec of the earlier system 'save files'" in context and "## Connections" in context
    assert "Evidence" not in context.split("spec of the earlier system")[0]

    core.campaigns.approve_spec(c["id"], 0)
    assert core.campaigns.tick()
    c = core.campaigns.get(c["id"])
    assert [s["stage"] for s in c["systems"]] == ["building", "investigating", "waiting"]    # both lanes busy
    engine = core.projects.get(engine["id"])
    assert engine["status"] == "running" and engine["source_project_id"] == inv1["id"]
    assert [s["title"] for s in engine["steps"]] == ["Build save files"]
    assert engine["steps"][0]["outputs"] == ["tests/test_save_files.py", "INTERFACES.md"]
    ws = core.projects._workspace(engine)
    assert (ws / "spec" / "save_files" / "SPEC.md").read_text(encoding="utf-8") == SPECS["save files"]
    assert "spec_gaps" in core.projects.modules_for(engine) and "rea" not in core.projects.modules_for(engine)
    brief = core.projects._brief(engine, engine["steps"][0], ws)
    assert "ENGINE of a rebuild campaign" in brief and "spec/save_files/SPEC.md" in brief
    with pytest.raises(CampaignError):
        core.campaigns.approve_spec(c["id"], 0)                   # already past review

    # a restart in the middle: a new scheduler over the same database carries on, nothing twice
    again = Campaigns(store, core.projects, fake_rea)
    assert not again.tick()
    assert [s["stage"] for s in again.get(c["id"])["systems"]] == ["building", "investigating", "waiting"]
    assert len(store.rows("SELECT * FROM projects WHERE campaign_id=? AND purpose='rebuild'", (c["id"],))) == 2


def test_unattended_runs_through_to_the_assembled_app(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    c = surveyed(core, store, fake_rea, target)
    c = core.campaigns.approve(c["id"], "unattended", ["rea_run"])
    eid = c["engine_project_id"]
    for _ in range(30):
        core.campaigns.tick()
        c = core.campaigns.get(c["id"])
        if c["status"] != "running":
            break
        for s in c["systems"]:
            inv = s["investigation"]
            if s["stage"] == "investigating" and inv["status"] in ("planning", "running"):
                fake_finish(core, store, inv["id"], {"SPEC.md": SPECS[s["name"]]})
            if s["stage"] == "building":
                finish_build(core, store, eid, s["slug"])
        e = core.projects.get(eid)
        if c["assembly_step_id"] and e["status"] == "running":
            finish_build(core, store, eid, "integration", {"app.py": "print('app')\n", "HOW_TO_RUN.md": "run it\n",
                                                            "CONTENT.md": "formats\n"})
    assert c["status"] == "done", (c["status"], c["error"])
    assert [s["stage"] for s in c["systems"]] == ["done", "done", "done"]
    e = core.projects.get(eid)
    assert e["status"] == "done" and [s["title"] for s in e["steps"]] == [
        "Build save files", "Build settings", "Build tile map", "Assemble the app"]
    assert c["estimate"]["measured"] and c["estimate"]["left_hours"] == 0


def test_a_build_that_breaks_an_earlier_system_stops_the_campaign(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    settings_box["settings"] = settings_box["settings"].model_copy(update={"step_max_attempts": 1})
    broken = "def decode(b):\n    return 'broken'\n"
    script = [tool_call_chunks("write_file", {"path": "engine/save_files/__init__.py", "content": broken}),
              tool_call_chunks("write_file", {"path": "tests/test_settings.py", "content":
                                              "import unittest\n\nclass Settings(unittest.TestCase):\n"
                                              "    def test_default(self):\n        self.assertEqual(1, 1)\n"}, "call_2"),
              tool_call_chunks("write_file", {"path": "INTERFACES.md", "content": "# Interfaces\n## settings\nnone\n"},
                               "call_3"),
              text_chunks("Built settings (and tidied save files).")]
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, script)
    c = surveyed(core, store, fake_rea, target)
    c = core.campaigns.approve(c["id"], "unattended", ["rea_run", "run_python"])
    eid = c["engine_project_id"]
    core.campaigns.tick()
    fake_finish(core, store, core.campaigns.get(c["id"])["systems"][0]["investigation_project_id"],
                {"SPEC.md": SPECS["save files"]})
    core.campaigns.tick()                                         # builds system 1; investigates system 2
    finish_build(core, store, eid, "save_files", {
        "engine/save_files/__init__.py": "def decode(b):\n    return b[5:5 + b[4]].decode()\n",
        "tests/test_save_files.py": "import sys, pathlib, unittest\nsys.path.insert(0, str(pathlib.Path(__file__)"
                                    ".resolve().parent.parent))\nfrom engine.save_files import decode\n\n"
                                    "class SaveFiles(unittest.TestCase):\n    def test_abc(self):\n"
                                    "        self.assertEqual(decode(bytes.fromhex('5341563103414243')), 'ABC')\n"})
    core.campaigns.tick()
    fake_finish(core, store, core.campaigns.get(c["id"])["systems"][1]["investigation_project_id"],
                {"SPEC.md": SPECS["settings"]})
    core.campaigns.tick()
    assert core.campaigns.get(c["id"])["systems"][1]["stage"] == "building"

    w = Worker(core)
    w.acquire()
    assert w.tick("main")                                         # system 2's build step breaks system 1
    e = core.projects.get(eid)
    step = e["steps"][1]
    assert step["status"] == "failed" and "test_abc" in step["error"] and "earlier systems included" in step["error"]
    core.campaigns.tick()
    c = core.campaigns.get(c["id"])
    assert c["status"] == "needs_review" and "settings" in c["error"] and "test_abc" in c["error"]
    assert [s["stage"] for s in c["systems"]][:2] == ["done", "failed"]
    assert len(core.projects.get(eid)["steps"]) == 2              # system 3 is never built on a broken system 2
    msgs = [m["content"] for m in store.list_messages(e["conversation_id"])]
    assert any("Campaign paused" in m for m in msgs)

    with pytest.raises(CampaignError, match="already done"):
        core.campaigns.skip(c["id"], 0)                           # built: can't be skipped
    c = core.campaigns.skip(c["id"], 1)                           # nothing needs settings: skip it
    assert [s["stage"] for s in c["systems"]][:2] == ["done", "skipped"]
    ws = core.projects._workspace(e)
    assert not (ws / "tests" / "test_settings.py").exists() and (ws / "skipped" / "settings" / "test_settings.py").is_file()
    assert len(core.projects.get(eid)["steps"]) == 1


def test_skipping_a_system_others_need(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    core, _ = core_with(store, tmp_path, settings_box, fake_rea, [])
    c = surveyed(core, store, fake_rea, target)
    c = core.campaigns.approve(c["id"], "review", ["rea_run"])
    core.campaigns.tick()
    with pytest.raises(CampaignError, match="Later systems need 'save files': settings, tile map"):
        core.campaigns.skip(c["id"], 0)
    inv1 = core.campaigns.get(c["id"])["systems"][0]["investigation_project_id"]
    c = core.campaigns.skip(c["id"], 0, cascade=True)
    assert [s["stage"] for s in c["systems"]] == ["skipped"] * 3
    assert c["systems"][1]["error"] == "skipped: it needs save files"
    assert core.projects.get(inv1)["status"] == "cancelled"
    core.campaigns.tick()
    c = core.campaigns.get(c["id"])
    assert c["status"] == "needs_review" and "Every system is skipped" in c["error"]


def test_api_campaigns(store, tmp_path, settings_box, fake_rea, target):  # noqa: F811
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path, rea=fake_rea))
    core = client.app.state.core
    t = fake_rea.add_target(str(target), STATEMENT)
    assert client.post("/api/campaigns", json={"target_id": t["id"], "goal": "x"}).status_code == 422
    r = client.post("/api/campaigns", json={"target_id": t["id"], "goal": "my own save editor engine"})
    assert r.status_code == 200 and r.json()["status"] == "surveying"
    cid = r.json()["id"]
    fake_finish(core, store, r.json()["survey_project_id"], {"SYSTEMS.md": SYSTEMS})
    core.campaigns.tick()
    c = client.get(f"/api/campaigns/{cid}").json()
    assert c["status"] == "awaiting_approval" and len(c["systems"]) == 3 and "worker" in c
    bad = [{"name": "settings", "depends_on": ["save files"]}, {"name": "save files"}]
    r = client.put(f"/api/campaigns/{cid}/systems", json={"systems": bad})
    assert r.status_code == 422 and "must come before it" in r.json()["detail"]
    good = [{"name": "save files", "size": "small"}, {"name": "settings", "depends_on": ["save files"]}]
    r = client.put(f"/api/campaigns/{cid}/systems", json={"systems": good})
    assert [s["name"] for s in r.json()["systems"]] == ["save files", "settings"]
    r = client.post(f"/api/campaigns/{cid}/approve", json={"mode": "review", "allowed_tools": ["rea_run", "run_python"]})
    assert r.status_code == 200 and r.json()["engine"]["status"] == "waiting"
    assert client.put(f"/api/campaigns/{cid}/systems", json={"systems": good}).status_code == 422
    assert [x["id"] for x in client.get("/api/campaigns").json()] == [cid]
    assert client.post(f"/api/campaigns/{cid}/pause").json()["status"] == "paused"
    assert client.post(f"/api/campaigns/{cid}/resume").json()["status"] == "running"
    assert client.post(f"/api/campaigns/{cid}/systems/5/skip", json={}).status_code == 422
    assert client.post(f"/api/campaigns/{cid}/dance").status_code == 404
    assert client.post(f"/api/campaigns/{cid}/cancel").json()["status"] == "cancelled"
    assert client.get("/api/campaigns/cmp_nope").status_code == 404
    links = store.rows("SELECT * FROM links WHERE src_type='campaign' AND src_id=?", (cid,))
    assert {lk["kind"] for lk in links} == {"survey", "engine"}
