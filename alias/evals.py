"""Eval harness (SPEC §6e.8): ``python -m alias eval evals/core.json [--runs N]``.

Runs each case N times against the real model (LM Studio, through the configured roles) in a
*sandbox*: a temporary database and vault, so evals never touch your chats or notes. Risky
operations (running code, the internet) are refused, as in an unattended project step.

A case::

    {"id": "recall-oil", "prompt": "...",
     "notes": {"03_Resources/Cars/E46.md": "..."},      # written into the sandbox vault first
     "expect_tools": ["recall"],          # all must be called successfully
     "expect_any_tools": ["recall", "read_note"],        # at least one
     "forbid_tools": ["write_file"],
     "expect_text": ["15"], "forbid_text": ["I saved"]}  # case-insensitive substrings of the reply

Every run also fails on a model error, an unbacked "I saved it" claim, or a reply that is a tool
call written out as text (the model printing JSON instead of calling the tool).
"""

from __future__ import annotations

import json
import re
import statistics
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from alias import approvals
from alias.config import Settings, data_dir, load_settings
from alias.core import build_core
from alias.db import Store
from alias.llm import ModelClient

_JSON_DUMP = re.compile(r'(<tool_call>|<\|tool_call|^\s*```(?:json)?\s*\{\s*"(?:name|tool|function)"\s*:|'
                        r'^\s*\{\s*"(?:name|tool|function|tool_name)"\s*:\s*"[a-z_]+"\s*,\s*"(?:arguments|parameters|args)")',
                        re.I | re.M)


def looks_like_json_dump(text: str) -> bool:
    """True when a reply is a tool call written out as text instead of made."""
    return bool(_JSON_DUMP.search(text or ""))


def check_run(case: dict[str, Any], message: dict[str, Any]) -> list[str]:
    """Why one run failed ([] = passed)."""
    meta = message.get("meta") or {}
    content = message.get("content") or ""
    low = content.lower()
    called = [t["name"] for t in meta.get("tools") or []]
    ok_called = {t["name"] for t in meta.get("tools") or [] if t.get("ok")}
    problems = []
    if meta.get("error"):
        problems.append(f"error {meta['error'].get('code')}: {meta['error'].get('message', '')[:120]}")
    for name in case.get("expect_tools", []):
        if name not in ok_called:
            problems.append(f"did not call {name}" if name not in called else f"{name} failed")
    any_of = case.get("expect_any_tools") or []
    if any_of and not ok_called & set(any_of):
        problems.append(f"called none of {', '.join(any_of)}")
    for name in case.get("forbid_tools", []):
        if name in called:
            problems.append(f"called {name}")
    for s in case.get("expect_text", []):
        if s.lower() not in low:
            problems.append(f"reply lacks '{s}'")
    for s in case.get("forbid_text", []):
        if s.lower() in low:
            problems.append(f"reply contains '{s}'")
    if meta.get("memory_warning"):
        problems.append("claimed a save that didn't happen")
    if looks_like_json_dump(content):
        problems.append("wrote a tool call as text")
    return problems


def run_eval(path: str | Path, runs: int | None = None, settings: Settings | None = None,
             client_factory: Callable[[str], ModelClient] = ModelClient, runtime=None,
             out: Callable[[str], None] = print, save: bool = True) -> dict[str, Any]:
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = spec["cases"]
    n = max(1, int(runs or spec.get("runs", 3)))
    base = (settings or load_settings()).model_copy(deep=True)
    base.always_allow = []                                   # nothing risky runs unattended in an eval
    chat = base.roles.get("chat")
    report: dict[str, Any] = {"file": str(path), "runs": n, "started": datetime.now().isoformat(timespec="seconds"),
                              "model": (chat.model if chat and chat.model else base.model),
                              "engine": chat.engine if chat else "lmstudio", "cases": []}
    for case in cases:
        result = {"id": case["id"], "passed": 0, "runs": [], "failures": {}}
        for i in range(n):
            # Every run gets its own sandbox: a note saved by run 1 must not turn run 2 into "already saved".
            with tempfile.TemporaryDirectory(prefix="alias-eval-", ignore_cleanup_errors=True) as tmp:
                store = Store(Path(tmp) / "eval.sqlite3")
                try:
                    core = build_core(store, Path(tmp), lambda: base, client_factory, git_exe=None, runtime=runtime)
                    core.agent.broker = approvals.PlanApprover([])   # refuse risky operations instead of waiting
                    for rel, text in (case.get("notes") or {}).items():
                        core.brain.write(rel, text, f"eval setup {case['id']}", ai_written=False, source="eval")
                    conv = store.create_conversation(title=f"eval {case['id']} #{i + 1}")
                    started = time.time()
                    message: dict[str, Any] = {}
                    for event, data in core.agent.run(conv["id"], case["prompt"]):
                        if event in ("done", "error"):
                            message = data["message"]
                finally:
                    store.close()
            problems = check_run(case, message) if message else ["no reply"]
            meta = message.get("meta") or {}
            result["runs"].append({"ok": not problems, "problems": problems, "tools": [t["name"] for t in meta.get("tools") or []],
                                   "tokens_per_s": meta.get("tokens_per_s"), "elapsed_s": round(time.time() - started, 1),
                                   "reply": (message.get("content") or "")[:300]})
            if problems:
                for p in problems:
                    result["failures"][p] = result["failures"].get(p, 0) + 1
            else:
                result["passed"] += 1
            out(f"  {case['id']} #{i + 1}: {'pass' if not problems else 'FAIL - ' + '; '.join(problems)}")
        report["cases"].append(result)
    total = sum(c["passed"] for c in report["cases"])
    speeds = [r["tokens_per_s"] for c in report["cases"] for r in c["runs"] if r["tokens_per_s"]]
    report["pass_rate"] = round(total / (n * len(cases)), 3) if cases else 0.0
    report["tokens_per_s_median"] = round(statistics.median(speeds), 1) if speeds else None
    out("")
    out(f"{'case':<28} pass")
    for c in report["cases"]:
        out(f"{c['id']:<28} {c['passed']}/{n}" + (f"   ({'; '.join(c['failures'])})" if c["failures"] else ""))
    out(f"overall {total}/{n * len(cases)} = {report['pass_rate']:.0%}"
        + (f", median {report['tokens_per_s_median']} tok/s" if speeds else ""))
    if save:
        folder = data_dir() / "evals"
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"{datetime.now():%Y%m%d_%H%M%S}_{Path(path).stem}.json"
        dest.write_text(json.dumps(report, indent=2), encoding="utf-8")
        report["saved_to"] = str(dest)
        out(f"saved {dest}")
    return report
