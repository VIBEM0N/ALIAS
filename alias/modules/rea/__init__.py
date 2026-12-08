"""REA module: deferred-loading tools over ALIAS's pinned REA (SPEC §6g.4).

The model never sees REA's 217 commands at once. It searches them (``rea_find_tools``),
runs one static command on an authorized target (``rea_run``), pages through the saved
Evidence (``rea_view``) and reads REA's own guidance on demand (``rea_guidance``).
The work happens in ``alias.rea``; this module only adapts it to tool calls.
"""

from __future__ import annotations

import json
from pathlib import Path

from alias.modules import Result, ToolContext
from alias.rea import EVIDENCE_DIR, ReaError, digest, evidence_ids, json_path, json_search, record_call

DIGEST_CHARS = 5000


def _rea(ctx: ToolContext):
    return getattr(ctx.services, "rea", None)


def health(ctx: ToolContext) -> tuple[bool, str]:
    rea = _rea(ctx)
    if rea is None:
        return False, "REA service is not available."
    return rea.installed()


def _refused(exc: ReaError) -> Result:
    return Result.failure(exc.code, exc.message, exc.hint, retriable=exc.code in ("rea.bad_arguments", "rea.unknown_command"))


def rea_find_tools(ctx: ToolContext, query: str, limit: int = 5) -> Result:
    found = _rea(ctx).find(query, limit=int(limit or 5))
    if not found:
        return Result.failure("rea.no_match", f"No static REA command matches '{query}'.",
                              "Try other words (e.g. 'imports', 'strings', 'decompile', 'managed', 'apk').", retriable=True)
    return Result.success(json.dumps(found, ensure_ascii=False), evidence={"query": query, "matches": len(found)})


def rea_run(ctx: ToolContext, command: str, target: str, args: dict | None = None, options: dict | None = None) -> Result:
    rea = _rea(ctx)
    try:
        call = rea.run(command, target, ctx.workspace, args=args if isinstance(args, dict) else {},
                       options=options if isinstance(options, dict) else {})
    except ReaError as exc:
        return _refused(exc)
    files = [ctx.register(f) for f in call.evidence_files if f.is_file()]
    names = [f.name for f in call.evidence_files]
    record_call(ctx.workspace / EVIDENCE_DIR, command, args, options, call.ok, names, target=str(target or ""))
    evidence = {"command": call.command, "elapsed_s": call.elapsed_s, "files": names,
                "evidence_ids": sorted(evidence_ids(json.dumps(call.data)))[:10] if call.data is not None else []}
    if not call.ok:
        err = call.error or {}
        evidence.update({k: err.get(k) for k in ("code", "failure_kind", "retry", "missing") if err.get(k)})
        if call.blocked:
            missing = "; ".join(f"{m['provider']}: {m['reason']}" for m in err.get("missing", [])) or err.get("message", "")
            r = Result.failure("rea.blocked", f"BLOCKED: REA cannot run '{call.command}' here. {missing}",
                               (err.get("remediation") or "") + " Report this as BLOCKED with the fix; don't guess.",
                               evidence=evidence)
        else:
            detail = err.get("message", "")
            if err.get("field_errors"):
                detail += " " + "; ".join(err["field_errors"])
            if err.get("failure_kind"):
                detail += f" (failure_kind: {err['failure_kind']})"
            r = Result.failure(f"rea.{err.get('code', 'failed')}", detail, err.get("remediation", ""),
                               retriable=err.get("retry") in ("retryable", "immediate", "backoff") or
                               err.get("code") == "VALIDATION_ERROR", evidence=evidence)
        r.artifacts = files
        return r
    head = f"REA {call.command} finished in {call.elapsed_s}s"
    if call.via == "session":
        head += (" (this first command included Ghidra's analysis of the target; it stays open and analyzed for this "
                 "investigation's next commands)" if call.opened_s else
                 " (on the target already open and analyzed in this investigation's REA session)")
    head += f". Saved Evidence: {', '.join(names)} (read more with rea_view).\n"
    return Result.success(head + digest(call.data, DIGEST_CHARS), files, evidence)


def _evidence_file(ctx: ToolContext, name: str) -> Path:
    folder = (ctx.workspace / EVIDENCE_DIR).resolve()
    candidate = (folder / Path(name.replace("\\", "/")).name).resolve()
    if candidate.parent != folder or not candidate.is_file():
        available = sorted(p.name for p in folder.glob("*.json")) if folder.is_dir() else []
        raise ReaError("rea.no_evidence", f"No Evidence file '{name}'.",
                       "Saved files: " + (", ".join(available[-15:]) or "none yet; run rea_run first."))
    return candidate


def rea_view(ctx: ToolContext, file: str, path: str = "", search: str = "", offset: int = 0, limit: int = 20) -> Result:
    try:
        f = _evidence_file(ctx, file)
    except ReaError as exc:
        return _refused(exc)
    data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
    if search:
        hits = json_search(data, search)
        if not hits:
            return Result.success(f"Nothing in {f.name} mentions '{search}'.")
        return Result.success(json.dumps(hits, ensure_ascii=False), evidence={"file": f.name, "search": search})
    try:
        node = json_path(data, path) if path else data
    except KeyError as exc:
        return Result.failure("rea.bad_path", str(exc).strip("'\""), "Use a path from the structure shown.", retriable=True)
    offset, limit = max(0, int(offset or 0)), max(1, min(int(limit or 20), 200))
    if isinstance(node, list):
        page = node[offset:offset + limit]
        more = f" Next: offset={offset + limit}." if offset + limit < len(node) else " (end)"
        text = (f"{path or 'root'}: items {offset}-{offset + len(page) - 1} of {len(node)}.{more}\n" +
                digest(page, DIGEST_CHARS))
    elif isinstance(node, dict):
        text = f"{path or 'root'} (keys: {', '.join(list(node)[:40])}):\n" + digest(node, DIGEST_CHARS)
    else:
        text = f"{path}: {json.dumps(node, ensure_ascii=False)[:DIGEST_CHARS]}"
    return Result.success(text, evidence={"file": f.name, "path": path})


def rea_guidance(ctx: ToolContext, query: str = "", locator: str = "") -> Result:
    rea = _rea(ctx)
    if locator:
        call = rea.call("guidance", options={"action": "read", "locator": locator}, timeout_s=60)
    elif query:
        call = rea.call("guidance", options={"action": "search", "query": query, "limit": 6}, timeout_s=60)
    else:
        return Result.failure("rea.bad_arguments", "Give 'query' to search or 'locator' to read.", retriable=True)
    if not call.ok:
        err = call.error or {}
        return Result.failure("rea.guidance_failed", err.get("message", "REA guidance failed."),
                              "Try fewer or different words.", retriable=True)
    return Result.success(digest(call.data, 6000))
