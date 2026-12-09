"""Projects: planned multi-step work run by the background worker.

Lifecycle::

    planning -> awaiting_approval -> running -> done
     |   ^           ^   (you edit/approve)  |-> needs_review (a step failed every attempt)
     v   | answers   |                       |-> waiting (only steps for you are left) -> running
    clarifying       |                       |-> paused / cancelled (by you)
                     +---- replan ------------+

Wayfinder (SPEC §6e.6): the planner may ask up to three questions once, before the first plan;
you answer in the project chat. Steps have a kind (research, prototype, decision, build, or task
for you) and ``blocked_by`` edges to earlier steps. The worker runs the *frontier*: the first
pending step whose blockers are done. Every finished step's outcome becomes part of the
*decisions so far*, which each later step sees.

* Each project owns one conversation (its activity log and follow-up chat) and
  one workspace folder; every file a step makes is an artifact of the project.
* Each step runs with a *fresh* context: goal, plan, earlier step summaries,
  the file list and the step's instructions, never the whole chat history.
* A step is done only when the verifier gate passes: the agent finished without
  error, every expected output exists and none of the step's files failed
  verification. Otherwise it is retried with the failure fed back.
* Completed steps are never re-run, so killing the worker loses at most the
  step that was in progress, which is then restarted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from alias import approvals
from alias.agent import Agent, parse_json_object
from alias.campaigns import (ENGINE_RULES, RUN_TESTS, SURVEY_PLAN_RULES, SYSTEMS_FILE, SYSTEMS_RULES, campaign_context,
                             campaign_of, check_systems, connection_problems, engine_finished_building, failing_tests,
                             is_engine, spec_pairs, system_of)
from alias.artifacts import PathError, safe_join
from alias.config import Settings
from alias.db import Store, new_id
from alias.llm import ModelClient, ModelError
from alias.config import console_python
from alias.rea import (ADDENDUM_FILE, ADDENDUM_RULES, EVIDENCE_DIR, GBA_LOAD, RAW_IMAGE_RULES, SPEC_FILE, ReaError,
                       addendum_answered, check_addendum, check_quoted_bytes, check_report, check_spec, merge_addendum,
                       digest, extracted_images, gba_header, raw_load_options, read_ledger)

log = logging.getLogger("alias.projects")

ACTIVE = ("planning", "running")
# waiting: only steps for you (kind 'task') are left to do right now. clarifying: the planner asked questions.
EDITABLE = ("awaiting_approval", "paused", "needs_review", "waiting")
MAX_STEPS = 8
MAX_QUESTIONS = 3
KINDS = ("research", "prototype", "decision", "task", "build")

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {"type": "array", "maxItems": MAX_QUESTIONS, "items": {"type": "string"}},
        "steps": {"type": "array", "maxItems": MAX_STEPS, "items": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)},
                           "instructions": {"type": "string"},
                           "outputs": {"type": "array", "items": {"type": "string"}},
                           "blocked_by": {"type": "array", "items": {"type": "integer"}}},
            "required": ["title", "kind", "instructions", "outputs", "blocked_by"]}}},
    "required": ["questions", "steps"],
}

PLANNER_PROMPT = """You are the planner of ALIAS, a local assistant that does work with tools.
Turn the user's project goal into a short plan of 1 to {max_steps} concrete steps that an AI agent with these tools can carry out one at a time:
{tools}

Each step has a kind:
- research: find something out (notes, files, the web if a tool allows it) and report it.
- prototype: build the smallest thing that shows whether an approach works.
- decision: choose between options using what earlier steps found.
- build: make the real thing.
- task: something only the user can do (buy a part, plug in hardware, log in somewhere, test on a device). ALIAS waits for the user to mark it done.

