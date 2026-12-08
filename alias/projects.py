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

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from alias import approvals
from alias.agent import Agent, parse_json_object
from alias.artifacts import PathError, safe_join
from alias.config import Settings
from alias.db import Store, new_id
from alias.llm import ModelClient, ModelError
from alias.rea import (EVIDENCE_DIR, GBA_LOAD, RAW_IMAGE_RULES, ReaError, check_report, digest,
                       extracted_images, raw_load_options, read_ledger)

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
               method: str = "") -> dict[str, Any]:
        if lane not in LANES:
            raise ProjectError(f"Unknown lane '{lane}'.")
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
        self.store.run("INSERT INTO projects (id, name, goal, status, conversation_id, created_at, updated_at, lane, "
                       "target_id, method, allowed_tools) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (pid, name, goal, "planning", conv["id"], now, now, lane, target_id if target else None,
                        method[:4000], json.dumps(allowed)))
        self.store.add_link("project", pid, "conversation", conv["id"], "has_chat")
        if target:
            self.store.add_link("project", pid, "rea_target", target["id"], "investigates")
        intro = f"**New {label.lower()}: {name}**\n\n{goal}"
        if target:
            intro += f"\n\nTarget: `{target['path']}` ({target['kind']}, SHA-256 {target['sha256'][:16] or 'n/a'}...)"
        self.store.add_message(conv["id"], "user", intro)
        return self.get(pid)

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
        if p["status"] == "waiting":
            self._set_status(pid, "running", "")
            self._advance(pid)
        else:
            self._touch(pid)
        return self.get(pid)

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
        tools = self.agent.registry.tools(self.agent.registry.active_modules())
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
            context = self._investigation_context(p, job) + context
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
        active = self.agent.registry.active_modules()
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

        problems = self._gate(step, outcome, ctx.workspace, p["conversation_id"], job, investigation)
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
        if p.get("lane") == "rea":
            earlier = self._earlier_evidence(p, step, workspace)
            if earlier:
                parts.append(earlier)
        if step["error"]:
            parts.append(f"A previous attempt at this step failed: {step['error']}\nFix that this time.")
        return "\n\n".join(parts)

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
              investigation: bool = False) -> list[str]:
        problems = []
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
        for a in outcome.artifacts:
            current = self.agent.artifacts.get(a["id"])
            if current and current["status"] == "failed" and current["relpath"] not in step["outputs"]:
                problems.append(f"'{current['relpath']}' failed its check: {current['verification']['detail']}")
        return problems

    def _finish(self, p: dict[str, Any]) -> None:
        if p["status"] != "running":
            return
        self._set_status(p["id"], "done", "")
        files = self.agent.artifacts.list_for(p["conversation_id"])
        self.store.add_message(p["conversation_id"], "assistant",
                               f"**Project complete.** All {len(p['steps'])} steps are done.",
                               {"project_id": p["id"], "artifacts": files})
        self.agent.capture(p["conversation_id"])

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
