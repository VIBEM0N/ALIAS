"""Python Runner module: bounded execution of workspace scripts.

Uses ALIAS's own interpreter (same packages, Tkinter available). Kills the
whole process tree on timeout. Files created or changed by the run are
registered as artifacts of the current job.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from alias.artifacts import safe_join
from alias.config import console_python
from alias.modules import Result, ToolContext

OUTPUT_LIMIT = 8000
SCRATCH = ".alias_run"


def health(ctx: ToolContext) -> tuple[bool, str]:
    exe = Path(sys.executable)
    return (exe.exists(), f"Uses {exe.name} (Python {sys.version.split()[0]}).") if exe.exists() \
        else (False, "ALIAS's Python interpreter was not found.")


def _snapshot(root: Path) -> dict[str, float]:
    out = {}
    for p in root.rglob("*"):
        if p.is_file() and SCRATCH not in p.relative_to(root).parts:
            out[p.relative_to(root).as_posix()] = p.stat().st_mtime
    return out


def _tail(text: str) -> str:
    return text if len(text) <= OUTPUT_LIMIT else "[... earlier output cut]\n" + text[-OUTPUT_LIMIT:]


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        proc.kill()


def run_python(ctx: ToolContext, path: str | None = None, code: str | None = None, args: list[str] | None = None,
               stdin: str | None = None, timeout_s: int = 60) -> Result:
    if bool(path) == bool(code):
        return Result.failure("python.bad_request", "Give exactly one of 'path' or 'code'.", retriable=True)
    limit = int(ctx.module_settings.get("max_timeout_s") or 120)
    timeout_s = max(1, min(int(timeout_s or 60), limit))

    if code:
        scratch = ctx.workspace / SCRATCH
        scratch.mkdir(exist_ok=True)
        script = scratch / f"snippet_{int(time.time() * 1000)}.py"
        script.write_text(code, encoding="utf-8")
    else:
        script = safe_join(ctx.workspace, path)
        if not script.is_file():
            return Result.failure("file.not_found", f"No script '{path}' in the workspace.",
                                  "Write it with write_file first.", retriable=True)

    before = _snapshot(ctx.workspace)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    started = time.time()
    proc = subprocess.Popen([console_python(), str(script), *[str(a) for a in (args or [])]], cwd=ctx.workspace,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                            text=True, encoding="utf-8", errors="replace", creationflags=flags)
    timed_out = False
    try:
        out, err = proc.communicate(stdin, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        out, err = proc.communicate()
    elapsed = round(time.time() - started, 2)

    produced = []
    after = _snapshot(ctx.workspace)
    for rel, mtime in after.items():
        if before.get(rel) != mtime and len(produced) < 50:
            produced.append(ctx.register(ctx.workspace / rel))

    evidence = {"script": script.relative_to(ctx.workspace).as_posix(), "exit_code": proc.returncode,
                "elapsed_s": elapsed, "timed_out": timed_out, "interpreter": sys.executable}
    report = f"exit code {proc.returncode} in {elapsed}s\n--- stdout ---\n{_tail(out)}\n--- stderr ---\n{_tail(err)}"
    if timed_out:
        r = Result.failure("python.timeout", f"Script ran longer than {timeout_s}s and was stopped.\n{report}",
                           "If it opens a window or waits for input, it cannot be run here.", evidence=evidence)
        r.artifacts = produced
        return r
    if proc.returncode != 0:
        r = Result.failure("python.exit_nonzero", f"Script failed.\n{report}",
                           "Read the traceback, fix the code and run it again.", retriable=True, evidence=evidence)
        r.artifacts = produced
        return r
    return Result.success(report, produced, evidence)