Rules:
- Each step must be doable in one sitting and must produce something checkable.
- "instructions" says exactly what to do in that step (2 to 6 sentences), including file names.
- "outputs" lists the relative file paths the step must create or update (empty list if the step only reads, checks or decides; always empty for task steps).
- "blocked_by" lists the numbers (1-based) of EARLIER steps in your list that must be finished first; [] if none.
- Prefer few, solid steps. Don't add steps for things the tools cannot do; make those task steps for the user.
{questions_rule}
- Reply with JSON only: {{"questions": [], "steps": [{{"title": "...", "kind": "build", "instructions": "...", "outputs": ["..."], "blocked_by": []}}]}}"""

QUESTIONS_ALLOWED = """- If the goal leaves open something that would change the plan (scope, platform, language, where data comes from, what "done" means), you may ask first instead: reply {{"questions": ["...", "..."], "steps": []}} with at most {n} short questions. Ask only when the answer really changes the plan; otherwise "questions" is []."""
QUESTIONS_DONE = """- Don't ask questions: "questions" must be []. Where something is still unclear, make a sensible assumption and state it in the step's instructions."""

STEP_RULES = """You are carrying out ONE step of a project plan. Do only this step, using your tools.
When you are done, reply with a short summary (2 to 5 lines): what you did and which files you created or changed.
If the step cannot be done, say exactly why."""

KIND_RULES = {
    "research": "This is a research step: find out what the instructions ask, with your tools. Put the findings and where they "
                "came from in your summary (and in the output files, if any are listed). Don't build anything yet.",
    "prototype": "This is a prototype step: make the smallest working thing that shows whether the approach works, run it if "
                 "you can, and say plainly in your summary whether it worked.",
    "decision": "This is a decision step: weigh the options using the decisions so far. Start your summary with "
                "'Decision: ' and the choice, then give the reasons in 1 to 3 lines.",
    "build": "This is a build step: make what the instructions describe, and check that it works.",
}

# ---- REA investigations (SPEC §6g): projects with lane 'rea' and one authorized target
LANES = ("main", "rea")
REPORT_FILE = "REPORT.md"
INVESTIGATION_PLAN_RULES = """This project is a reverse-engineering INVESTIGATION of one program the user owns or is authorized to inspect, done with REA (static analysis only: nothing is run, attached to or debugged).
- Plan research steps that each answer one part of the question with a few REA commands (say which, e.g. inspect-managed-members, inspect-pe-imports, search, function, decompile, inspect-android-package). Each research step writes its findings to findings/<topic>.md, citing the Evidence ids (ev_...) they rest on.
- The LAST step is a build step that writes REPORT.md (outputs: ["REPORT.md"]) with the sections: Target, Question, Findings (each finding cites ev_... ids), Unknowns, Blocked.
- If an engine the target needs is NOT available (see below), don't plan steps that need it: the report states what is BLOCKED and REA's fix.
- Only use task steps for something only the user can supply (for example a second version of the program to compare).
- """ + RAW_IMAGE_RULES
INVESTIGATION_STEP_RULES = """This step is part of a reverse-engineering investigation with REA. Use rea_find_tools to find a command, rea_run to run it on the target, rea_view to read saved Evidence. Every fact you write must come from Evidence you saved, cited by its ev_... id; say "unknown" when the Evidence doesn't show it. If rea_run reports BLOCKED, write that down with REA's fix and go on; never invent results.
""" + RAW_IMAGE_RULES
REPORT_RULES = """REPORT.md must have these sections (## headings): Target (name, path, SHA-256, format), Question, Findings (each one cites the ev_... ids it rests on), Unknowns (what the Evidence doesn't show), Blocked (what REA could not do here and REA's fix, or 'Nothing was blocked.')."""

# ---- rebuild hand-off (SPEC §6h): an investigation that writes a spec, and a build project made from it
PURPOSES = ("", "understand", "rebuild", "build")
APP_TYPES = {
    "python_tk": "a Python desktop app with a Tk window. The entry point is app.py; `python app.py --smoke` must build "
                 "the window and exit with code 0 within a few seconds without waiting for the user (ALIAS uses it to "
                 "check that the app starts). Put the logic in modules separate from the window (e.g. core/*.py) so the "
                 "tests can import it without opening a window",
    "html": "a single web page: index.html with its logic in app.js (plain JavaScript, no build tools, no internet). "
            "Put the logic in functions separate from the page code. The acceptance examples become a self-test page, "
            "test.html, that runs them against app.js and shows PASS or FAIL for each",
}
MAX_SYSTEMS = 3
SPEC_DIR = "spec"
TEST_FILE = "tests/test_spec.py"
HOW_TO_RUN = "HOW_TO_RUN.md"
GAP_OPEN = ("open", "asking")            # spec questions not settled yet (SPEC §6h.4)
GAP_SETTLED = ("answered", "not_found", "dismissed")
REBUILD_PLAN_RULES = """The user wants to REBUILD something like this program: a new app of their own, written by a separate build project from a spec. Systems to cover: {systems}.
- Plan research steps that find, for each system: what it does, how its data is laid out (offsets, sizes, encodings, pointers), its logic, and the numbers that matter. Each research step writes findings/<topic>.md citing ev_... ids.
- Collect concrete data instances (bytes read with read-bytes, decoded by hand) that can serve as acceptance examples: real input and the output it means.
- ALIAS adds the steps that write SPEC.md and then REPORT.md; plan the research that feeds them."""
SPEC_RULES = """SPEC.md is the only thing a separate build project will see: it writes a NEW app from it and never sees the Evidence or any decompiled code. Use these sections (## headings):
- Scope: the systems covered and what is left out.
- Behaviour: what each system does, in plain words.
- Data formats: byte-level layouts (offsets, sizes, encodings, pointers); each layout cites the ev_... ids that show it.
- Algorithms: steps or short pseudocode in your own words, with meaningful names.
- Constants: the numbers that matter, each with its ev_... id.
- Acceptance examples: at least 3, as a list. Each gives real input (e.g. hex bytes read from the target), the expected output it decodes to, and the ev_... id it comes from. They become the build's tests.
- Unknowns: what the Evidence doesn't show.
Never paste decompiled code: a code block with Ghidra names (FUN_..., DAT_..., undefined4, uVar1) or lines copied from the decompiler output is refused. Function addresses may be mentioned in prose as references."""
BUILD_PLAN_RULES = """This project BUILDS A NEW APP from a rebuild spec, spec/SPEC.md (written by a reverse-engineering investigation). The spec is the only source: there are no tools to inspect the original program, and the app must not contain anything copied from it (code, graphics, text, music, maps). It works with the user's own data.
The app: {app}.
- Step 1 turns the spec's acceptance examples into tests: tests/test_spec.py, using unittest (standard library only), one test per example named after it. It starts with `import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))` so it can import the app's modules, and ends with `if __name__ == "__main__": unittest.main()`.
- Then build steps, one per system, each making its tests pass{run}.
- If the spec doesn't say something you need, don't invent it: ask with report_spec_gap (one precise question about the original program) and end the step; ALIAS holds it until the spec answers. Where a question can't be answered, use a clearly marked placeholder and note it in GAPS.md (what is missing and why it matters).
- The last step writes HOW_TO_RUN.md: how to start the app and run the tests."""
RUN_ALLOWED = " (run them with run_python, path tests/test_spec.py; it works only if the user allows Python for this project when approving the plan)"


class ProjectError(ValueError):
    """A request that doesn't fit the project's current state."""


class Projects:
    def __init__(self, store: Store, agent: Agent, get_settings: Callable[[], Settings],
                 client_factory: Callable[[str], ModelClient] = ModelClient, rea=None):
        self.store = store
        self.agent = agent
        self.get_settings = get_settings
        self.client_factory = client_factory
        self.rea = rea                    # alias.rea.Rea, for investigations

    # ------------------------------------------------------------ reads
    def get(self, pid: str) -> dict[str, Any] | None:
        rows = self.store.rows("SELECT * FROM projects WHERE id=?", (pid,))
        if not rows:
            return None
        p = rows[0]
        p["steps"] = self.steps(pid)
        p["questions"] = _questions(p)
        p["decisions"] = decisions(p["steps"])
        p["target"] = self.rea.target(p["target_id"]) if p.get("target_id") and self.rea else None
        return p

    def steps(self, pid: str) -> list[dict[str, Any]]:
        steps = self.store.rows("SELECT * FROM project_steps WHERE project_id=? ORDER BY idx", (pid,))
        for s in steps:
            s["outputs"] = json.loads(s["outputs"] or "[]")
            s["blocked_by"] = json.loads(s["blocked_by"] or "[]")
        return steps

    def list(self, archived: bool = False) -> list[dict[str, Any]]:
        where = "p.archived_at IS NOT NULL" if archived else "p.archived_at IS NULL"
        return self.store.rows(
            "SELECT p.*, (SELECT COUNT(*) FROM project_steps s WHERE s.project_id=p.id) AS step_count, "
            "(SELECT COUNT(*) FROM project_steps s WHERE s.project_id=p.id AND s.status='done') AS done_count "
            f"FROM projects p WHERE {where} ORDER BY p.updated_at DESC")

    # ------------------------------------------------------------ user actions
    def create(self, name: str, goal: str, lane: str = "main", target_id: str | None = None,
               method: str = "", purpose: str = "", systems: str = "", internal: dict[str, Any] | None = None
               ) -> dict[str, Any]:
        """A new project. ``internal``: set by ALIAS itself, never by a request (purpose 'gap', 'survey' or 'build',
        source_project_id, campaign_id, app_type, a starting status other than 'planning'), written in the same
        INSERT so the worker never sees the project half-made."""
        if lane not in LANES:
            raise ProjectError(f"Unknown lane '{lane}'.")
        internal = dict(internal or {})
        unknown = set(internal) - {"purpose", "source_project_id", "campaign_id", "app_type", "status"}
        if unknown:
            raise ProjectError(f"Unknown project fields: {', '.join(sorted(unknown))}.")
        purpose = (purpose or "").strip().lower()
        if purpose not in ("", "understand", "rebuild") or (purpose == "rebuild" and lane != "rea"):
            raise ProjectError(f"Unknown purpose '{purpose}'.")
        systems = " ".join((systems or "").split())[:500]
        if purpose == "rebuild" and not systems:
            raise ProjectError("Name the parts to rebuild (for example: maps and wild encounters).")
        target = None
        if lane == "rea":
            target = self.rea.target(target_id) if (self.rea and target_id) else None
            if not target:
                raise ProjectError("An investigation needs an authorized target (add it on the Reverse engineering page).")
        pid = new_id("p")
        now = time.time()
        label = "Investigation" if lane == "rea" else "Project"
        conv = self.store.create_conversation(title=f"{label}: {name}"[:120], project_id=pid)
        # An investigation can do nothing without rea_run, so it starts ticked in the approval
        # checklist; it still runs only after the user approves the plan (and may untick it).
        allowed = ["rea_run"] if target else []
        purpose = internal.get("purpose", purpose)
        self.store.run("INSERT INTO projects (id, name, goal, status, conversation_id, created_at, updated_at, lane, "
                       "target_id, method, allowed_tools, purpose, systems, source_project_id, campaign_id, app_type) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (pid, name, goal, internal.get("status", "planning"), conv["id"], now, now, lane,
                        target_id if target else None, method[:4000], json.dumps(allowed), purpose, systems,
                        internal.get("source_project_id"), internal.get("campaign_id"), internal.get("app_type", "")))
        self.store.add_link("project", pid, "conversation", conv["id"], "has_chat")
        if target:
            self.store.add_link("project", pid, "rea_target", target["id"], "investigates")
        intro = f"**New {label.lower()}: {name}**\n\n{goal}"
        if purpose == "rebuild":
            intro += f"\n\nPurpose: **rebuild something like it**. Parts to rebuild: {systems}. Ends in a rebuild spec, SPEC.md."
        if target:
            intro += f"\n\nTarget: `{target['path']}` ({target['kind']}, SHA-256 {target['sha256'][:16] or 'n/a'}...)"
        self.store.add_message(conv["id"], "user", intro)
        return self.get(pid)

    def spec_status(self, p: dict[str, Any]) -> dict[str, Any]:
        """Whether a rebuild investigation's SPEC.md exists and passes its gate (what 'Build from this' needs)."""
        if p.get("lane") != "rea" or p.get("purpose") != "rebuild":
            return {"applies": False}
        path = self._workspace(p) / SPEC_FILE
        if not path.is_file():
            return {"applies": True, "exists": False, "ok": False, "problems": ["SPEC.md hasn't been written yet."]}
        problems = check_spec(path.read_text(encoding="utf-8", errors="replace"), self._evidence_spaces(p))
        return {"applies": True, "exists": True, "ok": not problems, "problems": problems,
                "ready": not problems and p.get("status") == "done"}

    def build_from(self, source_pid: str, what: str, app_type: str = "python_tk", systems: str = "") -> dict[str, Any]:
        """'Build from this' (SPEC §6h.2): a main-lane project that writes a new app from a rebuild spec.

        Only SPEC.md crosses over (as spec/SPEC.md). The Evidence, the report and the REA tools stay behind."""
        src = self.get(source_pid)
        if not src:
            raise KeyError(source_pid)
        if src.get("lane") != "rea" or src.get("purpose") != "rebuild":
            raise ProjectError("Only a rebuild investigation can be built from.")
        if src["status"] != "done":
            raise ProjectError("The investigation isn't finished yet.")
        status = self.spec_status(src)
        if not status["ok"]:
            raise ProjectError("Its SPEC.md doesn't pass the spec check: " + "; ".join(status["problems"][:3]))
        if app_type not in APP_TYPES:
            raise ProjectError(f"Unknown app type '{app_type}'.")
        what = " ".join((what or "").split())
        if len(what) < 3:
            raise ProjectError("Say what to build.")
        systems = " ".join((systems or src.get("systems") or "").split())[:500]
        if len([s for s in re.split(r",|\band\b|;|/", systems) if s.strip()]) > MAX_SYSTEMS:
            raise ProjectError(f"Pick at most {MAX_SYSTEMS} parts per build; start another build for the rest.")
        p = self.create(f"Build: {what}"[:120], f"{what}\n\nApp type: {app_type}. Parts: {systems or 'as in the spec'}.",
                        systems=systems, internal={"purpose": "build", "source_project_id": source_pid,
                                                   "app_type": app_type, "status": "starting"})
        pid = p["id"]
        target = self._workspace(p) / SPEC_DIR / SPEC_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._workspace(src) / SPEC_FILE, target)
        self.agent.artifacts.register(p["conversation_id"], target, None, pid)
        self.store.add_link("project", pid, "project", source_pid, "built_from")
        self.store.add_message(p["conversation_id"], "assistant",
                               f"Built from the investigation **{src['name']}**. Its rebuild spec is in `spec/SPEC.md`; "
                               "that is all this project sees of the original (no Evidence, no decompiled code, no REA "
                               "tools).", {"project_id": pid, "model": "ALIAS"})
        self._set_status(pid, "planning", "")             # the spec is in place: plan now
        return self.get(pid)

    def modules_for(self, p: dict[str, Any]) -> list[str] | None:
        """The modules a project's steps may use; None = those enabled on the Modules page.

        A build project never gets REA (the clean-room wall), and gets the Python runner for itself only
        when the user allowed run_python on approving its plan."""
        if p.get("purpose") != "build":
            return None
        include = ["python_runner"] if "run_python" in json.loads(p.get("allowed_tools") or "[]") else []
        if p.get("source_project_id"):
            include.append("spec_gaps")                 # ask about the spec instead of guessing (SPEC §6h.4)
        return self.agent.registry.scoped(include=include, exclude=["rea"])

    def approval_operations(self, pid: str) -> list[dict[str, str]]:
        """The approval checklist for one project: a build project offers run_python even if the Python runner
        is off on the Modules page (it would be turned on for that project only), and never REA."""
        p = self.get(pid)
        if not p:
            raise KeyError(pid)
        registry = self.agent.registry
        if p.get("purpose") == "build":
            ops = registry.risky_operations(registry.scoped(include=["python_runner"], exclude=["rea"]))
            for op in ops:
                if op["name"] == "run_python":
                    op["warning"] = registry.manifests["python_runner"].warning
                    op["note"] = "For this project only: runs the app's tests and checks that the app starts."
            return ops
        return registry.risky_operations()

    def set_plan(self, pid: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
        """Replace the steps that are not done yet with an edited plan.

        Done steps keep their order and come first; ``blocked_by`` holds step numbers (1-based) of the
        resulting plan, so with two done steps the first edited step is number 3.
        """
        p = self._require(pid, EDITABLE)
        done_count = sum(1 for s in p["steps"] if s["status"] == "done")
        clean = []
        for n, s in enumerate(steps, start=done_count + 1):
            title = str(s.get("title", "")).strip()
            instructions = str(s.get("instructions", "")).strip()
            if not title or not instructions:
                raise ProjectError("Every step needs a title and instructions.")
            kind = str(s.get("kind") or "build").strip().lower()
            if kind not in KINDS:
                raise ProjectError(f"Step {n}: kind must be one of {', '.join(KINDS)}.")
            outputs = [str(o).strip().replace("\\", "/") for o in s.get("outputs", []) if str(o).strip()]
            for o in outputs:
                safe_join(self._workspace(p), o)     # raises PathError for paths outside the project
            try:
                blockers = sorted({int(b) for b in s.get("blocked_by") or []})
            except (TypeError, ValueError):
                raise ProjectError(f"Step {n}: 'blocked by' takes step numbers.") from None
            if any(b < 1 or b >= n for b in blockers):
                raise ProjectError(f"Step {n} can only wait for steps listed before it.")
            clean.append((title, kind, instructions, outputs, [b - 1 for b in blockers]))
        if done_count + len(clean) > MAX_STEPS * 2:
            raise ProjectError("Too many steps.")
        statements = self._renumber_done(p)
        for i, (title, kind, instructions, outputs, blockers) in enumerate(clean, start=done_count):
            statements.append(("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, "
                               "blocked_by) VALUES (?,?,?,?,?,?,?,?)",
                               (new_id("s"), pid, i, title, instructions, json.dumps(outputs), kind, json.dumps(blockers))))
        statements.append(("UPDATE projects SET updated_at=? WHERE id=?", (time.time(), pid)))
        self.store.transaction(statements)
        return self.get(pid)

    def _renumber_done(self, p: dict[str, Any]) -> list[tuple[str, tuple]]:
        """Statements that drop the unfinished steps and number the done ones 0..n-1 (a frontier can finish
        step 3 before step 2, so done steps aren't always at the front)."""
        done = [s for s in p["steps"] if s["status"] == "done"]
        new_idx = {s["idx"]: i for i, s in enumerate(done)}
        statements: list[tuple[str, tuple]] = [
            ("DELETE FROM project_steps WHERE project_id=? AND status != 'done'", (p["id"],))]
        for i, s in enumerate(done):
            blockers = sorted(new_idx[b] for b in s["blocked_by"] if b in new_idx)
            statements.append(("UPDATE project_steps SET idx=?, blocked_by=? WHERE id=?", (i, json.dumps(blockers), s["id"])))
        return statements

    def approve(self, pid: str, allowed_tools: list[str] | None = None) -> dict[str, Any]:
        """Start (or resume) the plan. ``allowed_tools``: risky operations steps may use unattended."""
        p = self._require(pid, EDITABLE)
        if not any(s["status"] != "done" for s in p["steps"]):
            raise ProjectError("There are no steps left to run.")
        if allowed_tools is not None:
            risky = {o["name"] for o in self.agent.registry.risky_operations(list(self.agent.registry.manifests))}
            unknown = sorted(set(allowed_tools) - risky)
            if unknown:
                raise ProjectError(f"Not an operation that needs approval: {', '.join(unknown)}.")
            self.store.run("UPDATE projects SET allowed_tools=? WHERE id=?", (json.dumps(sorted(set(allowed_tools))), pid))
        self._set_status(pid, "running", "")
        return self.get(pid)

    def pause(self, pid: str) -> dict[str, Any]:
        self._require(pid, ("running", "planning"))
        self._set_status(pid, "paused", "")
        return self.get(pid)

    def cancel(self, pid: str) -> dict[str, Any]:
        self._require(pid, ACTIVE + EDITABLE + ("clarifying",))
        self._set_status(pid, "cancelled", "")
        return self.get(pid)

    def replan(self, pid: str) -> dict[str, Any]:
        p = self._require(pid, EDITABLE + ("failed",))
        self.store.transaction(self._renumber_done(p))
        self._set_status(pid, "planning", "")
        return self.get(pid)

    def answer(self, pid: str, text: str) -> dict[str, Any]:
        """The user's answers to the planner's questions (or "" to skip them): plan now."""
        p = self._require(pid, ("clarifying",))
        q = p["questions"] or {"asked": []}
        q["answers"] = text.strip()
        self.store.run("UPDATE projects SET questions=? WHERE id=?", (json.dumps(q), pid))
        self._set_status(pid, "planning", "")
        return self.get(pid)

    def answer_in_chat(self, pid: str, text: str) -> Iterator[tuple[str, dict[str, Any]]]:
        """A message typed in the project chat while the planner waits for answers (same events as Agent.run)."""
        p = self._require(pid, ("clarifying",))
        cid = p["conversation_id"]
        yield "user_saved", {"message": self.store.add_message(cid, "user", text)}
        self.answer(pid, text)
        reply = self.store.add_message(cid, "assistant", "Thanks. Planning with your answers now; the plan will appear "
                                       "here and on the Projects page.", {"project_id": pid, "model": "ALIAS"})
        yield "done", {"message": reply, "context": self.agent.context_meter(cid)}

    def complete_task(self, pid: str, sid: str, note: str = "") -> dict[str, Any]:
        """Mark a step of kind 'task' (work for the user) done."""
        p = self._require(pid, ("running", "waiting", "paused", "needs_review"))
        step = next((s for s in p["steps"] if s["id"] == sid), None)
        if not step or step["kind"] != "task" or step["status"] == "done":
            raise ProjectError("Only an unfinished step for you (kind 'task') can be marked done here.")
        summary = note.strip() or "Done by the user."
        self.store.run("UPDATE project_steps SET status='done', summary=?, error='', finished_at=? WHERE id=?",
                       (summary[:4000], time.time(), sid))
        self.store.add_message(p["conversation_id"], "assistant",
                               f"**Step {step['idx'] + 1}: {step['title']} - done by you**" +
                               (f"\n\n{note.strip()}" if note.strip() else ""), {"project_id": pid, "step_id": sid})
        if p["status"] == "waiting" and not self._open_gaps(pid):
            self._set_status(pid, "running", "")
            self._advance(pid)
        else:
            self._touch(pid)
        return self.get(pid)

    # ------------------------------------------------------------ spec questions (SPEC §6h.4, the gap loop)
    def gaps(self, pid: str) -> list[dict[str, Any]]:
        """Spec questions for a project: a build's own, those asked of an investigation's spec, or the one a gap
        investigation answers. Each with its gap investigation (id, name, status)."""
        rows = self.store.rows("SELECT * FROM spec_gaps WHERE (build_project_id=? OR source_project_id=? OR "
                               "gap_project_id=?) AND status!='over_limit' ORDER BY created_at", (pid, pid, pid))
        for g in rows:
            gp = self.store.rows("SELECT id, name, status FROM projects WHERE id=?", (g["gap_project_id"],)) \
                if g["gap_project_id"] else []
            g["gap_project"] = gp[0] if gp else None
            b = self.store.rows("SELECT id, name FROM projects WHERE id=?", (g["build_project_id"],))
            g["build"] = b[0] if b else None
            g["can_ask"] = g["status"] == "open" or g["status"] == "not_found" or (
                g["status"] == "asking" and (not gp or gp[0]["status"] in ("cancelled", "failed", "needs_review")))
            g["can_dismiss"] = g["status"] in GAP_OPEN
        return rows

    def ask_gap(self, pid: str, n: int) -> dict[str, Any]:
        """'Ask REA': a small investigation on the original target that answers one spec question.

        It reuses the target's open REA session (sessions are kept per target), writes ADDENDUM.md, and when that
        passes its gate the answer is appended to the investigation's SPEC.md and the build carries on."""
        build, gap = self._gap(pid, n)
        if not next((g for g in self.gaps(pid) if g["id"] == gap["id"]), {}).get("can_ask"):
            raise ProjectError(f"Spec question {n} is {gap['status']}; it can't be asked now.")
        src = self.get(build["source_project_id"]) if build.get("source_project_id") else None
        if not src or src.get("lane") != "rea":
            raise ProjectError("The investigation this build came from is gone, so REA can't be asked.")
        if not self.rea or not src.get("target_id") or not self.rea.target(src["target_id"]):
            raise ProjectError("The investigation's target is no longer on the Reverse engineering page.")
        goal = f"Answer a question the build '{build['name']}' has about the rebuild spec:\n\n{gap['question']}"
        if gap["needed_for"]:
            goal += f"\n\nNeeded for: {gap['needed_for']}"
        g = self.create(f"Spec question {n}: {gap['question']}"[:120], goal, lane="rea", target_id=src["target_id"],
                        internal={"purpose": "gap", "source_project_id": src["id"], "status": "starting",
                                  "campaign_id": build.get("campaign_id")})
        gid = g["id"]
        self.store.run("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, blocked_by) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (new_id("s"), gid, 0, f"Answer spec question {n}",
                        "Find the answer with REA (read-bytes, xrefs, decompile, ...), saving Evidence, then write "
                        "ADDENDUM.md following the addendum rules.", json.dumps([ADDENDUM_FILE]), "research", "[]"))
        self.store.add_link("project", gid, "project", build["id"], "answers")
        self.store.add_link("project", gid, "project", src["id"], "amends_spec")
        self.store.run("UPDATE spec_gaps SET status='asking', gap_project_id=?, error='', updated_at=? WHERE id=?",
                       (gid, time.time(), gap["id"]))
        self._set_status(gid, "running", "")         # pressing Ask REA is the approval (rea_run is ticked)
        self.store.add_message(build["conversation_id"], "assistant",
                               f"**Asked REA spec question {n}.** The investigation *{g['name']}* is looking; when its "
                               "answer passes the check it is added to spec/SPEC.md and this build carries on.",
                               {"project_id": pid, "model": "ALIAS"})
        return self.get(pid)

    def dismiss_gap(self, pid: str, n: int) -> dict[str, Any]:
        """Go on without an answer: the builder uses a marked placeholder and notes it in GAPS.md."""
        build, gap = self._gap(pid, n)
        if gap["status"] not in GAP_OPEN:
            raise ProjectError(f"Spec question {n} is already {gap['status'].replace('_', ' ')}.")
        if gap["gap_project_id"]:
            gp = self.store.rows("SELECT status FROM projects WHERE id=?", (gap["gap_project_id"],))
            if gp and gp[0]["status"] in ACTIVE + EDITABLE + ("clarifying",):
                self._set_status(gap["gap_project_id"], "cancelled", "The user dismissed the question.")
        self.store.run("UPDATE spec_gaps SET status='dismissed', updated_at=? WHERE id=?", (time.time(), gap["id"]))
        self.store.add_message(build["conversation_id"], "assistant",
                               f"**Spec question {n} dismissed.** The build goes on without it: a marked placeholder, "
                               "noted in GAPS.md.", {"project_id": pid, "model": "ALIAS"})
        self._resume_after_gaps(pid)
        return self.get(pid)

    def _gap(self, pid: str, n: int) -> tuple[dict[str, Any], dict[str, Any]]:
        build = self.get(pid)
        if not build:
            raise KeyError(pid)
        rows = self.store.rows("SELECT * FROM spec_gaps WHERE build_project_id=? AND n=? AND status!='over_limit'",
                               (pid, n))
        if not rows:
            raise ProjectError(f"This project has no spec question {n}.")
        return build, rows[0]

    def _open_gaps(self, pid: str) -> list[dict[str, Any]]:
        return self.store.rows("SELECT * FROM spec_gaps WHERE build_project_id=? AND status IN ('open','asking') "
                               "ORDER BY n", (pid,))

    def _resume_after_gaps(self, pid: str) -> None:
        b = self.get(pid)
        if b and b["status"] == "waiting" and not self._open_gaps(pid):
            self._set_status(pid, "running", "")
            self.store.add_message(b["conversation_id"], "assistant", "**Spec questions settled.** The build carries "
                                   "on: the held step runs again from the start.", {"project_id": pid, "model": "ALIAS"})

    def _gap_finished(self, p: dict[str, Any]) -> None:
        """A gap investigation is done: append its answer to the spec (gated), or record that REA couldn't tell."""
        rows = self.store.rows("SELECT * FROM spec_gaps WHERE gap_project_id=?", (p["id"],))
        src = self.get(p["source_project_id"]) if p.get("source_project_id") else None
        if not rows or not src:
            return
        gap = rows[0]
        build = self.get(gap["build_project_id"])
        path = self._workspace(p) / ADDENDUM_FILE
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        now = time.time()
        where = build["conversation_id"] if build else None
        if not addendum_answered(text):
            self.store.run("UPDATE spec_gaps SET status='not_found', updated_at=? WHERE id=?", (now, gap["id"]))
            if where:
                self.store.add_message(where, "assistant",
                                       f"**REA couldn't answer spec question {gap['n']}** ({gap['question']}). The build "
                                       "goes on without it: a marked placeholder, noted in GAPS.md. The investigation's "
                                       "ADDENDUM.md says what it tried.", {"project_id": gap["build_project_id"],
                                                                          "model": "ALIAS"})
        else:
            spec_path = self._workspace(src) / SPEC_FILE
            old = spec_path.read_text(encoding="utf-8", errors="replace")
            k = len(re.findall(r"(?m)^## Addendum \d+:", old)) + 1
            new = merge_addendum(old, text, k, gap["question"],
                                 f"Added by ALIAS from the REA investigation '{p['name']}', asked by the build "
                                 f"'{build['name'] if build else '?'}'.")
            problems = check_spec(new, self._evidence_spaces(src))
            if problems:
                error = "The answer would break the spec check: " + "; ".join(problems[:3])
                self.store.run("UPDATE spec_gaps SET status='open', error=?, updated_at=? WHERE id=?",
                               (error, now, gap["id"]))
                if where:
                    self.store.add_message(where, "assistant", f"**Spec question {gap['n']}: the answer was not added.** "
                                           f"{error}. Ask REA again or dismiss the question.",
                                           {"project_id": gap["build_project_id"], "model": "ALIAS"})
                return
            spec_path.write_text(new, encoding="utf-8")
            self.agent.artifacts.register(src["conversation_id"], spec_path, None, src["id"])
            self.store.run("UPDATE spec_gaps SET status='answered', error='', updated_at=? WHERE id=?", (now, gap["id"]))
            self.store.add_message(src["conversation_id"], "assistant",
                                   f"**SPEC.md gained Addendum {k}**: {gap['question']} (answered by *{p['name']}*).",
                                   {"project_id": src["id"], "model": "ALIAS"})
            if build:
                self._keep_spec(build)                  # the build's copy of the spec gets the addendum
                self.store.add_message(where, "assistant",
                                       f"**Spec question {gap['n']} answered.** spec/SPEC.md now has *Addendum {k}: "
                                       f"{gap['question']}*.", {"project_id": build["id"], "model": "ALIAS"})
        if build:
            self._resume_after_gaps(build["id"])

    def _evidence_spaces(self, p: dict[str, Any]) -> list[Path]:
        """Workspaces whose Evidence a project's spec may cite: an investigation's own plus those of the gap
        investigations that answered questions about it; a gap investigation's own plus its investigation's."""
        spaces = [self._workspace(p)]
        if p.get("purpose") == "gap" and p.get("source_project_id"):
            src = self.store.rows("SELECT * FROM projects WHERE id=?", (p["source_project_id"],))
            if src:
                spaces.append(self._workspace(src[0]))
        elif p.get("lane") == "rea":
            for g in self.store.rows("SELECT * FROM projects WHERE purpose='gap' AND source_project_id=?", (p["id"],)):
                spaces.append(self._workspace(g))
        return spaces

    def retry_step(self, pid: str, sid: str) -> dict[str, Any]:
        self._require(pid, EDITABLE)
        n = self.store.run("UPDATE project_steps SET status='pending', attempts=0, error='' "
                           "WHERE id=? AND project_id=? AND status IN ('failed','pending')", (sid, pid))
        if not n:
            raise ProjectError("That step can't be retried.")
        self._set_status(pid, "running", "")
        return self.get(pid)

    # ------------------------------------------------------------ worker side
    def next_work(self, lane: str = "main") -> tuple[str, dict[str, Any]] | None:
        """The oldest-touched project on this lane that has something to do: ('plan'|'step', project)."""
        rows = self.store.rows("SELECT id, status FROM projects WHERE status IN ('planning','running') AND lane=? "
                               "ORDER BY updated_at", (lane,))
        for r in rows:
            p = self.get(r["id"])
            if r["status"] == "planning":
                return "plan", p
            if frontier(p["steps"]):
                return "step", p
            self._advance(p["id"])
        return None

    def _advance(self, pid: str) -> None:
        """A running project with no step the agent can take: finish it, wait for the user, or stop."""
        p = self.get(pid)
        if p["status"] != "running" or frontier(p["steps"]):
            return
        left = [s for s in p["steps"] if s["status"] != "done"]
        if not left and p.get("purpose") == "build" and is_engine(self.store, p) and \
                not engine_finished_building(self.store, p):
            self._set_status(pid, "waiting", "")             # the campaign adds the next system's step
            return
        if not left:
            self._finish(p)
            return
        done = {s["idx"] for s in p["steps"] if s["status"] == "done"}
        yours = [s for s in left if s["kind"] == "task" and s["status"] == "pending" and set(s["blocked_by"]) <= done]
        if yours:
            self._set_status(pid, "waiting", "")
            lines = [f"- **Step {s['idx'] + 1}: {s['title']}**: {s['instructions']}" for s in yours]
            self.store.add_message(p["conversation_id"], "assistant",
                                   "**Waiting for you.** Next up is work only you can do:\n\n" + "\n".join(lines) +
                                   "\n\nMark it done on the Projects page (you can add a note for later steps).",
                                   {"project_id": pid})
            return
        stuck = ", ".join(str(s["idx"] + 1) for s in left)
        self._set_status(pid, "needs_review", f"Steps {stuck} are waiting for steps that can't finish. Edit the plan.")

    def recover(self) -> int:
        """After a worker restart: steps left 'running' by a dead worker go back to 'pending'."""
        n = self.store.run("UPDATE project_steps SET status='pending' WHERE status='running'")
        self.store.run("UPDATE jobs SET status='interrupted', finished_at=? "
                       "WHERE status='running' AND kind IN ('step','plan')", (time.time(),))
        return n

    def plan(self, pid: str) -> None:
        p = self.get(pid)
        settings = self.get_settings()
        job = self.store.create_job("plan", {"goal": p["goal"]}, p["conversation_id"], pid)
        building = p.get("purpose") == "build"
        registry = self.agent.registry
        # A build project's plan may use run_python: the user decides on approval whether it really can.
        tools = registry.tools(registry.scoped(include=["python_runner", "spec_gaps"], exclude=["rea"]) if building
                               else registry.active_modules())
        tool_lines = "\n".join(f"- {t['function']['name']}: {t['function']['description']}" for t in tools) or "- (none)"
        context = []
        if self.agent.brain:
            hits = self.agent.brain.search(p["goal"], limit=4, include_conversations=False, include_system=False)
            if hits:
                context.append("Possibly relevant notes from the user's vault:\n" +
                               "\n".join(f"- {h['path']}: {h['snippet']}" for h in hits))
                for h in hits:
                    self.store.add_link("project", pid, "note", h["path"], "recalled")
            profile = self.agent.brain.profile_text()
            if profile:
                context.append("About the user:\n" + profile[:1500])
        done = [s for s in p["steps"] if s["status"] == "done"]
        if done:
            context.append("Already completed steps (don't repeat them):\n" +
                           "\n".join(f"- {s['title']}: {s['summary'][:300]}" for s in done))
        asked = p["questions"]
        if asked and asked.get("asked"):
            answers = asked.get("answers") or "(the user chose not to answer; make sensible assumptions)"
            context.append("You asked the user:\n" + "\n".join(f"- {q}" for q in asked["asked"]) +
                           f"\nTheir answer:\n{answers}")
        may_ask = asked is None and not done
        rule = QUESTIONS_ALLOWED.format(n=MAX_QUESTIONS) if may_ask else QUESTIONS_DONE
        system = PLANNER_PROMPT.format(max_steps=MAX_STEPS, tools=tool_lines, questions_rule=rule)
        investigation = p.get("lane") == "rea"
        if investigation:
            system += "\n\n" + INVESTIGATION_PLAN_RULES
            if p.get("purpose") == "rebuild":
                system += "\n\n" + REBUILD_PLAN_RULES.format(systems=p.get("systems") or "as the goal says")
            if p.get("purpose") == "survey":
                c = campaign_of(self.store, p) or {}
                system += "\n\n" + SURVEY_PLAN_RULES.format(goal=c.get("goal") or p["goal"], leave_out=(
                    f" Leave out: {c['leave_out']}." if c.get("leave_out") else ""))
            context = self._investigation_context(p, job) + context
            linked = campaign_context(self, p)
            if linked:
                context.append(linked)
        if building:
            system += "\n\n" + _build_rules(p)
            spec = self._workspace(p) / SPEC_DIR / SPEC_FILE
            text = spec.read_text(encoding="utf-8", errors="replace") if spec.is_file() else "(spec/SPEC.md is missing)"
            context = [f"The rebuild spec (spec/SPEC.md){' (shortened; read the whole file in the steps)' if len(text) > 9000 else ''}:\n"
                       + text[:9000]] + context
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": "\n\n".join(context + [f"Project: {p['name']}\nGoal: {p['goal']}"])}]
        response_format = {"type": "json_schema", "json_schema": {"name": "plan", "strict": True, "schema": PLAN_SCHEMA}}
        client = None
        error = None
        steps: list[dict[str, Any]] = []
        questions: list[str] = []
        model_used = settings.model
        try:
            target = self.agent.runtime.resolve("planner", settings)
            model_used = target.model_key
            client = self.client_factory(target.base_url)
            model_id = self.agent.runtime.ensure(target, client)
            for attempt in range(2):
                text = client.complete(model_id, messages, temperature=target.temperature(0.2), extra=target.extra,
                                       max_tokens=max(settings.max_tokens, 2048), response_format=response_format)
                try:
                    questions, steps = _validate_plan(parse_json_object(text), may_ask)
                    for s in steps:
                        for o in s["outputs"]:
                            safe_join(self._workspace(p), o)    # PathError is a ValueError
                    error = None
                    break
                except (ValueError, KeyError, TypeError) as exc:
                    error = {"code": "plan.invalid", "message": f"The planner's answer was not a valid plan: {exc}",
                             "hint": "Use Re-plan, or write the steps yourself."}
                    messages += [{"role": "assistant", "content": text[:4000]},
                                 {"role": "user", "content": f"That was not valid ({exc}). Reply with the JSON plan only."}]
        except ModelError as exc:
            error = exc.as_dict()
        finally:
            if client is not None:
                client.close()

        current = self.get(pid)
        if current["status"] != "planning":       # paused or cancelled while planning
            self.store.finish_job(job, "interrupted", {})
            return
        if error:
            self.store.finish_job(job, "failed", {"error": error})
            self._set_status(pid, "failed", error["message"])
            self.store.add_message(p["conversation_id"], "assistant", "", {"error": error, "project_id": pid})
            return
        if questions:
            self.store.run("UPDATE projects SET questions=? WHERE id=?",
                           (json.dumps({"asked": questions, "answers": None}), pid))
            self.store.finish_job(job, "done", {"questions": len(questions)})
            self._set_status(pid, "clarifying", "")
            self.store.add_message(p["conversation_id"], "assistant",
                                   "Before I plan, a few questions:\n\n" +
                                   "\n".join(f"{i + 1}. {q}" for i, q in enumerate(questions)) +
                                   "\n\nAnswer here in one message, or use **Plan without answers** on the Projects page.",
                                   {"project_id": pid, "model": model_used})
            return
        offset = len(done)
        if investigation and p.get("purpose") == "rebuild" and not any(SPEC_FILE in s["outputs"] for s in [*done, *steps]):
            at = next((i for i, s in enumerate(steps) if REPORT_FILE in s["outputs"]), len(steps))
            steps = _insert_step(steps, at, {
                "title": "Write the rebuild spec", "kind": "build", "outputs": [SPEC_FILE],
                "instructions": "Write SPEC.md from the findings files and the decisions so far, following the "
                                "rebuild-spec rules. Read Evidence again with rea_view where a layout or an example "
                                "needs exact bytes."})
        if investigation and p.get("purpose") == "survey" and not any(SYSTEMS_FILE in s["outputs"] for s in [*done, *steps]):
            at = next((i for i, s in enumerate(steps) if REPORT_FILE in s["outputs"]), len(steps))
            steps = _insert_step(steps, at, {
                "title": "Write the systems list", "kind": "build", "outputs": [SYSTEMS_FILE],
                "instructions": "Write SYSTEMS.md from the findings so far, following the systems-list rules."})
        if building and not any(HOW_TO_RUN in s["outputs"] for s in [*done, *steps]):
            steps.append({"title": "Write HOW_TO_RUN.md", "kind": "build", "outputs": [HOW_TO_RUN],
                          "instructions": "Write HOW_TO_RUN.md: how to start the app, how to run its tests, and what "
                                          "GAPS.md lists, if it exists.", "blocked_by": list(range(len(steps)))})
        if investigation and not any(REPORT_FILE in s["outputs"] for s in [*done, *steps]):
            steps.append({"title": "Write the report", "kind": "build",       # every investigation ends in REPORT.md
                          "instructions": REPORT_RULES + " Build it from the findings files and the decisions so far.",
                          "outputs": [REPORT_FILE], "blocked_by": list(range(len(steps)))})
        statements = []
        for i, s in enumerate(steps, start=offset):
            blockers = [offset + b for b in s["blocked_by"]]
            statements.append(("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, "
                               "blocked_by) VALUES (?,?,?,?,?,?,?,?)",
                               (new_id("s"), pid, i, s["title"], s["instructions"], json.dumps(s["outputs"]),
                                s["kind"], json.dumps(blockers))))
        self.store.transaction(statements)
        self.store.finish_job(job, "done", {"steps": len(steps)})
        self._set_status(pid, "awaiting_approval", "")
        lines = []
        for i, s in enumerate(steps, start=offset):
            after = f" _(after step {', '.join(str(offset + b + 1) for b in s['blocked_by'])})_" if s["blocked_by"] else ""
            outs = f" _(outputs: {', '.join(s['outputs'])})_" if s["outputs"] else ""
            yours = " **(for you)**" if s["kind"] == "task" else f" _[{s['kind']}]_"
            lines.append(f"{i + 1}. **{s['title']}**{yours}: {s['instructions']}{outs}{after}")
        self.store.add_message(p["conversation_id"], "assistant",
                               "Here is the plan. Review or edit it on the Projects page, then approve it to start.\n\n"
                               + "\n".join(lines), {"project_id": pid, "model": model_used})

    def run_step(self, pid: str, should_stop: Callable[[], bool]) -> None:
        p = self.get(pid)
        step = frontier(p["steps"])
        if step is None:
            self._advance(pid)
            return
        settings = self.get_settings()
        job = self.store.create_job("step", {"title": step["title"], "attempt": step["attempts"] + 1},
                                    p["conversation_id"], pid, step["id"])
        self.store.run("UPDATE project_steps SET status='running', job_id=?, started_at=? WHERE id=?",
                       (job, time.time(), step["id"]))
        ctx = self.agent.context_for(p["conversation_id"], job)
        ctx.modules = self.modules_for(p)
        active = ctx.modules if ctx.modules is not None else self.agent.registry.active_modules()
        investigation = p.get("lane") == "rea"
        rules = STEP_RULES + ("\n\n" + INVESTIGATION_STEP_RULES if investigation else "")
        messages = [{"role": "system", "content": self.agent.system_prompt(active) + "\n\n" + rules},
                    {"role": "user", "content": self._brief(p, step, ctx.workspace)}]
        started = time.time()
        approver = approvals.PlanApprover(json.loads(p.get("allowed_tools") or "[]"))   # unattended: plan decides
        due = (f"This step must still produce: {', '.join(step['outputs'])}. Write it now from what you found "
               "(mark what you could not confirm); a partial file is better than none." if step["outputs"] else "")
        gen = self.agent.loop(messages, ctx, settings, approver=approver, role="rea" if investigation else "coder",
                              should_stop=lambda: should_stop() or not self._is_running(pid),
                              max_steps=settings.step_max_rounds, wrap_up=due)
        try:
            while True:
                next(gen)
        except StopIteration as stop:
            outcome = stop.value

        if outcome.stopped:
            self.store.run("UPDATE project_steps SET status='pending' WHERE id=?", (step["id"],))
            self.store.finish_job(job, "interrupted", {})
            return

        blocked = rea_blocked(outcome.trace) if investigation else None
        if blocked:        # REA itself is down: hold the project instead of passing (or retrying) an empty step
            self.store.run("UPDATE project_steps SET status='pending', error=?, finished_at=? WHERE id=?",
                           (blocked, time.time(), step["id"]))
            self.store.finish_job(job, "failed", {"problems": [blocked]})
            self.store.add_message(p["conversation_id"], "assistant",
                                   f"**Step {step['idx'] + 1}: {step['title']} - held: REA stopped working.**\n\n"
                                   f"{blocked}\n\nFix that, then press Resume; the step runs again from the start "
                                   "(the Evidence saved so far is kept).", {"project_id": pid, "job_id": job})
            self._set_status(pid, "needs_review", "REA stopped working during this step. " + blocked)
            return

        if p.get("purpose") == "build" and self._hold_for_gaps(p, step, job, outcome):
            return

        problems = self._gate(step, outcome, ctx.workspace, p["conversation_id"], job, investigation,
                              self._evidence_spaces(p) if investigation else None)
        if investigation and SPEC_FILE in step["outputs"] and not problems:
            found = system_of(self.store, p)               # a campaign system's spec says how it connects (§6i.3)
            if found:
                problems += connection_problems((ctx.workspace / SPEC_FILE).read_text(encoding="utf-8", errors="replace"),
                                                found[1], found[2])
        if p.get("purpose") == "build":
            problems += self._keep_spec(p)
            if not problems and is_engine(self.store, p):
                problems += self._engine_tests(p, ctx.workspace)
        artifacts = [a for a in (self.agent.artifacts.get(a["id"]) for a in outcome.artifacts) if a]
        meta = {"project_id": pid, "step_id": step["id"], "job_id": job, "model": outcome.model or settings.model,
                "tools": outcome.trace, "artifacts": artifacts, "steps": outcome.steps, "usage": outcome.usage,
                "tokens_per_s": outcome.tokens_per_s(),
                "elapsed_s": round(time.time() - started, 2)}
        if outcome.reasoning:
            meta["reasoning"] = outcome.reasoning
        if outcome.tool_mode == "json":
            meta["tool_mode"] = "json"
        label = f"Step {step['idx'] + 1}: {step['title']}"
        if not problems:
            self.store.run("UPDATE project_steps SET status='done', summary=?, error='', finished_at=? WHERE id=?",
                           (outcome.content.strip()[:4000], time.time(), step["id"]))
            self.store.finish_job(job, "done", {"artifacts": [a["id"] for a in artifacts]})
            self.store.add_message(p["conversation_id"], "assistant", f"**{label} - done**\n\n{outcome.content}", meta)
            self._touch(pid)
            self._advance(pid)
            return

        attempts = step["attempts"] + 1
        error_text = "; ".join(problems)
        failed_for_good = attempts >= settings.step_max_attempts
        self.store.run("UPDATE project_steps SET status=?, attempts=?, error=?, finished_at=? WHERE id=?",
                       ("failed" if failed_for_good else "pending", attempts, error_text, time.time(), step["id"]))
        self.store.finish_job(job, "failed", {"problems": problems})
        meta["error"] = {"code": "step.failed" if failed_for_good else "step.retrying",
                         "message": f"{label}: attempt {attempts} of {settings.step_max_attempts} failed: {error_text}",
                         "hint": ("Edit the step or retry it on the Projects page." if failed_for_good
                                  else "ALIAS will retry this step with the error fed back.")}
        self.store.add_message(p["conversation_id"], "assistant", outcome.content, meta)
        if failed_for_good:
            self._set_status(pid, "needs_review", f"{label} failed {attempts} times: {error_text}")
        else:
            self._touch(pid)

    def _hold_for_gaps(self, p: dict[str, Any], step: dict[str, Any], job: str, outcome) -> bool:
        """A build step that asked about its spec waits for the answer instead of guessing (SPEC §6h.4)."""
        calls = [t for t in outcome.trace if t.get("name") == "report_spec_gap"]
        over = any((t.get("error") or {}).get("code") == "gap.limit_review" for t in calls)
        asked = any(t.get("ok") for t in calls)
        waiting = self._open_gaps(p["id"]) if asked else []
        if not over and not waiting:
            return False
        label = f"Step {step['idx'] + 1}: {step['title']}"
        self.store.run("UPDATE project_steps SET status='pending', error='', finished_at=? WHERE id=?",
                       (time.time(), step["id"]))
        self.store.finish_job(job, "done", {"held": "spec question"})
        meta = {"project_id": p["id"], "step_id": step["id"], "job_id": job, "tools": outcome.trace}
        if over:
            text = (f"**{label} - held: too many spec questions.** This build has asked the most questions it may, so "
                    "the spec has more holes than questions can fix. Improve the investigation's SPEC.md (Re-plan it "
                    "with what is missing), or press Resume to build on with marked placeholders listed in GAPS.md.")
            self.store.add_message(p["conversation_id"], "assistant", text, meta)
            self._set_status(p["id"], "needs_review", "This build asked more spec questions than allowed: the spec "
                             "needs more work, or Resume to go on with placeholders.")
            return True
        lines = [f"- **Question {g['n']}:** {g['question']}" + (f" _(for: {g['needed_for']})_" if g["needed_for"] else "")
                 for g in waiting]
        meta["gaps"] = [g["n"] for g in waiting]
        self.store.add_message(p["conversation_id"], "assistant",
                               f"**{label} - held: a question about the spec.**\n\n" + "\n".join(lines) +
                               "\n\nThe spec doesn't say this, so the step waits instead of guessing. **Ask REA** "
                               "answers it from the original program and adds the answer to the spec; **Dismiss** "
                               "lets the build go on with a marked placeholder.", meta)
        self._set_status(p["id"], "waiting", "Waiting on spec question" + ("s " if len(waiting) > 1 else " ") +
                         ", ".join(str(g["n"]) for g in waiting) + ": Ask REA or dismiss.")
        return True

    # ------------------------------------------------------------ investigations
    def _target_lines(self, p: dict[str, Any], workspace: Path | None = None) -> str:
        t = p.get("target") or {}
        text = (f"Target (authorized by the user: \"{t.get('statement', '')}\"):\n- id: {t.get('id')}\n- path: {t.get('path')}\n"
                f"- kind: {t.get('kind')}, size: {t.get('size')} bytes, SHA-256: {t.get('sha256') or 'n/a (folder)'}")
        load = raw_load_options(Path(t["path"])) if t.get("path") else None
        if load:
            text += ("\n- a headerless GBA cartridge ROM: on every native command pass options " +
                     json.dumps(load))
        elif workspace is not None:
            images = extracted_images(workspace)
            if images:
                # Live: with the ZIP as the target, the model ran native commands on the ZIP itself.
                text += ("\n- the target is an archive; ALIAS found these headerless GBA ROMs extracted from it in "
                         "the workspace. Run native commands (list-procedures, decompile, function, xrefs, search, "
                         "read-bytes, ...) on the ROM, not on the archive: target = the ROM's workspace path, "
                         f"options {json.dumps(GBA_LOAD)}:\n" + "\n".join(f"  - {rel}" for rel in images))
        return text

    def _investigation_context(self, p: dict[str, Any], job: str) -> list[str]:
        """Target facts, REA's engine status and a first inventory (Evidence 1) for the planner."""
        workspace = self._workspace(p)
        parts = [self._target_lines(p)]
        if p.get("method"):
            parts.append("Method the user chose (from REA's guided workflows):\n" + p["method"][:2500])
        if self.rea is None:
            return parts + ["REA is not available in this ALIAS."]
        parts.append("REA on this PC:\n" + self.rea.engine_summary())
        folder = workspace / EVIDENCE_DIR
        target = p.get("target") or {}
        header = gba_header(Path(target["path"])) if target.get("path") else None
        if header is not None and not (folder.is_dir() and any(folder.glob("*.json"))):
            # REA's inspect-artifact rejects headerless images ("unsupported binary format"): read the header here.
            folder.mkdir(parents=True, exist_ok=True)
            f = folder / "001-gba-header.json"
            ev = "ev_" + hashlib.sha256(json.dumps([target.get("sha256"), header], sort_keys=True).encode()).hexdigest()[:24]
            f.write_text(json.dumps({
                "evidence_id": ev,             # citable like REA's own Evidence
                "source": "ALIAS read the GBA cartridge header directly (REA's inspect-artifact does not read "
                          "headerless images; no analysis was started)",
                "path": target["path"], "sha256": target.get("sha256"), "header": header}, ensure_ascii=False, indent=1),
                encoding="utf-8")
            self.agent.artifacts.register(p["conversation_id"], f, job, p["id"])
            self.store.add_message(p["conversation_id"], "assistant",
                                   f"**Evidence 1** saved before planning: the GBA cartridge header, read by ALIAS "
                                   f"(\"{header['title']}\", {header['game_code']}, version {header['version']}, "
                                   f"checksum {'OK' if header['header_checksum_ok'] else 'WRONG'}): {f.name}",
                                   {"project_id": p["id"], "model": "ALIAS"})
        if not (folder.is_dir() and any(folder.glob("*.json"))):
            try:
                call = self.rea.run("inspect-artifact", p["target_id"], workspace)
            except ReaError as exc:
                parts.append(f"The first inventory could not run: {exc.message}")
                return parts
            for f in call.evidence_files:
                self.agent.artifacts.register(p["conversation_id"], f, job, p["id"])
            names = ", ".join(f.name for f in call.evidence_files)
            note = (f"**Evidence 1** saved before planning: REA `inspect-artifact` on the target ({call.elapsed_s}s): {names}"
                    if call.ok else f"**First inventory failed**: {(call.error or {}).get('message', '')}")
            self.store.add_message(p["conversation_id"], "assistant", note, {"project_id": p["id"], "model": "ALIAS"})
        summaries = sorted(folder.glob("*.json")) if folder.is_dir() else []
        if summaries:
            first = next((f for f in summaries if ".summary." in f.name or ".result." in f.name), summaries[0])
            try:
                data = json.loads(first.read_text(encoding="utf-8", errors="replace"))
                parts.append(f"Evidence already saved (rea/evidence/{first.name}), REA's inventory of the target:\n" +
                             digest(data, 3500))
            except (OSError, ValueError):
                pass
        return parts

    # ------------------------------------------------------------ internals
    def _brief(self, p: dict[str, Any], step: dict[str, Any], workspace) -> str:
        plan = []
        for s in p["steps"]:
            mark = "current" if s["id"] == step["id"] else s["status"]
            who = "for the user" if s["kind"] == "task" else s["kind"]
            after = f" (after {', '.join(str(b + 1) for b in s['blocked_by'])})" if s["blocked_by"] else ""
            plan.append(f"{s['idx'] + 1}. [{mark}] {s['title']} - {who}{after}")
        files = sorted(f.relative_to(workspace).as_posix() for f in workspace.rglob("*")
                       if f.is_file() and ".alias_run" not in f.parts)
        listing = "\n".join(f"- {f}" for f in files[:80]) or "(empty)"
        parts = [f"Project: {p['name']}", f"Goal: {p['goal']}"]
        if p.get("lane") == "rea":
            parts.append(self._target_lines(p, workspace))
        parts.append("Plan:\n" + "\n".join(plan))
        known = decisions(p["steps"])
        if known:
            parts.append("Decisions so far (outcomes of finished steps; build on them, don't redo them):\n" +
                         "\n".join(f"- Step {d['step']} ({d['title']}): {d['outcome']}" for d in known))
        parts += [f"Files in the project workspace:\n{listing}",
                  f"YOUR STEP NOW ({step['idx'] + 1} of {len(p['steps'])}): {step['title']}\n{step['instructions']}",
                  KIND_RULES.get(step["kind"], KIND_RULES["build"])]
        if step["outputs"]:
            parts.append("This step must produce: " + ", ".join(step["outputs"]) +
                         " (each must exist and pass ALIAS's file check).")
        if p.get("lane") == "rea" and REPORT_FILE in step["outputs"]:
            parts.append(REPORT_RULES + " ALIAS checks that every ev_... id you cite was really saved in rea/evidence/.")
        if p.get("lane") == "rea" and SPEC_FILE in step["outputs"]:
            parts.append(f"Parts to rebuild: {p.get('systems') or 'as the goal says'}.\n" + SPEC_RULES +
                         "\nALIAS checks the sections, the citations, the examples and that no decompiled code was copied.")
            linked = campaign_context(self, p)
            if linked:
                parts.append(linked)
        if p.get("lane") == "rea" and SYSTEMS_FILE in step["outputs"]:
            parts.append(SYSTEMS_RULES.format(max=12) + "\nALIAS checks the list's form, the order and that every "
                         "ev_... id was really saved.")
        engine = p.get("purpose") == "build" and is_engine(self.store, p)
        if engine:
            parts.append(ENGINE_RULES)
        if p.get("purpose") == "build" and not engine:
            parts.append(_build_rules(p) + "\nRead spec/SPEC.md with read_file: it is your only source. Never change "
                         "files in spec/.")
        if p.get("purpose") == "build":
            asked = self.gaps(p["id"])
            if asked:
                state = {"answered": "answered: read its Addendum in the spec",
                         "not_found": "REA couldn't find it: use a marked placeholder, note it in GAPS.md",
                         "dismissed": "dismissed by the user: use a marked placeholder, note it in GAPS.md",
                         "open": "still open", "asking": "still open"}
                parts.append("Spec questions this build asked:\n" + "\n".join(
                    f"- {g['n']}. {g['question']} ({state.get(g['status'], g['status'])})" for g in asked))
        if p.get("purpose") == "gap":
            parts.append(self._gap_brief(p))
        if p.get("lane") == "rea":
            earlier = self._earlier_evidence(p, step, workspace)
            if earlier:
                parts.append(earlier)
        if step["error"]:
            parts.append(f"A previous attempt at this step failed: {step['error']}\nFix that this time.")
        return "\n\n".join(parts)

    def _gap_brief(self, p: dict[str, Any]) -> str:
        rows = self.store.rows("SELECT * FROM spec_gaps WHERE gap_project_id=?", (p["id"],))
        src = self.store.rows("SELECT * FROM projects WHERE id=?", (p.get("source_project_id"),))
        text = ""
        if src:
            spec = self._workspace(src[0]) / SPEC_FILE
            text = spec.read_text(encoding="utf-8", errors="replace") if spec.is_file() else ""
        q = rows[0] if rows else {"question": p["goal"], "needed_for": ""}
        part = (f"THE QUESTION: {q['question']}" + (f"\nThe build needs it for: {q['needed_for']}" if q["needed_for"] else "")
                + "\n\n" + ADDENDUM_RULES + "\nALIAS checks the sections, that every ev_... id was really saved (here or "
                "by the investigation that wrote the spec), quoted bytes, and that no decompiled code was copied.")
        if text:
            part += ("\n\nThe rebuild spec so far (the investigation's SPEC.md; its ev_ ids are from that investigation, "
                     "so read bytes again here where you need to show them)" +
                     (" (shortened)" if len(text) > 9000 else "") + ":\n" + text[:9000])
        return part

    @staticmethod
    def _earlier_evidence(p: dict[str, Any], step: dict[str, Any], workspace) -> str:
        """REA commands already run for this step by earlier attempts (live: each retry re-ran the same ones)."""
        since = max([s["finished_at"] or 0 for s in p["steps"] if s["status"] == "done" and s["id"] != step["id"]],
                    default=0.0)
        entries = [e for e in read_ledger(workspace / EVIDENCE_DIR, since) if e.get("ok") and e.get("files")]
        if not entries:
            return ""
        lines = []
        for e in entries[-40:]:
            what = json.dumps({**e.get("args", {}), **e.get("options", {})}, ensure_ascii=False)
            on = f" on {e['target']}" if e.get("target") else ""
            lines.append(f"- {', '.join(e['files'])}: {e['command']}{on} {what if what != '{}' else ''}".rstrip())
        return ("Evidence earlier attempts at this step already saved (read it with rea_view instead of running the "
                "command again; its ev_ ids are citable):\n" + "\n".join(lines))

    def _gate(self, step: dict[str, Any], outcome, workspace, conversation_id: str, job: str,
              investigation: bool = False, spaces: list[Path] | None = None) -> list[str]:
        problems = []
        spaces = spaces or [workspace]
        if outcome.error:
            problems.append(f"{outcome.error['code']}: {outcome.error['message']}")
        for out in step["outputs"]:
            try:
                path = safe_join(workspace, out)
            except PathError as exc:
                problems.append(str(exc))
                continue
            if not path.is_file():
                problems.append(f"expected file '{out}' was not created")
                continue
            art = self.agent.artifacts.register(conversation_id, path, job, step["project_id"])
            if art["status"] == "failed":
                problems.append(f"'{out}' failed its check: {art['verification']['detail']}")
            elif investigation and out == REPORT_FILE:          # SPEC §6g.5: citations must be real Evidence
                problems += check_report(path.read_text(encoding="utf-8", errors="replace"), workspace)
            elif investigation and out == SPEC_FILE:            # SPEC §6h.1: cited, with examples, no decompiled code
                problems += check_spec(path.read_text(encoding="utf-8", errors="replace"), spaces)
            elif investigation and out == SYSTEMS_FILE:         # SPEC §6i.1: the survey's list
                problems += check_systems(path.read_text(encoding="utf-8", errors="replace"), spaces)
            elif investigation and out == ADDENDUM_FILE:        # SPEC §6h.4: a spec question's answer
                problems += check_addendum(path.read_text(encoding="utf-8", errors="replace"), spaces)
            if investigation and art["status"] != "failed" and out.lower().endswith(".md"):
                # quoted bytes must be in the Evidence the text cites, at the address it gives
                problems += check_quoted_bytes(path.read_text(encoding="utf-8", errors="replace"), spaces, f"'{out}'")
        for a in outcome.artifacts:
            current = self.agent.artifacts.get(a["id"])
            if current and current["status"] == "failed" and current["relpath"] not in step["outputs"]:
                problems.append(f"'{current['relpath']}' failed its check: {current['verification']['detail']}")
        return problems

    def _finish(self, p: dict[str, Any]) -> None:
        if p["status"] != "running":
            return
        note = ""
        if p.get("purpose") == "build":                    # SPEC §6h.3: done only when the tests pass and it starts
            ok, note = self._final_check(p)
            if ok is False:
                self._set_status(p["id"], "needs_review", "The final check failed: the spec tests or the app's start.")
                self.store.add_message(p["conversation_id"], "assistant",
                                       "**Not done yet: the final check failed.**\n\n" + note +
                                       "\n\nRetry a step or edit the plan on the Projects page.", {"project_id": p["id"]})
                return
        self._set_status(p["id"], "done", "")
        if p.get("purpose") == "gap":
            self._gap_finished(p)
        files = self.agent.artifacts.list_for(p["conversation_id"])
        self.store.add_message(p["conversation_id"], "assistant",
                               f"**Project complete.** All {len(p['steps'])} steps are done." + (f"\n\n{note}" if note else ""),
                               {"project_id": p["id"], "artifacts": files})
        self.agent.capture(p["conversation_id"])

    def _keep_spec(self, p: dict[str, Any]) -> list[str]:
        """A build project's specs are read-only: put the investigation's spec back if a step changed it.
        (A campaign engine has one per system, spec/<system>/SPEC.md.)"""
        if is_engine(self.store, p):
            pairs = spec_pairs(self, p)
        else:
            src = self.get(p["source_project_id"]) if p.get("source_project_id") else None
            pairs = [(self._workspace(src) / SPEC_FILE, self._workspace(p) / SPEC_DIR / SPEC_FILE)] if src else []
        changed = []
        for original, copy in pairs:
            if not original.is_file() or (copy.is_file() and copy.read_bytes() == original.read_bytes()):
                continue
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, copy)
            changed.append(copy.relative_to(self._workspace(p)).as_posix())
        if not changed:
            return []
        return [f"{', '.join(changed)} is read-only and was put back; ask with report_spec_gap or note what's missing "
                "in GAPS.md instead"]

    def _engine_tests(self, p: dict[str, Any], workspace: Path) -> list[str]:
        """After each step of a campaign engine, ALL tests must pass, earlier systems included (SPEC §6i.3)."""
        if "run_python" not in json.loads(p.get("allowed_tools") or "[]") or not (workspace / RUN_TESTS).is_file():
            return []                                      # not allowed: never claimed to pass (see _final_check)
        code, out = _run_check(workspace, [RUN_TESTS], 600)
        if code == 0:
            return []
        names = failing_tests(out)
        return ["Not every test passes (earlier systems included): " + (", ".join(names) if names else out[-600:])]

    def _final_check(self, p: dict[str, Any]) -> tuple[bool | None, str]:
        """Run a build project's spec tests and start check. (True, note) passed, (False, note) failed,
        (None, note) not run (Python wasn't allowed, or a web page, which needs a browser)."""
        ws = self._workspace(p)
        if p.get("app_type") == "html":
            missing = [f for f in ("index.html", "app.js", "test.html") if not (ws / f).is_file()]
            if missing:
                return False, "Missing: " + ", ".join(missing) + "."
            return None, "Open **test.html** in a browser to run the spec tests; ALIAS can't run a web page's tests itself."
        if "run_python" not in json.loads(p.get("allowed_tools") or "[]"):
            return None, ("The spec tests were written but **not run**: Python wasn't allowed for this project, so "
                          "ALIAS can't say they pass. Run `python tests/test_spec.py` yourself.")
        results = []
        ok = True
        tests = ("All tests", [RUN_TESTS], 900) if is_engine(self.store, p) else ("Spec tests", [TEST_FILE], 300)
        for label, argv, timeout in (tests, ("Start check", ["app.py", "--smoke"], 60)):
            if not (ws / argv[0]).is_file():
                results.append(f"{label}: {argv[0]} is missing.")
                ok = False
                continue
            code, out = _run_check(ws, argv, timeout)
            ran = re.findall(r"Ran (\d+) tests?", out)
            passed = code == 0
            ok = ok and passed
            detail = f" ({ran[-1]} tests)" if ran else ""
            results.append(f"{label}{detail}: {'passed' if passed else 'FAILED'}" +
                           ("" if passed else f"\n```\n{out[-2500:]}\n```"))
        report = ws / "checks" / "final-check.txt"
        report.parent.mkdir(exist_ok=True)
        report.write_text("\n\n".join(results) + "\n", encoding="utf-8")
        self.agent.artifacts.register(p["conversation_id"], report, None, p["id"])
        return ok, "\n\n".join(results)

    def _workspace(self, p: dict[str, Any]):
        return self.agent.artifacts.workspace(p["conversation_id"], p["id"])

    def _require(self, pid: str, statuses: tuple[str, ...]) -> dict[str, Any]:
        p = self.get(pid)
        if not p:
            raise KeyError(pid)
        if p["status"] not in statuses:
            raise ProjectError(f"Not possible while the project is '{p['status']}'.")
        return p

    def _is_running(self, pid: str) -> bool:
        rows = self.store.rows("SELECT status FROM projects WHERE id=?", (pid,))
        return bool(rows) and rows[0]["status"] == "running"

    def _set_status(self, pid: str, status: str, error: str) -> None:
        self.store.run("UPDATE projects SET status=?, error=?, updated_at=? WHERE id=?",
                       (status, error, time.time(), pid))

    def _touch(self, pid: str) -> None:
        self.store.run("UPDATE projects SET updated_at=? WHERE id=?", (time.time(), pid))


