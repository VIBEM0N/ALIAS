"""Spec questions (SPEC §6h.4, the gap loop): a build project records what its rebuild spec doesn't say.

The question waits on the Projects page; "Ask REA" answers it with a small investigation on the original
target (alias.projects.Projects.ask_gap), whose answer is appended to the spec. The step is held meanwhile.
"""

from __future__ import annotations

import time

from alias.db import new_id
from alias.modules import Result, ToolContext

MAX_GAPS = 5                 # per build: then the spec needs more than questions can fix
OPEN = ("open", "asking")


def health(ctx: ToolContext) -> tuple[bool, str]:
    return True, "Ready (offered to rebuild build projects only)."


def report_spec_gap(ctx: ToolContext, question: str, needed_for: str = "") -> Result:
    store = ctx.services.store
    rows = store.rows("SELECT id, purpose, source_project_id FROM projects WHERE id=?", (ctx.project_id,))         if ctx.project_id else []
    if not rows or rows[0]["purpose"] != "build":
        return Result.failure("gap.not_a_build", "Only a build project made from a rebuild spec can ask about its spec.")
    question = " ".join((question or "").split())[:600]
    needed_for = " ".join((needed_for or "").split())[:400]
    if len(question) < 10:
        return Result.failure("tool.bad_arguments", "Ask a complete question about the original program.",
                              retriable=True)
    pid = ctx.project_id
    rows_all = store.rows("SELECT * FROM spec_gaps WHERE build_project_id=? ORDER BY n", (pid,))
    gaps = [g for g in rows_all if g["status"] != "over_limit"]
    same = next((g for g in gaps if g["question"].lower() == question.lower()), None)
    if same:
        if same["status"] == "answered":
            return Result.failure("gap.answered", f"Spec question {same['n']} was answered: read 'Addendum' in "
                                  "spec/SPEC.md and build from it.")
        if same["status"] == "dismissed":
            return Result.failure("gap.dismissed", f"The user dismissed spec question {same['n']}: build without it, "
                                  "use a clearly marked placeholder and note it in GAPS.md.")
        if same["status"] in OPEN:
            return Result.success(f"Spec question {same['n']} is already recorded. End this step now.")
    step = store.rows("SELECT id FROM project_steps WHERE project_id=? AND status='running' ORDER BY idx LIMIT 1", (pid,))
    now = time.time()
    if len(gaps) >= MAX_GAPS:
        placeholder = (f"This build has already asked {MAX_GAPS} spec questions, the most it may. Build without this "
                       "one: use a clearly marked placeholder and note it in GAPS.md.")
        if any(g["status"] == "over_limit" for g in rows_all):
            return Result.failure("gap.limit", placeholder)
        # the first question past the limit: ALIAS holds the build for the user to review the spec
        store.run("INSERT INTO spec_gaps (id, build_project_id, source_project_id, step_id, n, question, needed_for, "
                  "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (new_id("g"), pid, rows[0]["source_project_id"], step[0]["id"] if step else None, MAX_GAPS + 1,
                   question, needed_for, "over_limit", now, now))
        return Result.failure("gap.limit_review", placeholder + " End this step now: ALIAS asks the user to review "
                              "the spec first.")
    n = len(gaps) + 1
    store.run("INSERT INTO spec_gaps (id, build_project_id, source_project_id, step_id, n, question, needed_for, status, "
              "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (new_id("g"), pid, rows[0]["source_project_id"], step[0]["id"] if step else None, n, question,
               needed_for, "open", now, now))
    return Result.success(f"Recorded spec question {n}. End this step now: reply with one line saying what you were "
                          "doing. ALIAS holds the step until the spec answers the question (or the user dismisses it), "
                          "then runs it again from the start.", evidence={"gap": n})
