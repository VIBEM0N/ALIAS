"""Rebuild campaigns (SPEC §6i, M5c): many systems, one engine of the user's own.

A campaign is a small scheduler over ordinary projects:

- a **survey** investigation (purpose ``survey``) writes a gated SYSTEMS.md;
- the user edits and approves the list (the main checkpoint);
- per system, in order: a rebuild **investigation** (its SPEC.md also says how it connects to earlier systems),
  then a **build step** added to one shared **engine** project, where every test so far must keep passing;
- the lanes overlap: system N builds on the main lane while system N+1 is investigated on the REA lane;
- after the last system, an **assembly** step makes it a runnable app with made-up sample content.

Nothing here runs a model or REA itself: it creates and approves projects and steps, and the worker runs them.
Each system's stage is worked out again from its projects on every tick, so a campaign carries on after a restart.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from alias.db import Store, new_id
from alias.rea import EVIDENCE_DIR, SPEC_FILE, _sections, evidence_ids, workspace_evidence_ids

log = logging.getLogger("alias.campaigns")

SYSTEMS_FILE = "SYSTEMS.md"
INTERFACES_FILE = "INTERFACES.md"
RUN_TESTS = "run_tests.py"
MAX_CAMPAIGN_SYSTEMS = 12
SIZES = ("small", "medium", "large")
MODES = ("review", "unattended")
CAMPAIGN_TOOLS = ("rea_run", "run_python")
# what a system's stage can be (SPEC §6i.5)
STAGES = ("proposed", "waiting", "investigating", "spec_ready", "building", "done", "failed", "skipped")
ACTIVE_CAMPAIGN = ("surveying", "running", "needs_review")
DEFAULT_HOURS = {"investigation": 3.0, "build": 1.5}

SURVEY_PLAN_RULES = """This investigation is the SURVEY of a rebuild campaign: it maps the program's systems so the user can rebuild them one by one into an engine of their own. Campaign goal: {goal}.{leave_out}
- Plan a few research steps: find the main loop and the calls it makes each frame; the entry points of subsystems (callback tables, state machines, dispatch on a state number); and for each candidate system its main functions and which other systems it uses. Cite ev_... ids.
- Breadth, not depth: the later investigations work out each system's data and logic.
- ALIAS adds the steps that write SYSTEMS.md and then REPORT.md; plan the research that feeds them."""
SYSTEMS_RULES = """SYSTEMS.md lists the program's systems in the order to rebuild them: each one only after the systems it needs. Use a '## Systems' section with one numbered item per system, at most {max} (merge small ones), in exactly this form:
1. **maps** - The overworld grid: tiles, collision and what each tile does. Needs: none. Size: large. (ev_...)
2. **wild encounters** - Which creatures appear in grass and how often. Needs: maps. Size: medium. (ev_...)
Name: a few lower-case words. Needs: names of systems earlier in the list, or 'none'. Size: small, medium or large. Every item cites the ev_... ids that show the system exists (its main function or table). Add a '## Left out' section for what you saw but don't propose, and why."""
CONNECTIONS_RULES = """This spec is one system of a rebuild campaign ('{campaign}'). Add a '## Connections' section that names, by their campaign names, the earlier systems this one uses ({needs}) and how (e.g. 'encounter tables are keyed by the map id from the maps spec'), or 'None.' if it uses none. Name only systems from the campaign list: {names}."""
ENGINE_RULES = """This project is the ENGINE of a rebuild campaign: one Python app that grows by one system per step, written only from specs (spec/<system>/SPEC.md, each written by a reverse-engineering investigation). There are no tools to inspect the original program, and the engine must not contain anything copied from it (code, graphics, text, music, maps); it works with the user's own data.
- Each system lives in engine/<system>/ (a package with __init__.py) and has its tests in tests/test_<system>.py: unittest, standard library only, one test per acceptance example of its spec, starting with `import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))`.
- INTERFACES.md lists each system's public functions and data types (one '## <system>' section each). Read it first; use earlier systems through what it lists, and never break them.
- run_tests.py (written by ALIAS) runs ALL tests: after your step ALIAS runs it too, and the step only passes when every test passes, earlier systems included.
- If a spec doesn't say something you need, don't invent it: ask with report_spec_gap and end the step; ALIAS holds it until the spec answers. Where a question can't be answered, use a clearly marked placeholder and note it in GAPS.md.
- Never change files in spec/."""
RUN_TESTS_PY = '''"""Runs every test of the engine (written by ALIAS for the campaign; run it with: python run_tests.py)."""
import pathlib
import sys
import unittest

root = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(root))
suite = unittest.defaultTestLoader.discover(str(root / "tests"), pattern="test_*.py")
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
'''


class CampaignError(ValueError):
    """A request that doesn't fit the campaign's current state."""


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")[:40]