def _build_rules(p: dict[str, Any]) -> str:
    app_type = p.get("app_type") or "python_tk"
    rules = BUILD_PLAN_RULES.format(app=APP_TYPES.get(app_type, APP_TYPES["python_tk"]),
                                    run=RUN_ALLOWED if app_type == "python_tk" else "")
    if app_type == "html":       # a web page's tests run in the browser, not with unittest
        rules = re.sub(r"(?m)^- Step 1 turns.*$", "- Step 1 turns the spec's acceptance examples into test.html: it loads "
                       "app.js and checks each example, showing PASS or FAIL with the example's name.", rules)
    return rules


def rea_blocked(trace: list[dict[str, Any]]) -> str:
    """REA's reason if the step's last REA run was BLOCKED (engine unavailable), else "".

    A later run that worked means REA recovered, so only the last one counts.
    """
    runs = [t for t in trace if t.get("name") == "rea_run"]
    if not runs:
        return ""
    err = runs[-1].get("error") or {}
    if runs[-1].get("ok") or err.get("code") != "rea.blocked":
        return ""
    reason = str(err.get("message") or "").strip()
    hint = str(err.get("hint") or "").replace("Report this as BLOCKED with the fix; don't guess.", "").strip()
    return reason + (f" REA's fix: {hint}" if hint else "")


