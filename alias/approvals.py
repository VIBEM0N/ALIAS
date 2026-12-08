"""Approval gate for risky operations (SPEC §6e.3).

Every operation declares a ``risk`` in its module.json: ``read`` and ``write``
(inside the workspace or vault) run freely; ``exec`` (runs code or programs) and
``net`` (talks to the internet) need a yes. Whoever runs the agent supplies an
``Approver``:

* Chat: ``ApprovalBroker`` shows a card and waits for your click (fails closed
  after ``approval_timeout_s``).
* Project steps (unattended): ``PlanApprover`` allows only what you allowed when
  you approved the plan.

A hardline blocklist (disk wipes, shutdown, recursive deletion of a drive root...)
is refused before anyone is asked; no setting overrides it. Patterns follow
Hermes's hardline list, extended for Windows.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

RISKY = {"exec", "net"}
PREVIEW_CHARS = 4000

HARDLINE: list[tuple[str, re.Pattern[str]]] = [
    ("format a drive", re.compile(r"(?i)\bformat(\.com)?\s+[a-z]:")),
    ("wipe a disk", re.compile(r"(?i)\b(Clear-Disk|Format-Volume|Initialize-Disk|Remove-Partition|diskpart)\b")),
    # A drive root is "C:" / "C:\" / "C:\\" (as written inside code) with no more path after it.
    ("delete a drive root", re.compile(
        r"(?i)\b(rd|rmdir)\s+/s\b[^\n]*\s['\"]?[a-z]:\\{0,2}(?![\w\\/.-])"
        r"|Remove-Item\b[^\n]*-Recurse[^\n]*\s['\"]?[a-z]:\\{0,2}(?![\w\\/.-])"
        r"|\brm\s+-[a-z]*r[a-z]*\s+['\"]?(/\*?|~|[a-z]:/?)(?![\w\\/.-])")),
    ("delete a drive root", re.compile(r"(?i)rmtree\(\s*r?['\"](?:[a-z]:)?[\\/]{0,2}['\"]")),
    ("delete a drive root", re.compile(r"(?i)rmtree\(\s*(?:Path\()?\s*r?['\"][a-z]:[\\/]{0,2}['\"]")),
    ("shut down or restart the PC", re.compile(r"(?i)\b(Stop-Computer|Restart-Computer)\b|\bshutdown(\.exe)?\s+[/-][srp]\b")),
    ("make a filesystem / raw disk write", re.compile(r"\bmkfs(\.\w+)?\b|\bdd\s+[^\n]*of=/dev/(sd|nvme|hd)")),
    ("delete shadow copies / boot config", re.compile(r"(?i)\bvssadmin\s+delete\s+shadows\b|\bbcdedit\b|\bwbadmin\s+delete\b")),
    ("overwrite free disk space", re.compile(r"(?i)\bcipher(\.exe)?\s+/w\b")),
    ("delete machine registry keys", re.compile(r"(?i)\breg(\.exe)?\s+delete\s+HKLM\b|Remove-Item\s+[^\n]*HKLM:")),
    ("fork bomb", re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:|%0\|%0")),
]


@dataclass
class Verdict:
    action: str                 # "allow" | "ask" | "block"
    risk: str
    reason: str = ""


def hardline(texts: list[str]) -> str:
    for text in texts:
        for label, pattern in HARDLINE:
            if pattern.search(text):
                return label
    return ""


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def scanned_text(args: dict[str, Any], workspace: Path) -> list[str]:
    """Strings to check: the arguments, plus the script a ``path`` argument points to."""
    texts = _strings(args)
    path = args.get("path")
    if isinstance(path, str) and path:
        try:
            from alias.artifacts import safe_join
            target = safe_join(workspace, path)
            if target.is_file() and target.stat().st_size < 2_000_000:
                texts.append(target.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            pass
    return texts


def check(name: str, risk: str, args: dict[str, Any], workspace: Path, always_allow: list[str]) -> Verdict:
    if risk in RISKY or risk not in {"read", "write"}:
        found = hardline(scanned_text(args, workspace))
        if found:
            return Verdict("block", risk, f"ALIAS never runs code that would {found}.")
        if name in always_allow:
            return Verdict("allow", risk, "always allowed")
        return Verdict("ask", risk, "runs code or programs on this PC" if risk == "exec" else "uses the internet")
    return Verdict("allow", risk)


def preview(name: str, args: dict[str, Any], workspace: Path) -> str:
    """What the user sees on the approval card."""
    if isinstance(args.get("code"), str) and args["code"].strip():
        body = args["code"]
    elif isinstance(args.get("path"), str):
        texts = scanned_text({"path": args["path"]}, workspace)
        body = f"# {args['path']}\n" + (texts[-1] if len(texts) > 1 else "(file not found)")
    else:
        body = json.dumps(args, indent=2, ensure_ascii=False)
    extra = {k: v for k, v in args.items() if k not in ("code", "path")}
    if extra:
        body += "\n\n# arguments: " + json.dumps(extra, ensure_ascii=False)
    return body if len(body) <= PREVIEW_CHARS else body[:PREVIEW_CHARS] + "\n[... preview cut]"


# ---------------------------------------------------------------- approvers
class Approver(Protocol):
    def open(self, request: dict[str, Any]) -> str: ...
    def wait(self, request_id: str) -> str: ...      # "once" | "always" | "deny" | "timeout"


class DenyAll:
    """Nobody is there to ask: refuse risky operations."""

    def open(self, request: dict[str, Any]) -> str:
        return "none"

    def wait(self, request_id: str) -> str:
        return "deny"


class PlanApprover:
    """Unattended project step: allow only operations approved with the plan."""

    def __init__(self, allowed: list[str]):
        self.allowed = set(allowed)
        self._pending: dict[str, str] = {}

    def open(self, request: dict[str, Any]) -> str:
        rid = uuid.uuid4().hex[:12]
        self._pending[rid] = request["name"]
        return rid

    def wait(self, request_id: str) -> str:
        return "once" if self._pending.pop(request_id, None) in self.allowed else "deny"


class ApprovalBroker:
    """Chat approvals: the agent thread waits; the user's click (an HTTP request) resolves it."""

    def __init__(self, timeout_s: float = 300.0):
        self.timeout_s = timeout_s
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}

    def open(self, request: dict[str, Any]) -> str:
        rid = "ap_" + uuid.uuid4().hex[:12]
        with self._lock:
            self._items[rid] = {**request, "id": rid, "created": time.time(), "decision": None,
                                "event": threading.Event()}
        return rid

    def wait(self, request_id: str, timeout_s: float | None = None) -> str:
        item = self._items.get(request_id)
        if not item:
            return "deny"
        item["event"].wait(self.timeout_s if timeout_s is None else timeout_s)
        with self._lock:
            self._items.pop(request_id, None)
        return item["decision"] or "timeout"

    def resolve(self, request_id: str, decision: str) -> dict[str, Any] | None:
        if decision not in ("once", "always", "deny"):
            raise ValueError("decision must be once, always or deny")
        with self._lock:
            item = self._items.get(request_id)
            if not item or item["decision"]:
                return None
            item["decision"] = decision
        item["event"].set()
        return {k: v for k, v in item.items() if k != "event"}

    def pending(self, conversation_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [{k: v for k, v in i.items() if k != "event"} for i in self._items.values()
                    if not i["decision"] and (conversation_id is None or i.get("conversation_id") == conversation_id)]