# ---------------------------------------------------------------- SYSTEMS.md
def parse_systems(text: str) -> list[dict[str, Any]]:
    """The items of SYSTEMS.md's Systems section: name, scope, depends_on (slugs), size, evidence ids."""
    body = next((b for h, b in _sections(text) if h.startswith("system")), "")
    items: list[str] = []
    for line in body.splitlines():
        if re.match(r"^\s{0,3}(?:\d+[.)]|[-*+])\s+\S", line):
            items.append(line)
        elif items and line.strip():
            items[-1] += " " + line.strip()
    out = []
    for raw in items:
        item = re.sub(r"^\s*(?:\d+[.)]|[-*+])\s+", "", raw).strip()
        m = re.match(r"\*\*(.+?)\*\*\s*[-:–—]?\s*(.*)$", item) or re.match(r"`(.+?)`\s*[-:–—]?\s*(.*)$", item) \
            or re.match(r"([^:–—]+?)\s+[-–—]\s+(.*)$", item) or re.match(r"([^:]+?):\s+(.*)$", item)
        name, rest = (m.group(1), m.group(2)) if m else (item[:40], "")
        name = " ".join(name.strip(" *`").split())
        needs_m = re.search(r"\bneeds?\s*:\s*([^.;\n(]*)", rest, re.I)
        size_m = re.search(r"\bsize\s*:\s*(small|medium|large)", rest, re.I)
        scope = re.split(r"\bneeds?\s*:|\bsize\s*:", rest, flags=re.I)[0]
        scope = re.sub(r"\(?\bev_[0-9a-f]{8,}\b\)?", "", scope).strip(" .-")
        needs = []
        if needs_m:
            for part in re.split(r",|\band\b|;|/", needs_m.group(1)):
                part = part.strip(" *`'\"")
                if part and part.lower() not in ("none", "nothing", "-", "n/a"):
                    needs.append(slugify(part))
        out.append({"name": name, "slug": slugify(name), "scope": scope[:300], "depends_on": needs,
                    "size": size_m.group(1).lower() if size_m else "medium", "evidence": sorted(evidence_ids(raw))})
    return out


def check_systems(text: str, workspace) -> list[str]:
    """The survey gate (SPEC §6i.1). Returns problems; [] means it passes."""
    if not any(h.startswith("system") for h, _ in _sections(text)):
        return ["SYSTEMS.md has no '## Systems' section"]
    systems = parse_systems(text)
    if not systems:
        return ["SYSTEMS.md's Systems section lists no systems (one numbered item each)"]
    problems = []
    if len(systems) > MAX_CAMPAIGN_SYSTEMS:
        problems.append(f"SYSTEMS.md lists {len(systems)} systems; at most {MAX_CAMPAIGN_SYSTEMS} (merge smaller ones)")
    saved = workspace_evidence_ids(workspace)
    seen: set[str] = set()
    for i, s in enumerate(systems, start=1):
        if not s["slug"]:
            problems.append(f"System {i} has no name")
            continue
        if s["slug"] in seen:
            problems.append(f"'{s['name']}' is listed twice")
        if not s["evidence"]:
            problems.append(f"'{s['name']}' cites no Evidence (ev_...): cite what shows it exists")
        elif set(s["evidence"]) - saved:
            problems.append(f"'{s['name']}' cites Evidence that ALIAS never saved: " +
                            ", ".join(e[:20] + "..." for e in sorted(set(s["evidence"]) - saved)[:3]))
        for d in s["depends_on"]:
            if d not in seen:
                where = "later in the list" if d in {x["slug"] for x in systems} else "not in the list"
                problems.append(f"'{s['name']}' needs '{d}', which is {where}: list each system after what it needs")
        seen.add(s["slug"])
    return problems


def validate_systems(systems: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The user's edited list (SPEC §6i.2): names unique, each after what it needs, at most 12."""
    if not systems:
        raise CampaignError("Keep at least one system.")
    if len(systems) > MAX_CAMPAIGN_SYSTEMS:
        raise CampaignError(f"At most {MAX_CAMPAIGN_SYSTEMS} systems per campaign; merge some or start another campaign.")
    out, seen = [], {}
    for i, s in enumerate(systems, start=1):
        name = " ".join(str(s.get("name") or "").split())[:60]
        slug = slugify(name)
        if not slug:
            raise CampaignError(f"System {i} needs a name.")
        if slug in seen:
            raise CampaignError(f"'{name}' is in the list twice.")
        needs = []
        for d in s.get("depends_on") or []:
            ds = slugify(str(d))
            if not ds:
                continue
            if ds == slug:
                raise CampaignError(f"'{name}' can't need itself.")
            if ds not in seen:
                raise CampaignError(f"'{name}' needs '{d}', which must come before it in the list." if
                                    any(slugify(str(x.get('name'))) == ds for x in systems) else
                                    f"'{name}' needs '{d}', which isn't in the list.")
            needs.append(ds)
        size = str(s.get("size") or "medium").lower()
        out.append({"name": name, "slug": slug, "scope": " ".join(str(s.get("scope") or "").split())[:300],
                    "depends_on": sorted(set(needs), key=needs.index), "size": size if size in SIZES else "medium"})
        seen[slug] = name
    return out


def connection_problems(text: str, system: dict[str, Any], systems: list[dict[str, Any]]) -> list[str]:
    """A campaign system's spec must say how it connects (SPEC §6i.3): a Connections section that names every
    system it needs, and names no system of the campaign that isn't built before it."""
    body = next((b for h, b in _sections(text) if "connection" in h), None)
    needs = system["depends_on"]
    if body is None:
        return ["SPEC.md has no 'Connections' section: name the earlier systems this one uses and how, or write 'None.'"]
    norm = " " + re.sub(r"[^a-z0-9]+", " ", body.lower()) + " "
    names = {s["slug"]: s for s in systems}
    problems = [f"The Connections section doesn't mention '{names[d]['name'] if d in names else d}', which this system "
                "needs" for d in needs if f" {d.replace('_', ' ')} " not in norm]
    earlier = {s["slug"] for s in systems if s["idx"] < system["idx"] and s["stage"] != "skipped"}
    for s in systems:
        if s["slug"] == system["slug"] or s["slug"] in earlier:
            continue
        if f" {s['slug'].replace('_', ' ')} " in norm and len(s["slug"]) > 2:
            when = "skipped" if s["stage"] == "skipped" else "built after this one"
            problems.append(f"The Connections section names '{s['name']}', which is {when}: a spec may only use "
                            "systems built before it")
    return problems


# ---------------------------------------------------------------- hooks used by alias.projects
def campaign_of(store: Store, p: dict[str, Any]) -> dict[str, Any] | None:
    if not p.get("campaign_id"):
        return None
    rows = store.rows("SELECT * FROM campaigns WHERE id=?", (p["campaign_id"],))
    return rows[0] if rows else None


def systems_of(store: Store, cid: str) -> list[dict[str, Any]]:
    rows = store.rows("SELECT * FROM campaign_systems WHERE campaign_id=? ORDER BY idx", (cid,))
    for s in rows:
        s["depends_on"] = json.loads(s["depends_on"] or "[]")
    return rows


def is_engine(store: Store, p: dict[str, Any]) -> bool:
    c = campaign_of(store, p)
    return bool(c and c["engine_project_id"] == p["id"])


def system_of(store: Store, p: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]] | None:
    """(campaign, system, all systems) for a campaign's per-system investigation."""
    c = campaign_of(store, p)
    if not c:
        return None
    systems = systems_of(store, c["id"])
    s = next((s for s in systems if s["investigation_project_id"] == p["id"]), None)
    return (c, s, systems) if s else None