def _insert_step(steps: list[dict[str, Any]], at: int, step: dict[str, Any]) -> list[dict[str, Any]]:
    """Insert a step at ``at`` (0-based), blocked by every step before it; later steps keep their blockers
    (renumbered) and also wait for it."""
    out = []
    for i, s in enumerate(steps):
        if i == at:
            out.append({**step, "blocked_by": list(range(at))})
        if i >= at:
            s = {**s, "blocked_by": sorted({b + 1 if b >= at else b for b in s["blocked_by"]} | {at})}
        out.append(s)
    if at >= len(steps):
        out.append({**step, "blocked_by": list(range(len(steps)))})
    return out


def _run_check(workspace: Path, argv: list[str], timeout: int) -> tuple[int, str]:
    """Run one of the workspace's Python scripts with ALIAS's interpreter: (exit code, stdout + stderr)."""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen([console_python(), *argv], cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, env=env, text=True, encoding="utf-8", errors="replace",
                            creationflags=flags)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            proc.kill()
        out, _ = proc.communicate()
        return -1, out + f"\n[stopped after {timeout} s]"


def frontier(steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The step the agent works on next: one left running, else the first pending step that isn't the
    user's (kind 'task') and whose blockers are all done."""
    running = next((s for s in steps if s["status"] == "running"), None)
    if running:
        return running
    done = {s["idx"] for s in steps if s["status"] == "done"}
    return next((s for s in steps if s["status"] == "pending" and s["kind"] != "task"
                 and set(s["blocked_by"]) <= done), None)


def decisions(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """'Decisions so far': each finished step's outcome, in the order they finished."""
    out = []
    for s in sorted((s for s in steps if s["status"] == "done" and s["summary"]), key=lambda s: s["finished_at"] or 0):
        text = " ".join(s["summary"].replace("**", "").replace("__", "").split())   # one plain line
        limit = 600 if s["kind"] == "decision" else 300
        out.append({"step": s["idx"] + 1, "title": s["title"], "kind": s["kind"],
                    "outcome": text if len(text) <= limit else text[: limit - 3] + "..."})
    return out


def _questions(p: dict[str, Any]) -> dict[str, Any] | None:
    raw = p.get("questions") or ""
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _validate_plan(data: Any, may_ask: bool = False) -> tuple[list[str], list[dict[str, Any]]]:
    """(questions, steps). ``blocked_by`` comes back 0-based and only ever points at earlier steps."""
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    questions = [str(q).strip() for q in (data.get("questions") or []) if str(q).strip()][:MAX_QUESTIONS]
    if questions and may_ask:
        return questions, []
    if not isinstance(data.get("steps"), list) or not data["steps"]:
        raise ValueError("expected {\"steps\": [...]} with at least one step")
    steps = []
    for n, s in enumerate(data["steps"][:MAX_STEPS], start=1):
        title = str(s["title"]).strip()
        instructions = str(s["instructions"]).strip()
        if not title or not instructions:
            raise ValueError("a step is missing its title or instructions")
        kind = str(s.get("kind") or "build").strip().lower()
        kind = kind if kind in KINDS else "build"
        outputs = [] if kind == "task" else \
            [str(o).strip().replace("\\", "/") for o in (s.get("outputs") or []) if str(o).strip()][:10]
        blockers = set()
        for b in s.get("blocked_by") or []:
            try:
                b = int(b)
            except (TypeError, ValueError):
                continue
            if 1 <= b < n:                         # only earlier steps, so the plan can't deadlock
                blockers.add(b - 1)
        steps.append({"title": title[:200], "kind": kind, "instructions": instructions[:3000], "outputs": outputs,
                      "blocked_by": sorted(blockers)})
    return [], steps
