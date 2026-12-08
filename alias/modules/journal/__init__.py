"""Journal module: read ALIAS's own job journal (jobs + events) for /retro (SPEC §6e.8).

Tool outputs in the journal were already redacted by alias.guard when they were recorded.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from alias.modules import Result, ToolContext

MAX_LIMIT = 50
READ_CHARS = 9000


def health(ctx: ToolContext) -> tuple[bool, str]:
    n = ctx.services.store.rows("SELECT COUNT(*) AS n FROM jobs")[0]["n"]
    return True, f"{n} run(s) in the journal."


def _request_text(job: dict[str, Any]) -> str:
    try:
        req = json.loads(job["request"]) if isinstance(job["request"], str) else job["request"]
    except ValueError:
        return ""
    text = req.get("text") or req.get("title") or req.get("goal") or ""
    return " ".join(str(text).split())


def _flags(job: dict[str, Any], counts: dict[str, int]) -> list[str]:
    flags = []
    if job["status"] in ("failed", "interrupted"):
        flags.append(job["status"])
    if counts.get("tool_error"):
        flags.append(f"{counts['tool_error']} tool error(s)")
    for kind, label in (("memory_claim_unbacked", "claimed a save without one"), ("guard", "tool output flagged/cut"),
                        ("history_trimmed", "history dropped"), ("compaction", "compacted")):
        if counts.get(kind):
            flags.append(label)
    if counts.get("denied"):
        flags.append("approval denied/blocked")
    try:
        attempt = json.loads(job["request"]).get("attempt", 1)
    except (ValueError, AttributeError):
        attempt = 1
    if attempt and attempt > 1:
        flags.append(f"attempt {attempt}")
    return flags


def _counts(store, job_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for e in store.rows("SELECT kind, data FROM events WHERE job_id=?", (job_id,)):
        counts[e["kind"]] = counts.get(e["kind"], 0) + 1
        if e["kind"] == "tool_result" and '"ok": false' in e["data"]:
            counts["tool_error"] = counts.get("tool_error", 0) + 1
        if e["kind"] == "approval" and ('"deny"' in e["data"] or '"blocked"' in e["data"]):
            counts["denied"] = counts.get("denied", 0) + 1
    return counts


def recent_jobs(ctx: ToolContext, only_problems: bool = False, query: str = "", limit: int = 20) -> Result:
    store = ctx.services.store
    limit = max(1, min(int(limit or 20), MAX_LIMIT))
    rows = store.rows("SELECT j.*, p.name AS project_name FROM jobs j LEFT JOIN projects p ON p.id = j.project_id "
                      "WHERE j.id != ? ORDER BY j.created_at DESC LIMIT 400", (ctx.job_id or "",))
    words = [w.lower() for w in (query or "").split()]
    lines = []
    for j in rows:
        text = _request_text(j)
        hay = f"{text} {j['project_name'] or ''} {j['kind']}".lower()
        if words and not all(w in hay for w in words):
            continue
        counts = _counts(store, j["id"])
        flags = _flags(j, counts)
        if only_problems and not flags:
            continue
        when = datetime.fromtimestamp(j["created_at"]).strftime("%Y-%m-%d %H:%M")
        took = f", {j['finished_at'] - j['created_at']:.0f}s" if j["finished_at"] else ""
        where = f" [project: {j['project_name']}]" if j["project_name"] else ""
        lines.append(f"- {j['id']} {when} {j['kind']} {j['status']}{took}, {counts.get('tool_call', 0)} tool call(s){where}"
                     f"\n  request: {text[:140] or '-'}" + (f"\n  flags: {'; '.join(flags)}" if flags else ""))
        if len(lines) >= limit:
            break
    if not lines:
        return Result.success("No matching runs in the journal.")
    return Result.success("\n".join(lines), evidence={"count": len(lines)})


def _short(value: Any, n: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 3] + "..."


def read_job(ctx: ToolContext, job_id: str) -> Result:
    store = ctx.services.store
    job = store.get_job(job_id.strip())
    if not job:
        return Result.failure("journal.unknown_job", f"No run with id '{job_id}'.", "Use an id from recent_jobs.")
    when = datetime.fromtimestamp(job["created_at"]).strftime("%Y-%m-%d %H:%M")
    out = [f"Run {job['id']}: {job['kind']}, {job['status']}, started {when}"]
    req = job["request"]
    out.append("Request: " + _short(req.get("text") or req.get("title") or req, 1500))
    for e in store.list_events(job["id"]):
        d = e["data"]
        if e["kind"] == "tool_call":
            out.append(f"-> {d.get('name')}({_short(d.get('arguments', ''), 300)})")
        elif e["kind"] == "tool_result":
            if d.get("ok"):
                out.append(f"<- ok {d.get('name')}: {_short(d.get('output', ''), 300)}")
            else:
                err = d.get("error") or {}
                out.append(f"<- ERROR {d.get('name')}: {err.get('code', '')} {_short(err.get('message', ''), 300)}")
        else:
            out.append(f"[{e['kind']}] {_short(d, 200)}")
    result = job["result"] or {}
    if result.get("error"):
        out.append("Run error: " + _short(result["error"], 400))
    if result.get("problems"):
        out.append("Step check problems: " + _short(result["problems"], 600))
    msg_id = result.get("message_id")
    rows = store.rows("SELECT content FROM messages WHERE id=?", (msg_id,)) if msg_id else []
    if rows:
        out.append("Final reply: " + _short(rows[0]["content"], 1500))
    text = "\n".join(out)
    if len(text) > READ_CHARS:
        text = text[:READ_CHARS] + "\n[... run cut for length]"
    return Result.success(text, evidence={"job": job["id"]})