def engine_finished_building(store: Store, p: dict[str, Any]) -> bool:
    """Whether the engine's assembly step exists and is done (only then may the engine be 'done')."""
    c = campaign_of(store, p)
    if not c or not c["assembly_step_id"]:
        return False
    st = store.rows("SELECT status FROM project_steps WHERE id=?", (c["assembly_step_id"],))
    return bool(st) and st[0]["status"] == "done"


def campaign_context(projects, p: dict[str, Any]) -> str:
    """For a campaign system's investigation: the specs of the systems before it (specs only, never their
    Evidence), INTERFACES.md so far, and the connections rule."""
    found = system_of(projects.store, p)
    if not found:
        return ""
    c, system, systems = found
    parts = [f"This investigation is system {system['idx'] + 1} of {len(systems)} of the rebuild campaign "
             f"'{c['name']}' ({c['goal']}): **{system['name']}**: {system['scope']}"]
    budget = 12000
    for s in systems:
        if s["idx"] >= system["idx"] or s["stage"] == "skipped" or not s["investigation_project_id"]:
            continue
        inv = projects.store.rows("SELECT * FROM projects WHERE id=?", (s["investigation_project_id"],))
        spec = projects._workspace(inv[0]) / SPEC_FILE if inv else None
        if spec and spec.is_file() and budget > 0:
            text = spec.read_text(encoding="utf-8", errors="replace")
            cut = text[:min(budget, 4000)]
            budget -= len(cut)
            parts.append(f"The spec of the earlier system '{s['name']}'" + (" (shortened)" if len(cut) < len(text) else "")
                         + f":\n{cut}")
    engine = projects.store.rows("SELECT * FROM projects WHERE id=?", (c["engine_project_id"],)) \
        if c["engine_project_id"] else []
    if engine:
        iface = projects._workspace(engine[0]) / INTERFACES_FILE
        if iface.is_file():
            parts.append("INTERFACES.md of the engine so far (what earlier systems offer):\n" +
                         iface.read_text(encoding="utf-8", errors="replace")[:5000])
    names = {s["slug"]: s["name"] for s in systems}
    parts.append(CONNECTIONS_RULES.format(campaign=c["name"],
                                          needs=", ".join(names.get(d, d) for d in system["depends_on"]) or "none",
                                          names=", ".join(s["name"] for s in systems)))
    return "\n\n".join(parts)


def spec_pairs(projects, p: dict[str, Any]) -> list[tuple[Path, Path]]:
    """(investigation's SPEC.md, the engine's copy) for every system that has reached its build."""
    c = campaign_of(projects.store, p)
    if not c:
        return []
    out = []
    ws = projects._workspace(p)
    for s in systems_of(projects.store, c["id"]):
        if not s["build_step_id"] or not s["investigation_project_id"] or s["stage"] == "skipped":
            continue
        inv = projects.store.rows("SELECT * FROM projects WHERE id=?", (s["investigation_project_id"],))
        if inv:
            out.append((projects._workspace(inv[0]) / SPEC_FILE, ws / "spec" / s["slug"] / SPEC_FILE))
    return out


def failing_tests(output: str) -> list[str]:
    """Test names from unittest's FAIL:/ERROR: lines."""
    return list(dict.fromkeys(m.group(1) for m in re.finditer(r"(?m)^(?:FAIL|ERROR): (\S+ \([^)]*\))", output)))[:8]


# ---------------------------------------------------------------- the scheduler
class Campaigns:
    def __init__(self, store: Store, projects, rea=None):
        self.store = store
        self.projects = projects
        self.rea = rea
        self._lock = threading.Lock()           # the worker's two lanes both tick

    # ------------------------------------------------------------ reads
    def get(self, cid: str) -> dict[str, Any] | None:
        rows = self.store.rows("SELECT * FROM campaigns WHERE id=?", (cid,))
        if not rows:
            return None
        c = rows[0]
        c["allowed_tools"] = json.loads(c["allowed_tools"] or "[]")
        c["systems"] = systems_of(self.store, cid)
        for s in c["systems"]:
            s["investigation"] = self._project_brief(s["investigation_project_id"])
            st = self.store.rows("SELECT status, attempts, error, started_at, finished_at FROM project_steps WHERE id=?",
                                 (s["build_step_id"],)) if s["build_step_id"] else []
            s["build"] = st[0] if st else None
            s["dependents"] = [x["name"] for x in self._dependents(c["systems"], s["slug"])]
        c["survey"] = self._project_brief(c["survey_project_id"])
        c["engine"] = self._project_brief(c["engine_project_id"])
        c["target"] = self.rea.target(c["target_id"]) if self.rea else None
        c["estimate"] = self.estimate(c)
        return c

    def list(self) -> list[dict[str, Any]]:
        rows = self.store.rows("SELECT * FROM campaigns ORDER BY updated_at DESC")
        for c in rows:
            n = self.store.rows("SELECT COUNT(*) AS n, SUM(stage='done') AS d FROM campaign_systems WHERE campaign_id=?",
                                (c["id"],))[0]
            c["system_count"], c["done_count"] = n["n"] or 0, n["d"] or 0
        return rows

    def _project_brief(self, pid: str | None) -> dict[str, Any] | None:
        if not pid:
            return None
        r = self.store.rows("SELECT id, name, status, error, created_at, updated_at FROM projects WHERE id=?", (pid,))
        return r[0] if r else None

    def estimate(self, c: dict[str, Any]) -> dict[str, Any]:
        """Hours spent and a rough estimate of what is left (SPEC §6i Time), from the stages done so far."""
        inv_h, build_h = [], []
        for s in c["systems"]:
            inv = s.get("investigation")
            if inv and inv["status"] == "done":
                inv_h.append((inv["updated_at"] - inv["created_at"]) / 3600)
            b = s.get("build")
            if b and b["status"] == "done" and b["started_at"] and b["finished_at"]:
                build_h.append((b["finished_at"] - b["started_at"]) / 3600)
        avg_inv = sum(inv_h) / len(inv_h) if inv_h else DEFAULT_HOURS["investigation"]
        avg_build = sum(build_h) / len(build_h) if build_h else DEFAULT_HOURS["build"]
        live = [s for s in c["systems"] if s["stage"] not in ("skipped",)]
        to_investigate = sum(1 for s in live if s["stage"] in ("proposed", "waiting", "investigating"))
        to_build = sum(1 for s in live if s["stage"] != "done")
        # the lanes overlap: about the investigations left, plus the builds that can't overlap one
        left = to_investigate * avg_inv + (avg_build if to_build else 0) + (avg_build if live and c["status"] != "done" else 0)
        if to_build > to_investigate + 1:
            left += (to_build - to_investigate - 1) * avg_build
        spent = ((c["updated_at"] if c["status"] in ("done", "cancelled") else time.time()) - c["approved_at"]) / 3600 \
            if c.get("approved_at") else 0.0
        return {"left_hours": round(left, 1), "spent_hours": round(spent, 1), "measured": bool(inv_h or build_h)}

    # ------------------------------------------------------------ user actions
    def create(self, name: str, goal: str, target_id: str, leave_out: str = "") -> dict[str, Any]:
        target = self.rea.target(target_id) if (self.rea and target_id) else None
        if not target:
            raise CampaignError("A campaign needs an authorized target (add it on the Reverse engineering page).")
        name = " ".join((name or "").split())[:100] or f"Campaign: {target['name']}"
        goal = " ".join((goal or "").split())[:1000]
        if len(goal) < 5:
            raise CampaignError("Say what the campaign should end in, e.g. 'my own monster-catching RPG engine'.")
        leave_out = " ".join((leave_out or "").split())[:500]
        cid = new_id("cmp")
        now = time.time()
        self.store.run("INSERT INTO campaigns (id, name, goal, target_id, status, leave_out, created_at, updated_at) "
                       "VALUES (?,?,?,?,?,?,?,?)", (cid, name, goal, target_id, "surveying", leave_out, now, now))
        survey_goal = (f"Survey for the rebuild campaign '{name}': map the program's systems (the main loop, the "
                       f"subsystems and how they depend on each other) so they can be rebuilt one by one into: {goal}."
                       + (f" Leave out: {leave_out}." if leave_out else ""))
        sp = self.projects.create(f"Survey: {name}"[:120], survey_goal, lane="rea", target_id=target_id,
                                  internal={"purpose": "survey", "campaign_id": cid})
        self.store.run("UPDATE campaigns SET survey_project_id=? WHERE id=?", (sp["id"], cid))
        self.store.add_link("rea_target", target_id, "campaign", cid, "campaign_of")
        self.store.add_link("campaign", cid, "project", sp["id"], "survey")
        return self.get(cid)

    def set_systems(self, cid: str, systems: list[dict[str, Any]]) -> dict[str, Any]:
        """Reorder, merge, split, drop or add systems: the whole list, before the campaign is approved."""
        c = self._require(cid, ("awaiting_approval",))
        clean = validate_systems(systems)
        now = time.time()
        stmts: list[tuple[str, tuple]] = [("DELETE FROM campaign_systems WHERE campaign_id=?", (cid,))]
        for i, s in enumerate(clean):
            stmts.append(("INSERT INTO campaign_systems (id, campaign_id, idx, name, slug, scope, depends_on, size, stage, "
                          "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (new_id("cs"), cid, i, s["name"], s["slug"], s["scope"], json.dumps(s["depends_on"]),
                           s["size"], "proposed", now)))
        self.store.transaction(stmts)
        self._touch(c["id"])
        return self.get(cid)

    def approve(self, cid: str, mode: str = "review", allowed_tools: list[str] | None = None) -> dict[str, Any]:
        """Start the campaign: makes the engine project; the scheduler starts system 1's investigation."""
        c = self._require(cid, ("awaiting_approval",))
        if not c["systems"]:
            raise CampaignError("There are no systems to rebuild.")
        if mode not in MODES:
            raise CampaignError(f"Unknown mode '{mode}'.")
        allowed = sorted(set(allowed_tools if allowed_tools is not None else ["rea_run"]))
        unknown = set(allowed) - set(CAMPAIGN_TOOLS)
        if unknown:
            raise CampaignError(f"Not a campaign approval: {', '.join(sorted(unknown))}.")
        if "rea_run" not in allowed:
            raise CampaignError("The investigations can't do anything without rea_run.")
        engine = self.projects.create(f"Engine: {c['name']}"[:120],
                                      f"The engine of the rebuild campaign '{c['name']}': {c['goal']}. One system at a "
                                      "time, from specs only.",
                                      internal={"purpose": "build", "campaign_id": cid, "app_type": "python_tk",
                                                "status": "waiting"})
        self.store.run("UPDATE projects SET allowed_tools=? WHERE id=?",
                       (json.dumps([t for t in allowed if t == "run_python"]), engine["id"]))
        ws = self.projects._workspace(engine)
        ws.mkdir(parents=True, exist_ok=True)
        (ws / RUN_TESTS).write_text(RUN_TESTS_PY, encoding="utf-8")
        (ws / "tests").mkdir(exist_ok=True)
        self.projects.agent.artifacts.register(engine["conversation_id"], ws / RUN_TESTS, None, engine["id"])
        now = time.time()
        self.store.run("UPDATE campaigns SET status='running', mode=?, allowed_tools=?, engine_project_id=?, approved_at=?, "
                       "error='', updated_at=? WHERE id=?", (mode, json.dumps(allowed), engine["id"], now, now, cid))
        self.store.run("UPDATE campaign_systems SET stage='waiting', updated_at=? WHERE campaign_id=?", (now, cid))
        self.store.add_link("campaign", cid, "project", engine["id"], "engine")
        self.store.add_message(engine["conversation_id"], "assistant",
                               f"**The engine of the campaign {c['name']}.** Systems are added here one at a time, each "
                               "from its own spec in spec/<system>/SPEC.md; every test so far must keep passing.",
                               {"project_id": engine["id"], "model": "ALIAS"})
        return self.get(cid)

    def approve_spec(self, cid: str, idx: int) -> dict[str, Any]:
        """Review mode: the user OKs a finished spec, so its build may start."""
        c = self._require(cid, ACTIVE_CAMPAIGN + ("paused",))
        s = self._system(c, idx)
        if s["stage"] != "spec_ready":
            raise CampaignError(f"'{s['name']}' has no spec waiting for review.")
        self.store.run("UPDATE campaign_systems SET spec_approved=1, updated_at=? WHERE id=?", (time.time(), s["id"]))
        return self.get(cid)

    def pause(self, cid: str) -> dict[str, Any]:
        c = self._require(cid, ACTIVE_CAMPAIGN + ("surveying",))
        for pid in self._project_ids(c):
            row = self.store.rows("SELECT status FROM projects WHERE id=?", (pid,))
            if row and row[0]["status"] in ("running", "planning"):
                self.projects._set_status(pid, "paused", "")
        self._set(cid, "paused", "")
        return self.get(cid)

    def resume(self, cid: str) -> dict[str, Any]:
        c = self._require(cid, ("paused", "needs_review"))
        for pid in self._project_ids(c):
            p = self.store.rows("SELECT status, allowed_tools FROM projects WHERE id=?", (pid,))
            if p and p[0]["status"] == "paused":
                steps = self.store.rows("SELECT status FROM project_steps WHERE project_id=?", (pid,))
                self.projects._set_status(pid, "running" if steps else "planning", "")
        self._set(cid, "surveying" if not c["approved_at"] else "running", "")
        return self.get(cid)

    def cancel(self, cid: str) -> dict[str, Any]:
        c = self._require(cid, ACTIVE_CAMPAIGN + ("surveying", "paused", "awaiting_approval"))
        for pid in self._project_ids(c):
            row = self.store.rows("SELECT status FROM projects WHERE id=?", (pid,))
            if row and row[0]["status"] not in ("done", "cancelled", "failed"):
                self.projects._set_status(pid, "cancelled", "The campaign was cancelled.")
        self._set(cid, "cancelled", "")
        return self.get(cid)

    def skip(self, cid: str, idx: int, cascade: bool = False) -> dict[str, Any]:
        """Skip a system that isn't built yet; the systems that need it are skipped too (with cascade)."""
        c = self._require(cid, ACTIVE_CAMPAIGN + ("paused",))
        s = self._system(c, idx)
        if s["stage"] in ("done", "skipped"):
            raise CampaignError(f"'{s['name']}' is already {s['stage']}.")
        dependents = [d for d in self._dependents(c["systems"], s["slug"]) if d["stage"] != "skipped"]
        if dependents and not cascade:
            raise CampaignError(f"Later systems need '{s['name']}': " + ", ".join(d["name"] for d in dependents) +
                                ". Skip them too, or keep it.")
        built = [d for d in dependents if d["stage"] == "done"]
        if built:
            raise CampaignError("Already built on it: " + ", ".join(d["name"] for d in built) + ".")
        for x in [s] + dependents:
            self._skip_one(c, x, "skipped by you" if x is s else f"skipped: it needs {s['name']}")
        return self.get(cid)

    # ------------------------------------------------------------ the scheduler (worker side)
    def tick(self) -> bool:
        """Move every campaign one notch. True when something changed (created, approved or added work)."""
        if not self._lock.acquire(blocking=False):
            return False                         # the other lane is scheduling right now
        try:
            changed = False
            for c in self.store.rows("SELECT id FROM campaigns WHERE status IN ('surveying','running','needs_review')"):
                try:
                    changed = self._tick(c["id"]) or changed
                except Exception:                # one broken campaign must not stop the worker
                    log.exception("campaign %s tick failed", c["id"])
            return changed
        finally:
            self._lock.release()

    def _tick(self, cid: str) -> bool:
        c = self.get(cid)
        if c["status"] == "surveying" or (c["status"] == "needs_review" and not c["approved_at"]):
            return self._tick_survey(c)
        engine = self.projects.get(c["engine_project_id"]) if c["engine_project_id"] else None
        if not engine:
            self._set(cid, "needs_review", "The engine project is gone.")
            return False
        changed = self._derive(c, engine)
        c = self.get(cid)
        systems = c["systems"]
        failed = next((s for s in systems if s["stage"] == "failed"), None)
        if failed:
            msg = f"Stopped at system {failed['idx'] + 1} ({failed['name']}): {failed['error']}"
            if c["status"] != "needs_review" or c["error"] != msg:
                self._set(cid, "needs_review", msg)
                self.store.add_message(engine["conversation_id"], "assistant", f"**Campaign paused.** {msg}\n\nFix it on "
                                       "the stage's own page (retry or edit), or skip the system on the campaign page.",
                                       {"project_id": engine["id"], "model": "ALIAS"})
            return changed
        if c["status"] == "needs_review":
            self._set(cid, "running", "")
            changed = True
        live = [s for s in systems if s["stage"] != "skipped"]
        if not live:
            msg = "Every system is skipped: add systems in a new campaign, or cancel this one."
            if c["error"] != msg:
                self._set(cid, "needs_review", msg)
            return changed

        # investigations: plans are approved with the campaign's approvals
        for s in live:
            inv = s["investigation"]
            if s["stage"] == "investigating" and inv and inv["status"] == "awaiting_approval":
                self.projects.approve(inv["id"], ["rea_run"])
                changed = True
        # the next investigation: needs only the specs of the systems before it (the lanes overlap)
        if not any(s["stage"] == "investigating" for s in live):
            nxt = next((s for s in live if s["stage"] == "waiting"), None)
            if nxt and all(s["stage"] in ("spec_ready", "building", "done") for s in live if s["idx"] < nxt["idx"]):
                self._start_investigation(c, nxt)
                changed = True
        # the next build: one at a time, in order, after every system before it is built
        if not any(s["stage"] == "building" for s in live):
            nxt = next((s for s in live if s["stage"] == "spec_ready"), None)
            if nxt and all(s["stage"] == "done" for s in live if s["idx"] < nxt["idx"]) and \
                    (c["mode"] == "unattended" or nxt["spec_approved"]):
                self._start_build(c, nxt, engine)
                changed = True
        # unattended: a build's spec questions go to REA by themselves
        if c["mode"] == "unattended":
            for g in self.projects.gaps(engine["id"]):
                if g["build"] and g["build"]["id"] == engine["id"] and g["status"] == "open" and g["can_ask"] \
                        and not g["error"]:
                    try:
                        self.projects.ask_gap(engine["id"], g["n"])
                        changed = True
                    except ValueError as exc:
                        log.warning("campaign %s: couldn't ask REA: %s", cid, exc)
        # final assembly, then done
        if live and all(s["stage"] == "done" for s in live):
            if not c["assembly_step_id"]:
                self._start_assembly(c, engine)
                changed = True
            else:
                engine = self.projects.get(engine["id"])
                if engine["status"] == "done":
                    self._set(cid, "done", "")
                    changed = True
                elif engine["status"] in ("needs_review", "failed"):
                    self._set(cid, "needs_review", "The final assembly stopped: " + (engine["error"] or engine["status"]))
        return changed

    def _tick_survey(self, c: dict[str, Any]) -> bool:
        sp = self.projects.get(c["survey_project_id"]) if c["survey_project_id"] else None
        if not sp:
            self._set(c["id"], "needs_review", "The survey investigation is gone.")
            return False
        if sp["status"] == "awaiting_approval":        # starting the campaign approved the survey
            self.projects.approve(sp["id"], ["rea_run"])
            if c["status"] != "surveying":
                self._set(c["id"], "surveying", "")
            return True
        if sp["status"] in ("needs_review", "failed", "cancelled"):
            msg = f"The survey stopped: {sp['error'] or sp['status']}"
            if c["status"] != "needs_review" or c["error"] != msg:
                self._set(c["id"], "needs_review", msg)
            return False
        if sp["status"] != "done":
            if c["status"] == "needs_review":
                self._set(c["id"], "surveying", "")
            return False
        path = self.projects._workspace(sp) / SYSTEMS_FILE
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        problems = check_systems(text, self.projects._workspace(sp)) if text else ["SYSTEMS.md is missing"]
        if problems:
            self._set(c["id"], "needs_review", "The survey's SYSTEMS.md doesn't pass: " + "; ".join(problems[:3]))
            return False
        found = parse_systems(text)
        drop = {slugify(x) for x in re.split(r",|\band\b|;", c["leave_out"]) if slugify(x)}
        kept = [s for s in found if s["slug"] not in drop]
        dropped = {s["slug"] for s in found} - {s["slug"] for s in kept}
        for s in kept:              # a system that needed a left-out one keeps the rest of its needs
            s["depends_on"] = [d for d in s["depends_on"] if d not in dropped]
        now = time.time()
        self.store.transaction([("DELETE FROM campaign_systems WHERE campaign_id=?", (c["id"],))] + [
            ("INSERT INTO campaign_systems (id, campaign_id, idx, name, slug, scope, depends_on, size, stage, updated_at) "
             "VALUES (?,?,?,?,?,?,?,?,?,?)", (new_id("cs"), c["id"], i, s["name"], s["slug"], s["scope"],
                                             json.dumps(s["depends_on"]), s["size"], "proposed", now))
            for i, s in enumerate(kept[:MAX_CAMPAIGN_SYSTEMS])])
        self._set(c["id"], "awaiting_approval", "")
        return True

    def _derive(self, c: dict[str, Any], engine: dict[str, Any]) -> bool:
        """Each system's stage from its projects (so a restart loses nothing)."""
        changed = False
        for s in c["systems"]:
            stage, error = self._stage(c, s, engine)
            if stage != s["stage"] or error != s["error"]:
                self.store.run("UPDATE campaign_systems SET stage=?, error=?, updated_at=? WHERE id=?",
                               (stage, error, time.time(), s["id"]))
                changed = changed or stage != s["stage"]
        return changed

    def _stage(self, c: dict[str, Any], s: dict[str, Any], engine: dict[str, Any]) -> tuple[str, str]:
        if s["stage"] in ("skipped", "proposed"):
            return s["stage"], s["error"]
        if s["build_step_id"]:
            b = s["build"]
            if not b:
                return "failed", "Its build step is gone from the engine."
            if b["status"] == "done":
                return "done", ""
            if b["status"] == "failed":
                return "failed", f"The build failed: {b['error']}"
            if engine["status"] in ("needs_review", "failed"):
                return "failed", f"The build stopped: {engine['error'] or engine['status']}"
            return "building", ""
        inv = s["investigation"]
        if not inv:
            return "waiting", ""
        if inv["status"] in ("needs_review", "failed", "cancelled"):
            return "failed", f"The investigation stopped: {inv['error'] or inv['status']}"
        if inv["status"] != "done":
            return "investigating", ""
        spec = self.projects.spec_status(self.projects.get(inv["id"]))
        if not spec.get("ok"):
            return "failed", "Its SPEC.md doesn't pass: " + "; ".join(spec.get("problems", [])[:3])
        return "spec_ready", ""

    def _start_investigation(self, c: dict[str, Any], s: dict[str, Any]) -> None:
        names = {x["slug"]: x["name"] for x in c["systems"]}
        needs = ", ".join(names.get(d, d) for d in s["depends_on"]) or "none"
        goal = (f"System {s['idx'] + 1} of the rebuild campaign '{c['name']}' ({c['goal']}): {s['name']}. "
                f"{s['scope']} Needs: {needs}. Find what a separate build needs to rebuild it: its data layouts, its "
                "logic and the numbers that matter, with real examples.")
        p = self.projects.create(f"{c['name']}: {s['name']}"[:120], goal, lane="rea", target_id=c["target_id"],
                                 purpose="rebuild", systems=s["name"], internal={"campaign_id": c["id"]})
        self.store.run("UPDATE campaign_systems SET investigation_project_id=?, stage='investigating', error='', "
                       "updated_at=? WHERE id=?", (p["id"], time.time(), s["id"]))
        self.store.add_link("campaign", c["id"], "project", p["id"], "investigates_system")
        log.info("campaign %s: investigating %s (%s)", c["id"], s["name"], p["id"])

    def _start_build(self, c: dict[str, Any], s: dict[str, Any], engine: dict[str, Any]) -> None:
        inv = self.projects.get(s["investigation_project_id"])
        ws = self.projects._workspace(engine)
        copy = ws / "spec" / s["slug"] / SPEC_FILE
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.projects._workspace(inv) / SPEC_FILE, copy)
        self.projects.agent.artifacts.register(engine["conversation_id"], copy, None, engine["id"])
        idx = len(self.projects.steps(engine["id"]))
        sid = new_id("s")
        earlier = [x["name"] for x in c["systems"] if x["idx"] < s["idx"] and x["stage"] == "done"]
        instructions = (
            f"Add the system '{s['name']}' ({s['scope']}) to the engine. Its spec is spec/{s['slug']}/SPEC.md: read it "
            f"with read_file; it is your only source for this system. Read {INTERFACES_FILE} first"
            + (f" (built so far: {', '.join(earlier)})" if earlier else " (create it: this is the first system)") +
            f". Then: 1) write tests/test_{s['slug']}.py from the spec's acceptance examples; 2) write the system in "
            f"engine/{s['slug']}/; 3) add a '## {s['name']}' section to {INTERFACES_FILE} with its public functions and "
            f"data types; 4) run ALL tests with run_python, path {RUN_TESTS}, and fix what fails, earlier systems included.")
        self.store.run("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, blocked_by) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (sid, engine["id"], idx, f"Build {s['name']}", instructions,
                        json.dumps([f"tests/test_{s['slug']}.py", INTERFACES_FILE]), "build", "[]"))
        # the gap loop asks the investigation of the system being built
        self.store.run("UPDATE projects SET source_project_id=?, systems=? WHERE id=?",
                       (inv["id"], s["name"], engine["id"]))
        self.store.run("UPDATE campaign_systems SET build_step_id=?, stage='building', updated_at=? WHERE id=?",
                       (sid, time.time(), s["id"]))
        self.store.add_link("project", engine["id"], "project", inv["id"], "built_from")
        self.store.add_message(engine["conversation_id"], "assistant",
                               f"**Next system: {s['name']}.** Its spec is in `spec/{s['slug']}/SPEC.md` (from the "
                               f"investigation *{inv['name']}*).", {"project_id": engine["id"], "model": "ALIAS"})
        if engine["status"] in ("waiting", "done"):
            self.projects._set_status(engine["id"], "running", "")
        log.info("campaign %s: building %s", c["id"], s["name"])

    def _start_assembly(self, c: dict[str, Any], engine: dict[str, Any]) -> None:
        idx = len(self.projects.steps(engine["id"]))
        sid = new_id("s")
        built = ", ".join(s["name"] for s in c["systems"] if s["stage"] == "done")
        instructions = (
            f"Assemble the engine into a runnable app from its systems ({built}), using them through {INTERFACES_FILE}. "
            "Write app.py: the main loop and switching between the app's states (e.g. overworld, battle, menus). "
            "`python app.py --smoke` must build the window and exit with code 0 within a few seconds without waiting "
            "for the user. Make up a small SAMPLE CONTENT PACK in content/ (e.g. two maps and three creatures) so it has "
            "something to show: invent it, never take it from the original program. Write tests/test_integration.py: a "
            "scripted session that goes through several systems. Write HOW_TO_RUN.md (start, tests) and CONTENT.md: the "
            "formats the user's own content must follow, from the specs. Run ALL tests with run_python "
            f"({RUN_TESTS}) and fix what fails.")
        self.store.run("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, blocked_by) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (sid, engine["id"], idx, "Assemble the app", instructions,
                        json.dumps(["app.py", "tests/test_integration.py", "HOW_TO_RUN.md", "CONTENT.md"]), "build", "[]"))
        self.store.run("UPDATE campaigns SET assembly_step_id=?, updated_at=? WHERE id=?", (sid, time.time(), c["id"]))
        self.store.add_message(engine["conversation_id"], "assistant", "**Every system is built.** Last step: assemble "
                               "them into a runnable app with a made-up sample content pack.",
                               {"project_id": engine["id"], "model": "ALIAS"})
        if engine["status"] in ("waiting", "done"):
            self.projects._set_status(engine["id"], "running", "")

    def _skip_one(self, c: dict[str, Any], s: dict[str, Any], why: str) -> None:
        inv = s["investigation"]
        if inv and inv["status"] not in ("done", "cancelled", "failed"):
            self.projects._set_status(inv["id"], "cancelled", "Its campaign system was skipped.")
        engine = self.projects.get(c["engine_project_id"]) if c["engine_project_id"] else None
        if engine and s["build_step_id"]:
            step = next((x for x in engine["steps"] if x["id"] == s["build_step_id"]), None)
            if step and step["status"] != "done":
                self.store.run("DELETE FROM project_steps WHERE id=?", (step["id"],))
                ws = self.projects._workspace(engine)
                aside = ws / "skipped" / s["slug"]
                for rel in (f"engine/{s['slug']}", f"tests/test_{s['slug']}.py", f"spec/{s['slug']}"):
                    src = ws / rel
                    if src.exists():                 # kept, but out of the way of later tests
                        aside.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src), str(aside / Path(rel).name))
                if engine["status"] in ("needs_review", "running", "failed"):
                    self.projects._set_status(engine["id"], "waiting", "")
        self.store.run("UPDATE campaign_systems SET stage='skipped', error=?, updated_at=? WHERE id=?",
                       (why, time.time(), s["id"]))

    # ------------------------------------------------------------ internals
    @staticmethod
    def _dependents(systems: list[dict[str, Any]], slug: str) -> list[dict[str, Any]]:
        """Later systems that need ``slug``, directly or through another."""
        out, need = [], {slug}
        for s in systems:
            if set(s["depends_on"]) & need:
                out.append(s)
                need.add(s["slug"])
        return out

    def _project_ids(self, c: dict[str, Any]) -> list[str]:
        ids = [c["survey_project_id"], c["engine_project_id"]] + [s["investigation_project_id"] for s in c["systems"]]
        ids += [r["id"] for r in self.store.rows("SELECT id FROM projects WHERE campaign_id=? AND purpose='gap'", (c["id"],))]
        return [i for i in ids if i]

    def _system(self, c: dict[str, Any], idx: int) -> dict[str, Any]:
        s = next((s for s in c["systems"] if s["idx"] == idx), None)
        if not s:
            raise CampaignError(f"This campaign has no system {idx + 1}.")
        return s

    def _require(self, cid: str, statuses: tuple[str, ...]) -> dict[str, Any]:
        c = self.get(cid)
        if not c:
            raise KeyError(cid)
        if c["status"] not in statuses:
            raise CampaignError(f"Not possible while the campaign is '{c['status'].replace('_', ' ')}'.")
        return c

    def _set(self, cid: str, status: str, error: str) -> None:
        self.store.run("UPDATE campaigns SET status=?, error=?, updated_at=? WHERE id=?", (status, error, time.time(), cid))

    def _touch(self, cid: str) -> None:
        self.store.run("UPDATE campaigns SET updated_at=? WHERE id=?", (time.time(), cid))
