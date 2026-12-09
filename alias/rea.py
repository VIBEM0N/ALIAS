"""REA lane core (SPEC §6g): ALIAS's pinned copy of REA ("Reverse Engineer Anything").

ALIAS runs REA as an external engine, ``node runtime/rea/.../rea.mjs <command> ... --json``,
and keeps every claim tied to REA Evidence:

* **Pinned install** in ``runtime/rea`` (``REA_VERSION``); engines (Ghidra, the JADX MCP JAR)
  in ``runtime/engines``, handed to REA through its own environment variables only.
* **Static analysis only**: ``STATIC_COMMANDS`` is an explicit allowlist. Capture, observe,
  debug, Frida, adb, browser, console and setup commands are refused.
* **Authorized targets**: REA may read a path only if you added it as a target (with your
  "I own this or am authorized to inspect it" statement), or if it lies in the
  investigation's workspace (files REA extracted).
* **Evidence on disk**: every run saves REA's complete Evidence bundle plus the summary it
  printed under ``<workspace>/rea/evidence/``; the model reads summaries and pages through
  the rest with ``inspect-analysis-view``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from alias.config import APP_DIR, Settings, logs_dir
from alias.db import Store, new_id
from alias.rea_session import ReaSession, SessionError, Sessions, session_tool, split_options, tool_arguments

log = logging.getLogger("alias.rea")

REA_VERSION = "7.0.0"
REA_DIR = APP_DIR / "runtime" / "rea"
REA_SCRIPT = REA_DIR / "node_modules" / "rea-agents" / "scripts" / "rea.mjs"
ENGINES_DIR = APP_DIR / "runtime" / "engines"
EVIDENCE_DIR = "rea/evidence"                       # inside a workspace
MAX_STDOUT = 32 * 1024 * 1024
EVIDENCE_ID = re.compile(r"\bev_[0-9a-f]{16,64}\b")

# Static analysis REA can do on files at rest. Everything else (capture-*, observe-*, debug-*,
# instrument-with-frida, *-adb-*, browser/Electron targets, Rizin/Cutter consoles, environment-*,
# setup/update/uninstall/config) launches, attaches to or changes something and is refused in M5.
STATIC_COMMANDS = frozenset("""
address-to-file-offset analyze analyze-javascript-application annotate-native-function audit-release-exposure
build-reconstruction-obligation-ledger compare compare-application-versions compare-artifacts
compare-javascript-export-shapes compare-managed-members compare-source-to-bundle compare-wasm-interfaces
decode-android-resources decode-interface-builder decompile decompile-all define-native-data-types demangle-swift
evaluate-reconstruction-coverage extract-artifact extract-firmware extract-uefi-firmware function
identify-flutter-build import-managed-reconstruction import-reference-source inspect inspect-analysis-view
inspect-android-class inspect-android-jni-bindings inspect-android-method inspect-android-package inspect-api-contract
inspect-apk-signature inspect-apple-ips inspect-artifact inspect-asset-catalog inspect-binary-hardening
inspect-binary-layout inspect-byte-entropy inspect-dart-aot inspect-deb-package inspect-desktop-application
inspect-devicetree inspect-dwarf-units inspect-electron-fuses inspect-elf-debug-link inspect-elf-dependencies
inspect-elf-notes inspect-elf-unwind-ranges inspect-erlang-beam inspect-esp-nvs inspect-evidence-bundle
inspect-evm-interface inspect-firmware-regions inspect-firmware-vector-table inspect-go-binary inspect-gpu-code-objects
inspect-il2cpp-metadata inspect-kernel-build-config inspect-kernel-module inspect-keyed-archive inspect-labview-artifact
inspect-macho inspect-macho-function-starts inspect-managed-artifact inspect-managed-members
inspect-managed-native-boundaries inspect-maven-gradle-metadata inspect-model-artifact inspect-native-api
inspect-native-data-type inspect-native-dispatch-metadata inspect-native-exports inspect-native-initializers
inspect-native-instruction inspect-native-load-image inspect-ntfs-journal inspect-nuget-nupkg inspect-oci-image-layout
inspect-packet-capture inspect-packet-fields inspect-pcap-capture inspect-pe-certificates inspect-pe-imports
inspect-pe-load-config inspect-pe-overlay inspect-pe-resources inspect-pe-unwind-ranges inspect-playwright-trace
inspect-plist inspect-python-pyc inspect-recorded-crash inspect-rust-binary inspect-signature inspect-sqlite-database
inspect-uefi-firmware inspect-uefi-nvram inspect-v8-code-cache inspect-vsix-package inspect-wasm-artifact
inspect-web-network-capture inspect-windows-shortcut inspect-with-objdump inspect-yara-matches list-procedures
match-native-functions procedure-references project-android-application-graph project-apple-application-graph
project-harmony-application-graph project-managed-application-graph read-bytes recover-javascript-sources
resolve-native-call-targets search search-android-classes search-bytes trace trace-android-references
trace-application-feature trace-dylib-resolution trace-javascript-semantics trace-native-values
verify-managed-native-boundaries xrefs
""".split())

ABS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
OUTPUT_OPTION = re.compile(r"(?i)output|directory|destination|^out$|^dest")


class ReaError(ValueError):
    """A request ALIAS refuses before REA runs (not allowed, not authorized, bad arguments)."""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


@dataclass
class ReaCall:
    command: str
    ok: bool
    data: Any = None                           # parsed stdout JSON
    error: dict[str, Any] | None = None        # {code, message, failure_kind, retry, remediation, category}
    exit_code: int | None = None
    elapsed_s: float = 0.0
    stderr: str = ""
    timed_out: bool = False
    evidence_files: list[Path] = field(default_factory=list)
    via: str = "cli"                           # "session": answered by the investigation's live REA session
    opened_s: float = 0.0                      # > 0: this call opened the target, and included Ghidra's first analysis

    @property
    def blocked(self) -> bool:
        """REA could not run this for want of an engine/provider: report BLOCKED, don't guess."""
        return bool(self.error) and (self.error.get("code") in ("provider_unavailable", "rea.not_installed")
                                     or self.error.get("category") == "unavailable")


def camel_to_kebab(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: "-" + m.group(1).lower(), name)


def evidence_ids(text: str) -> set[str]:
    return set(EVIDENCE_ID.findall(text or ""))


def file_sha256(path: Path, limit: int | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        read = 0
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
            read += len(chunk)
            if limit and read >= limit:
                break
    return h.hexdigest()


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        proc.kill()


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def normalize_error(data: Any, stderr: str, exit_code: int | None) -> dict[str, Any]:
    """REA's failure JSON in one shape: keep its code, failure_kind, retry and remediation."""
    if isinstance(data, dict) and (data.get("error") or data.get("code")):
        details = data.get("details") or {}
        remediation = data.get("remediation")
        if isinstance(remediation, dict):
            remediation = remediation.get("action") or json.dumps(remediation)[:400]
        out = {"code": str(data.get("code") or "rea_error"),
               "message": str(data.get("message") or data.get("error") or "REA reported an error."),
               "category": data.get("category") or "",
               "failure_kind": details.get("failure_kind") or "",
               "retry": data.get("retry") or ("retryable" if data.get("retryable") else ""),
               "remediation": remediation or ""}
        rejections = details.get("rejections") or []
        if rejections:
            out["missing"] = [{"provider": r.get("provider_id"), "reason": r.get("reason") or r.get("code")}
                              for r in rejections[:6]]
        if data.get("fieldErrors"):
            out["field_errors"] = [f"{e.get('path')}: {e.get('message')}" for e in data["fieldErrors"][:6]]
        return out
    tail = (stderr or "").strip()[-600:]
    return {"code": "rea_failed", "message": f"REA exited with code {exit_code}." + (f" {tail}" if tail else ""),
            "category": "", "failure_kind": "", "retry": "", "remediation": "See logs/worker_latest.log."}


GHIDRA_MIN_JAVA = 25                      # Ghidra 12.x refuses older JDKs ("needs a 64-bit full JDK 25 or newer")


def _program_files_roots() -> list[Path]:
    roots = []
    for var in ("ProgramFiles", "ProgramW6432"):
        base = os.environ.get(var)
        if base:
            roots += [Path(base) / v for v in ("Java", "Eclipse Adoptium", "Microsoft", "Zulu", "Amazon Corretto",
                                               "BellSoft", "Semeru")]
    roots.append(Path.home() / ".jdks")
    return list(dict.fromkeys(roots))


def java_major(home: Path) -> int | None:
    """The major version of the JDK at ``home`` (from its ``release`` file), or None if it isn't one."""
    exe = home / "bin" / ("java.exe" if os.name == "nt" else "java")
    try:
        if not exe.is_file():
            return None
        text = (home / "release").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r'^JAVA_VERSION="?(\d+)(?:\.(\d+))?', text, re.M)
    if not m:
        return None
    major = int(m.group(1))
    return int(m.group(2) or 0) if major == 1 else major          # "1.8.0_481" is Java 8


def find_java_home(current: str, roots: list[Path], minimum: int = GHIDRA_MIN_JAVA) -> Path | None:
    """The JDK REA's Ghidra should use: JAVA_HOME if it is new enough, else the newest one found in ``roots``.

    Only REA's own environment gets it; the system JAVA_HOME is left as it is.
    """
    if current.strip():
        home = Path(current.strip().strip('"'))
        if (java_major(home) or 0) >= minimum:
            return home
    found = []
    for root in roots:
        try:
            children = [c for c in root.iterdir() if c.is_dir()]
        except OSError:
            continue
        for c in children:
            major = java_major(c)
            if major and major >= minimum:
                found.append((major, c.name, c))
    return max(found)[2] if found else None


class Rea:
    """ALIAS's REA service: install/engine status, bounded runs, the catalogue, targets, Evidence."""

    def __init__(self, store: Store, data_root: Path, get_settings: Callable[[], Settings],
                 command: list[str] | None = None, engines_dir: Path = ENGINES_DIR, session_log: Path | None = None):
        self.store = store
        self.data_root = Path(data_root)
        self.get_settings = get_settings
        self._command = command                  # tests: a fake REA, e.g. [python, fake_rea.py]
        self.engines_dir = Path(engines_dir)
        self.session_log = session_log
        self.java_roots: list[Path] = [self.engines_dir, *_program_files_roots()]   # where to look for a JDK 25+
        self._lock = threading.Lock()
        self._catalog: list[dict[str, Any]] | None = None
        self._schemas: dict[str, dict[str, Any]] = {}
        self._doctor: tuple[float, dict[str, Any]] | None = None
        self.sessions = Sessions(self._new_session, lambda: float(self.get_settings().rea_session_idle_s))

    def _new_session(self) -> ReaSession:
        base = self.base_command()
        if base is None:
            raise SessionError(self.installed()[1])
        env = self.env()
        # Ghidra's import + analysis of a big raw image runs far past REA's default 330 s startup limit.
        env["REA_GHIDRA_STARTUP_TIMEOUT_MS"] = str(int(self.get_settings().rea_open_timeout_s) * 1000)
        session = ReaSession(base, env, self.data_root, self.session_log or logs_dir() / "rea_session.log")
        session.engines = self._engine_key()
        return session

    def _engine_key(self) -> tuple[str, str, str]:
        return str(self.ghidra_dir() or ""), str(self.jadx_jar() or ""), str(self.java_home() or "")

    # ------------------------------------------------------------ install and engines
    def base_command(self) -> list[str] | None:
        if self._command is not None:
            return list(self._command)
        if os.environ.get("ALIAS_REA", "").lower() == "none":
            return None
        node = shutil.which("node")
        if not node or not REA_SCRIPT.is_file():
            return None
        return [node, str(REA_SCRIPT)]

    def installed(self) -> tuple[bool, str]:
        if self._command is not None:
            return True, "REA (test double)."
        if os.environ.get("ALIAS_REA", "").lower() == "none":
            return False, "REA is switched off (ALIAS_REA=none)."
        if not shutil.which("node"):
            return False, "Node.js is not installed (REA needs Node 22.23+, 24.22+ or 26.12+)."
        if not REA_SCRIPT.is_file():
            return False, f"REA {REA_VERSION} is not installed in {REA_DIR}."
        try:
            version = json.loads((REA_SCRIPT.parent.parent / "package.json").read_text(encoding="utf-8"))["version"]
        except Exception:
            version = "?"
        if version != REA_VERSION:
            return False, f"runtime\\rea holds REA {version}; ALIAS is pinned to {REA_VERSION}."
        return True, f"REA {REA_VERSION}"

    def ghidra_dir(self) -> Path | None:
        configured = self.get_settings().rea_ghidra_dir.strip()
        if configured.lower() == "none":
            return None
        candidates = [Path(configured)] if configured else sorted(self.engines_dir.glob("ghidra_*"), reverse=True)
        for c in candidates:
            if (c / "support" / ("analyzeHeadless.bat" if os.name == "nt" else "analyzeHeadless")).is_file():
                return c
        return None

    def jadx_jar(self) -> Path | None:
        configured = self.get_settings().rea_jadx_jar.strip()
        if configured.lower() == "none":
            return None
        candidates = [Path(configured)] if configured else sorted((self.engines_dir / "jadx").glob("jadx-headless-mcp-*.jar"))
        return next((c for c in candidates if c.is_file()), None)

    def java_home(self) -> Path | None:
        """A JDK new enough for Ghidra (``GHIDRA_MIN_JAVA``): JAVA_HOME if it qualifies, else the newest found."""
        return find_java_home(os.environ.get("JAVA_HOME", ""), self.java_roots)

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("GHIDRA_INSTALL_DIR", "REA_JADX_MCP_JAR")}
        ghidra, jadx = self.ghidra_dir(), self.jadx_jar()
        if ghidra:
            env["GHIDRA_INSTALL_DIR"] = str(ghidra)
            java = self.java_home()
            if java:            # REA's process only: an older JDK in the system JAVA_HOME stops Ghidra from starting
                env["JAVA_HOME"] = str(java)
                path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
                env[path_key] = str(java / "bin") + os.pathsep + env.get(path_key, "")
        if jadx:
            env["REA_JADX_MCP_JAR"] = str(jadx)
        env["REA_CLI_RETAINED_EVIDENCE_BYTES"] = "0"       # ALIAS keeps Evidence itself, in the workspace
        env.setdefault("NO_COLOR", "1")
        return env

    # ------------------------------------------------------------ running REA
    def call(self, command: str, positionals: list[str] | None = None, options: dict[str, Any] | None = None,
             timeout_s: float | None = None, cwd: Path | None = None) -> ReaCall:
        """Run one REA command and parse its JSON. Never raises for REA's own failures."""
        base = self.base_command()
        if base is None:
            ok, why = self.installed()
            return ReaCall(command, False, error={"code": "rea.not_installed", "message": why, "category": "unavailable",
                                                  "failure_kind": "", "retry": "",
                                                  "remediation": "Run scripts\\install_rea_engines.ps1 -Rea, "
                                                                 "or see the Reverse engineering page."})
        argv = [*base, command, *[str(p) for p in (positionals or [])]]
        for key, value in (options or {}).items():
            if value is None or value is False:
                continue
            flag = "--" + (key if "_" in key or "-" in key else camel_to_kebab(key))
            if value is True:
                argv.append(flag)
            else:
                argv += [flag, value if isinstance(value, str) else json.dumps(value)]
        argv.append("--json")
        timeout = float(timeout_s or self.get_settings().rea_timeout_s)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        started = time.time()
        log.info("REA %s (%d args)", command, len(argv) - len(base) - 1)
        proc = subprocess.Popen(argv, cwd=str(cwd or self.data_root), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=self.env(), creationflags=flags)
        timed_out = False
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            out, err = proc.communicate()
        elapsed = round(time.time() - started, 2)
        text = out[:MAX_STDOUT].decode("utf-8", errors="replace").strip()
        stderr = err.decode("utf-8", errors="replace")[-4000:]
        try:
            data = json.loads(text) if text else None
        except json.JSONDecodeError:
            data = None
        if timed_out:
            return ReaCall(command, False, data, {"code": "rea.timeout", "message": f"REA ran longer than {int(timeout)} s "
                                                  "and was stopped.", "category": "timeout", "failure_kind": "",
                                                  "retry": "", "remediation": "Narrow the request (one function, a "
                                                  "smaller view) or raise rea_timeout_s in settings."},
                           proc.returncode, elapsed, stderr, True)
        if proc.returncode == 0 and data is not None and not (isinstance(data, dict) and "error" in data
                                                              and "evidence_id" not in data):
            return ReaCall(command, True, data, None, 0, elapsed, stderr)
        return ReaCall(command, False, data, normalize_error(data, stderr or text, proc.returncode),
                       proc.returncode, elapsed, stderr)

    # ------------------------------------------------------------ status
    def doctor(self, refresh: bool = False) -> dict[str, Any]:
        """REA's own readiness report, condensed for the UI and the planner (cached for a minute)."""
        with self._lock:
            if self._doctor and not refresh and time.time() - self._doctor[0] < 60:
                return self._doctor[1]
        ok, version = self.installed()
        status: dict[str, Any] = {"installed": ok, "version": version, "pinned": REA_VERSION,
                                  "ghidra": str(self.ghidra_dir() or ""), "jadx": str(self.jadx_jar() or ""),
                                  "java": str(self.java_home() or ""), "engines": {}, "problems": []}
        if status["ghidra"] and not status["java"]:
            status["problems"].append(f"Ghidra needs a 64-bit JDK {GHIDRA_MIN_JAVA} or newer; none was found "
                                      "(JAVA_HOME or Program Files).")
        if ok:
            call = self.call("doctor", timeout_s=120)
            report = call.data if isinstance(call.data, dict) else {}
            for p in report.get("providerInspections") or []:
                bad = [c for c in p.get("checks") or [] if not c.get("ok")]
                status["engines"][p.get("id")] = {
                    "available": bool(p.get("available")), "version": p.get("providerVersion"),
                    "detail": (bad[0].get("detail") or bad[0].get("code") or "") if bad else "ready",
                    "fix": (bad[0].get("remediation") or "") if bad else ""}
            for c in report.get("checks") or []:
                # client registrations and skills belong to other tools (Claude Code, Codex...): not ours to judge
                if not c.get("ok") and c.get("classification") == "missing_analysis_engine":
                    continue
                if not c.get("ok") and not str(c.get("name", "")).startswith(("registration:", "skill:")):
                    status["problems"].append({"name": c.get("name"), "detail": c.get("detail") or "",
                                               "fix": c.get("remediation") or ""})
            if not report:
                status["problems"].append({"name": "doctor", "detail": (call.error or {}).get("message", "no report"),
                                           "fix": ""})
        status["ready"] = ok and not status["problems"]
        with self._lock:
            self._doctor = (time.time(), status)
        return status

    def engine_summary(self) -> str:
        d = self.doctor()
        if not d["installed"]:
            return f"REA is NOT available: {d['version']}"
        names = {"ghidra": "Ghidra (native EXE/DLL, ROMs, firmware)", "jadx": "JADX (Android APKs)"}
        lines = [f"{d['version']} is installed. Built in, no engine needed: archives and folders "
                 "(inspect-artifact, extract-artifact), .NET assemblies, JavaScript/Electron apps, SQLite."]
        for key, label in names.items():
            e = d["engines"].get(key, {})
            lines.append(f"- {label}: " + ("available" if e.get("available") else
                                           f"NOT available ({e.get('detail', 'not configured')})"))
        return "\n".join(lines)

    # ------------------------------------------------------------ catalogue (deferred tool loading)
    def catalog(self) -> list[dict[str, Any]]:
        """REA's command list (from ``rea --llms``), cached per version in data/rea/."""
        if self._catalog is not None:
            return self._catalog
        cache = self.data_root / "rea" / f"catalog-{REA_VERSION}.json"
        if cache.is_file() and self._command is None:
            try:
                self._catalog = json.loads(cache.read_text(encoding="utf-8"))
                return self._catalog
            except Exception:
                pass
        base = self.base_command()
        if base is None:
            return []
        try:
            text = subprocess.run([*base, "--llms"], capture_output=True, timeout=120, env=self.env(),
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.decode("utf-8", "replace")
        except Exception as exc:
            log.warning("REA catalogue unavailable: %s", exc)
            return []
        rows = []
        for m in re.finditer(r"^\|\s*`rea ([a-z0-9-]+)([^`]*)`\s*\|\s*(.*?)\s*\|\s*$", text, re.M):
            rows.append({"command": m.group(1), "usage": f"rea {m.group(1)}{m.group(2)}".strip(),
                         "description": m.group(3).replace("\\|", "|"), "allowed": m.group(1) in STATIC_COMMANDS})
        if rows and self._command is None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(rows), encoding="utf-8")
        self._catalog = rows
        return rows

    def schema(self, command: str) -> dict[str, Any]:
        if command not in self._schemas:
            call = self.call(command, options={"schema": True}, timeout_s=60)
            data = call.data if isinstance(call.data, dict) else {}
            self._schemas[command] = {"args": data.get("args") or {}, "options": data.get("options") or {}}
        return self._schemas[command]

    def find(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 1]
        scored = []
        for row in self.catalog():
            if not row["allowed"]:
                continue
            name, desc = row["command"].replace("-", " "), row["description"].lower()
            score = sum(3 * (w in name) + (w in desc) for w in words)
            if score:
                scored.append((score, row))
        scored.sort(key=lambda x: (-x[0], len(x[1]["command"])))
        out = []
        for i, (_, row) in enumerate(scored[:max(1, min(limit, 10))]):
            item = {"command": row["command"], "usage": row["usage"], "description": row["description"][:300]}
            if i < 3:                                     # exact options for the best matches only
                opts = self.schema(row["command"]).get("options", {}).get("properties", {})
                item["options"] = {camel_to_kebab(k): (v.get("description") or v.get("type") or "")[:160]
                                   for k, v in list(opts.items())[:12] if k not in ("detail", "evidence_output")}
            out.append(item)
        return out

    # ------------------------------------------------------------ targets (your authorization)
    def add_target(self, path: str, statement: str, source: str = "path") -> dict[str, Any]:
        p = Path(path.strip().strip('"')).expanduser()
        if not p.is_absolute():
            raise ReaError("rea.bad_target", "Give the full path, e.g. C:\\Program Files\\App\\app.exe.")
        if not p.exists():
            raise ReaError("rea.bad_target", f"Nothing exists at {p}.")
        if not statement.strip():
            raise ReaError("rea.not_authorized", "Confirm that you own this program or are authorized to inspect it.")
        p = p.resolve()
        existing = self.store.rows("SELECT * FROM rea_targets WHERE lower(path)=lower(?)", (str(p),))
        if existing:
            return existing[0]
        kind = "folder" if p.is_dir() else "file"
        size = p.stat().st_size if p.is_file() else sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        sha = file_sha256(p) if p.is_file() else ""
        tid = new_id("t")
        self.store.run("INSERT INTO rea_targets (id, path, name, kind, size, sha256, statement, source, created_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?)", (tid, str(p), p.name, kind, size, sha, statement.strip()[:500],
                                                     source, time.time()))
        return self.target(tid)

    def target(self, tid: str) -> dict[str, Any] | None:
        rows = self.store.rows("SELECT * FROM rea_targets WHERE id=?", (tid,))
        return rows[0] if rows else None

    def targets(self) -> list[dict[str, Any]]:
        return self.store.rows("SELECT t.*, (SELECT COUNT(*) FROM projects p WHERE p.target_id=t.id) AS investigations "
                               "FROM rea_targets t ORDER BY created_at DESC")

    def remove_target(self, tid: str) -> bool:
        return bool(self.store.run("DELETE FROM rea_targets WHERE id=?", (tid,)))

    def authorized(self, path: Path, workspace: Path | None) -> bool:
        """Path may be read by REA: an authorized target (or inside a folder target), or in the workspace."""
        if workspace is not None and _inside(path, workspace):
            return True
        for t in self.store.rows("SELECT path, kind FROM rea_targets"):
            root = Path(t["path"])
            try:
                if path.resolve() == root.resolve() or (t["kind"] == "folder" and _inside(path, root)):
                    return True
            except OSError:
                continue
        return False

    def resolve_target(self, target: str, workspace: Path | None) -> Path:
        """A target id, an absolute path, or a path relative to the workspace."""
        target = (target or "").strip().strip('"')
        if not target:
            raise ReaError("rea.bad_target", "Say which target to analyze.", "Pass the target's path or id.")
        row = self.target(target) if target.startswith("t_") else None
        if row:
            return Path(row["path"])
        p = Path(target)
        if not p.is_absolute():
            if workspace is None:
                raise ReaError("rea.bad_target", f"'{target}' is not a full path.")
            p = workspace / target
        if not self.authorized(p, workspace):
            raise ReaError("rea.not_authorized", f"{p} is not an authorized REA target.",
                           "Only programs the user owns or is authorized to inspect can be analyzed. Ask the user to "
                           "add it on the Reverse engineering page, where they confirm that.")
        return p

    # ------------------------------------------------------------ analysis runs with Evidence on disk
    def run(self, command: str, target: str | None, workspace: Path, args: dict[str, Any] | None = None,
            options: dict[str, Any] | None = None) -> ReaCall:
        """One allowed static command against an authorized target, Evidence saved in the workspace."""
        command = (command or "").strip().lower().removeprefix("rea ").strip()
        if command not in STATIC_COMMANDS:
            known = any(r["command"] == command for r in self.catalog())
            raise ReaError("rea.not_allowed" if known else "rea.unknown_command",
                           f"'{command}' is {'not a static analysis command' if known else 'not an REA command'}.",
                           "ALIAS runs only static REA analysis (nothing is launched, attached or debugged). "
                           "Use rea_find_tools to find the right command.")
        schema = self.schema(command)
        arg_names = list((schema.get("args") or {}).get("properties", {}))
        opt_names = set((schema.get("options") or {}).get("properties", {}))
        args = dict(args or {})
        options = {k: v for k, v in (options or {}).items() if k not in ("detail", "evidence_output", "evidence-output",
                                                                         "json", "format", "schema")}
        path_arg = None
        if target:
            path_arg = next((a for a in arg_names if "path" in a.lower() or a.lower() in ("root", "target")),
                            arg_names[0] if arg_names else None)
            if path_arg:
                args.setdefault(path_arg, str(self.resolve_target(target, workspace)))
        missing = [a for a in (schema.get("args") or {}).get("required", []) if a not in args]
        if missing:
            raise ReaError("rea.bad_arguments", f"'{command}' needs: {', '.join(missing)}.",
                           "Pass the target, and other positional values in 'args'.")
        for key, value in [*args.items(), *options.items()]:            # every path REA would touch
            for s in ([value] if isinstance(value, str) else []):
                if ABS_PATH.match(s) or (OUTPUT_OPTION.search(key) and key in options):
                    p = Path(s) if ABS_PATH.match(s) else workspace / s
                    if OUTPUT_OPTION.search(key) and key in options:
                        if not _inside(p, workspace):
                            raise ReaError("rea.bad_arguments", f"'{key}' must point inside the workspace.")
                        options[key] = str(p)
                    elif not self.authorized(p, workspace):
                        raise ReaError("rea.not_authorized", f"{p} is not an authorized REA target.",
                                       "Ask the user to add it on the Reverse engineering page.")
        positionals = [args[a] for a in arg_names if a in args]

        folder = workspace / EVIDENCE_DIR
        folder.mkdir(parents=True, exist_ok=True)
        if path_arg and path_arg in args and self.get_settings().rea_sessions:
            routed = self._run_in_session(command, str(args[path_arg]),
                                          {k: v for k, v in args.items() if k != path_arg}, options, folder)
            if routed is not None:
                return routed
        stem = _next_stem(folder, command)
        bundle = folder / f"{stem}.json"
        evidence_out = "evidence_output" in opt_names or "evidenceOutput" in opt_names
        if evidence_out:                     # REA returns complete Evidence if it fits ~32 KB, else its summary
            options["evidence_output"] = str(bundle)
        options["no-retain"] = True
        result = self.call(command, positionals, options, cwd=workspace)
        summary = folder / f"{stem}.{'summary' if evidence_out else 'result'}.json"
        if result.data is not None or result.error:
            summary.write_text(json.dumps(result.data if result.data is not None else {"error": result.error},
                                          ensure_ascii=False), encoding="utf-8")
            result.evidence_files.append(summary)
        if bundle.is_file():
            result.evidence_files.insert(0, bundle)
        return result

    def _run_in_session(self, command: str, path: str, fields: dict[str, Any], options: dict[str, Any],
                        folder: Path) -> ReaCall | None:
        """Run a command on the target held open by this process's REA session (alias/rea_session.py).

        Returns None when the command isn't one a session runs (or no session can start): the CLI runs it."""
        settings = self.get_settings()
        if _is_archive(path):
            # An archive isn't a program: the CLI reads it quickly, and opening it in the session would close the
            # analyzed program (live: a zipped 16 MB GBA ROM opened 3 times, each costing a 9-minute re-analysis of the ROM).
            return None
        load, rest = split_options(options)
        current = self.sessions.current
        if current is not None and getattr(current, "engines", None) != self._engine_key():
            self.sessions.close()                      # engines changed (installed, moved, hidden): start afresh
        try:
            session = self.sessions.get()
            tools = session.tools()
        except SessionError as exc:
            log.warning("REA session unavailable, running %s through the CLI: %s", command, exc)
            self.sessions.drop()
            return None
        tool = session_tool(command, rest, tools)
        if tool is None:
            return None
        try:
            arguments = tool_arguments(tool, command, {**fields, **rest}, tools[tool])
        except ValueError as exc:
            raise ReaError("rea.bad_arguments", f"Not accepted: {exc}.",
                           "Pass the fields listed (the same values, any spelling).") from exc
        started = time.time()
        opened_s = 0.0
        files: list[Path] = []
        key = (_identity(path), tuple(sorted(load.items())))
        if (session.target not in (None, key) and session.analyzed
                and getattr(session, "analysis_s", 0.0) >= KEEP_ANALYZED_S and _small(path)):
            # Live: the model opened a 300-byte side file, which closed the 16 MB ROM; the next ROM command then
            # re-ran the 9-minute analysis. A small file costs the CLI little, so the session keeps the big one.
            log.info("REA session: %s runs through the CLI, keeping the analyzed target open", path)
            return None
        try:
            if session.target != key:
                if session.target is not None:
                    session.call_tool("close_binary", {}, 300)
                    session.target = None
                log.info("REA session: opening %s %s (the first analysis of a big target can take many minutes)",
                         path, load)
                ok, data = session.open(path, load, float(settings.rea_open_timeout_s), key=key)
                opened_s = round(time.time() - started, 2)
                f = folder / f"{_next_stem(folder, 'open-binary')}{'' if ok else '.result'}.json"
                f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                files.append(f)
                if not ok:
                    return ReaCall(command, False, data, normalize_error(data, "", None), 1, opened_s,
                                   evidence_files=files, via="session", opened_s=opened_s)
                log.info("REA session: %s is open after %.0f s", path, opened_s)
            # open_binary only binds the target: Ghidra imports and analyzes it on the first command after it
            # (a 16 MB GBA ROM: open 1 s, then list_procedures 541 s, then read_bytes < 0.1 s).
            first = not session.analyzed
            timeout = max(settings.rea_timeout_s, settings.rea_open_timeout_s) if first else settings.rea_timeout_s
            ok, data = session.call_tool(tool, arguments, float(timeout))
            if ok:
                session.analyzed = True
            if first:
                opened_s = opened_s or 0.01
                if ok:
                    session.analysis_s = round(time.time() - started, 2)
                log.info("REA session: first command on %s (%s) took %.0f s", path, tool, time.time() - started)
        except SessionError as exc:
            self.sessions.drop()                       # its state is unknown: the next call starts afresh
            timed_out = "did not answer" in str(exc)
            return ReaCall(command, False, None, {
                "code": "rea.timeout" if timed_out else "rea.session_failed", "message": str(exc),
                "category": "timeout" if timed_out else "", "failure_kind": "", "retry": "",
                "remediation": "Narrow the request, or run it again: ALIAS then starts a new REA session, "
                               "which analyzes the target again. See logs/rea_session.log."},
                None, round(time.time() - started, 2), timed_out=timed_out, evidence_files=files, via="session",
                opened_s=opened_s)
        stem = _next_stem(folder, command)
        f = folder / f"{stem}.json" if ok else folder / f"{stem}.result.json"
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        files.append(f)
        return ReaCall(command, ok, data, None if ok else normalize_error(data, "", None), 0 if ok else 1,
                       round(time.time() - started, 2), evidence_files=files, via="session", opened_s=opened_s)


LEDGER = "ledger.jsonl"          # in the Evidence folder: one line per rea_run (what ran, which files it saved)


def record_call(folder: Path, command: str, args: Any, options: Any, ok: bool, files: list[str],
                target: str = "") -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        rest = {k: v for k, v in (options or {}).items() if k not in GBA_LOAD} if isinstance(options, dict) else {}
        line = {"at": round(time.time(), 2), "command": command, "target": target,
                "args": args if isinstance(args, dict) else {},
                "options": rest, "ok": bool(ok), "files": files}
        with open(folder / LEDGER, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("REA ledger: %s", exc)


def read_ledger(folder: Path, since: float = 0.0) -> list[dict[str, Any]]:
    try:
        lines = (folder / LEDGER).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and float(entry.get("at") or 0) >= since:
            out.append(entry)
    return out


KEEP_ANALYZED_S = 120.0          # an open target whose analysis took this long isn't closed for a small file
SMALL_FILE = 1024 * 1024
_identities: dict[tuple, str] = {}


ARCHIVE_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\x1f\x8b", b"BZh",
                 b"\xfd7zXZ\x00")


def _is_archive(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return False
    return any(head.startswith(m) for m in ARCHIVE_MAGIC)


def _small(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) < SMALL_FILE
    except OSError:
        return False


def _identity(path: str) -> str:
    """What a session has open: the file's SHA-256 (an identical copy at another path is the same program,
    live: rom/X.gba and extract/X.gba each cost a 9-minute analysis), else the normalized path."""
    norm = os.path.normcase(os.path.abspath(path))
    try:
        st = os.stat(path)
    except OSError:
        return norm
    if not os.path.isfile(path):
        return norm
    stamp = (norm, st.st_size, st.st_mtime_ns)
    if stamp not in _identities:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        _identities[stamp] = "sha256:" + h.hexdigest()
    return _identities[stamp]


def _next_stem(folder: Path, name: str) -> str:
    """'NNN-name': the next number in the Evidence folder that no file uses yet."""
    n = len(list(folder.glob("*.json"))) + 1
    while any(folder.glob(f"{n:03d}-*")):
        n += 1
    return f"{n:03d}-{name}"


# ---------------------------------------------------------------- headerless images
GBA_LOAD = {"target-format": "raw-binary", "architecture": "arm", "entry-point": "0x08000000"}


def raw_load_options(path: Path) -> dict[str, str] | None:
    """REA options to load a headerless image REA can't detect by itself, or None.

    A GBA cartridge ROM: the Nintendo logo starts at 0x04 (24 FF AE 51) and 0xB2 holds 0x96; the cartridge is
    mapped at 0x08000000, where execution starts. Opening it needs the raw-ARM patch (install_rea_engines.ps1)."""
    try:
        if not path.is_file() or not 192 <= path.stat().st_size <= 64 * 1024 * 1024:
            return None
        with open(path, "rb") as f:
            head = f.read(192)
    except OSError:
        return None
    if head[4:8] == b"\x24\xff\xae\x51" and head[0xB2] == 0x96:
        return dict(GBA_LOAD)
    return None


GBA_REGIONS = {"E": "USA/English", "P": "Europe", "J": "Japan", "D": "Germany", "F": "France", "I": "Italy",
               "S": "Spain", "K": "Korea"}


def gba_header(path: Path) -> dict[str, Any] | None:
    """A GBA cartridge header read directly, or None if the file isn't one.

    REA's inspect-artifact can't read headerless images (live: "unsupported binary format" on a raw .gba), so
    ALIAS reads the 192-byte header itself: no analysis is started."""
    if raw_load_options(path) is None:
        return None
    try:
        with open(path, "rb") as f:
            head = f.read(0xC0)
    except OSError:
        return None
    word = int.from_bytes(head[0:4], "little")
    entry = None
    if word >> 24 == 0xEA:                                   # ARM "B" (always): the jump to the start code
        offset = word & 0xFFFFFF
        if offset & 0x800000:
            offset -= 1 << 24
        entry = 0x08000000 + 8 + offset * 4
    game_code = head[0xAC:0xB0].decode("ascii", "replace")
    expected = (-sum(head[0xA0:0xBD]) - 0x19) & 0xFF
    return {
        "title": head[0xA0:0xAC].rstrip(b"\0").decode("ascii", "replace"),
        "game_code": game_code,
        "region": GBA_REGIONS.get(game_code[3:4], "unknown"),
        "maker_code": head[0xB0:0xB2].decode("ascii", "replace"),
        "version": head[0xBC],
        "header_checksum": f"0x{head[0xBD]:02X}",
        "header_checksum_ok": head[0xBD] == expected,
        "nintendo_logo_present": True,
        "rom_size_bytes": path.stat().st_size,
        "mapped_at": "0x08000000",
        "first_instruction": f"0x{word:08X}",
        "start_code_address": f"0x{entry:08X}" if entry is not None else None,
        "load_options": dict(GBA_LOAD),
    }


def extracted_images(workspace: Path, limit: int = 4) -> list[str]:
    """Workspace paths of headerless images ALIAS recognizes (GBA ROMs), one per distinct content."""
    seen: set[str] = set()
    found: list[str] = []
    try:
        files = sorted(p for p in workspace.rglob("*") if p.is_file() and EVIDENCE_DIR.split("/")[0] not in
                       p.relative_to(workspace).parts[:1] and ".alias_run" not in p.parts)
    except OSError:
        return []
    for p in files[:2000]:
        if raw_load_options(p) is None:
            continue
        ident = _identity(str(p))
        if ident in seen:
            continue
        seen.add(ident)
        found.append(p.relative_to(workspace).as_posix())
        if len(found) >= limit:
            break
    return found


RAW_IMAGE_RULES = """Headerless images (game ROMs, firmware dumps) have no header REA can read: pass the load options on EVERY native command (list-procedures, decompile, function, xrefs, search, read-bytes, search-bytes, inspect), e.g. a GBA ROM: options {"target-format": "raw-binary", "architecture": "arm", "entry-point": "0x08000000"}. Run them on the ROM itself (for an archive target: the ROM extracted into the workspace), never on the archive. The investigation keeps one live REA session: the first native command opens and analyzes the ROM once (a 16 MB ROM takes about 10 minutes), and later commands on it answer in seconds.
GBA facts: code is mostly Thumb. Memory map: 0x02000000 EWRAM (256 KB), 0x03000000 IWRAM (32 KB), 0x04000000 I/O registers (0x04000000 DISPCNT, 0x04000004 DISPSTAT, 0x04000130 KEYINPUT, 0x040000B0.. DMA, 0x04000060.. sound, 0x04000200 IE, 0x04000202 IF), 0x05000000 palette RAM, 0x06000000 VRAM, 0x07000000 OAM, 0x08000000 cartridge ROM. A 0x08xxxxxx word in a literal pool is a pointer you can follow; a 0x02/0x03xxxxxx word is a RAM address (its contents exist only at run time). Games often store text in their own character encoding, not ASCII: an ASCII search with 0 hits does not mean the text or table is absent. Find tables through the code that uses them (decompile a function, follow its pointers, xrefs to the address, then read-bytes the table) and through pointer tables (search-bytes for the little-endian 4-byte pointer)."""


# ---------------------------------------------------------------- picking a running program
def running_programs(limit: int = 400) -> list[dict[str, Any]]:
    """Running programs this user can see, with the executable on disk. Only the image path is
    queried (PROCESS_QUERY_LIMITED_INFORMATION); nothing is attached to or read from memory."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes as wt
    k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
    pids = (wt.DWORD * 4096)()
    needed = wt.DWORD()
    if not psapi.EnumProcesses(ctypes.byref(pids), ctypes.sizeof(pids), ctypes.byref(needed)):
        return []
    seen: dict[str, dict[str, Any]] = {}
    me = os.getpid()
    for pid in pids[: needed.value // ctypes.sizeof(wt.DWORD)]:
        if not pid or pid == me:
            continue
        handle = k32.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                path = buf.value
                key = path.lower()
                if key.startswith(os.environ.get("SystemRoot", r"C:\Windows").lower() + "\\"):
                    continue                                    # Windows' own processes are not targets
                entry = seen.setdefault(key, {"path": path, "name": Path(path).name, "pids": []})
                entry["pids"].append(pid)
        finally:
            k32.CloseHandle(handle)
    return sorted(seen.values(), key=lambda e: e["name"].lower())[:limit]


# ---------------------------------------------------------------- reading Evidence in small pieces
def digest(value: Any, budget: int = 5000) -> str:
    """Compact JSON preview for a small model: long lists and strings are cut, with counts."""
    def shrink(v: Any, depth: int, items: int, chars: int) -> Any:
        if isinstance(v, str):
            return v if len(v) <= chars else v[:chars] + f"... [{len(v)} chars]"
        if isinstance(v, list):
            out = [shrink(x, depth + 1, items, chars) for x in v[:items]]
            if len(v) > items:
                out.append(f"... {len(v) - items} more (rea_view to page)")
            return out
        if isinstance(v, dict):
            if depth >= 6:
                return f"{{{len(v)} keys}}"
            return {k: shrink(x, depth + 1, items, chars) for k, x in v.items()}
        return v
    for items, chars in ((8, 240), (4, 120), (2, 60), (1, 40)):
        text = json.dumps(shrink(value, 0, items, chars), ensure_ascii=False)
        if len(text) <= budget:
            return text
    return text[:budget] + " ...[cut]"


_PATH_PART = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def json_path(value: Any, path: str) -> Any:
    """'records[0].normalized_result.methods' -> that node. Raises KeyError with a hint."""
    node = value
    walked = ""
    for key, index in _PATH_PART.findall(path or ""):
        if index:
            if not isinstance(node, list) or int(index) >= len(node):
                raise KeyError(f"{walked or 'the root'} has no item [{index}]")
            node = node[int(index)]
            walked += f"[{index}]"
        else:
            if not isinstance(node, dict) or key not in node:
                keys = list(node)[:25] if isinstance(node, dict) else []
                raise KeyError(f"{walked or 'the root'} has no key '{key}'" + (f"; keys: {', '.join(keys)}" if keys else ""))
            node = node[key]
            walked += ("." if walked else "") + key
    return node


def json_search(value: Any, needle: str, limit: int = 30) -> list[dict[str, Any]]:
    """Paths whose key or scalar value contains needle (case-insensitive)."""
    needle = needle.lower()
    hits: list[dict[str, Any]] = []

    def walk(v: Any, path: str) -> None:
        if len(hits) >= limit:
            return
        if isinstance(v, dict):
            for k, x in v.items():
                p = f"{path}.{k}" if path else k
                if needle in str(k).lower() and not isinstance(x, (dict, list)):
                    hits.append({"path": p, "value": str(x)[:200]})
                walk(x, p)
        elif isinstance(v, list):
            for i, x in enumerate(v):
                walk(x, f"{path}[{i}]")
        elif needle in str(v).lower():
            hits.append({"path": path, "value": str(v)[:200]})
    walk(value, "")
    return hits


def _spaces(workspace) -> list[Path]:
    """One workspace or several (an investigation plus the gap investigations that answered its questions)."""
    return [Path(w) for w in workspace] if isinstance(workspace, (list, tuple)) else [Path(workspace)]


def workspace_evidence_ids(workspace) -> set[str]:
    ids: set[str] = set()
    for folder in (w / EVIDENCE_DIR for w in _spaces(workspace)):
        if not folder.is_dir():
            continue
        for f in folder.glob("*.json"):
            try:
                ids |= evidence_ids(f.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    return ids


REPORT_SECTIONS = ("target", "question", "findings", "unknowns")


def check_report(text: str, workspace: Path) -> list[str]:
    """The investigation report gate (SPEC §6g.5). Returns problems; [] means it passes."""
    problems = []
    lower = text.lower()
    heads = {h.strip("# ").strip().lower() for h in re.findall(r"(?m)^#{1,4}\s+.+$", text)}
    for section in REPORT_SECTIONS:
        if not any(section in h for h in heads):
            problems.append(f"REPORT.md has no '{section.title()}' section")
    cited = evidence_ids(text)
    known = workspace_evidence_ids(workspace)
    unknown = sorted(cited - known)
    if unknown:
        problems.append("REPORT.md cites Evidence that ALIAS never saved: " + ", ".join(i[:20] + "..." for i in unknown[:5]))
    if not cited and "blocked" not in lower:
        problems.append("REPORT.md cites no Evidence ids (ev_...). Every finding must cite the Evidence it rests on; "
                        "if REA could not analyze the target, say BLOCKED and why.")
    return problems


# ---------------------------------------------------------------- rebuild spec (SPEC §6h)
SPEC_FILE = "SPEC.md"
# (heading words that count, the name used in messages)
SPEC_SECTIONS = ((("scope",), "Scope"), (("behaviour", "behavior"), "Behaviour"), (("format",), "Data formats"),
                 (("algorithm", "logic"), "Algorithms"), (("constant",), "Constants"),
                 (("acceptance", "example"), "Acceptance examples"), (("unknown",), "Unknowns"))
MIN_EXAMPLES = 3
# Names Ghidra makes up for things that have no name: in a code block they mean copied decompiler output.
GHIDRA_NAMES = re.compile(r"\b(?:FUN|DAT|LAB|PTR|SUB|UNK|thunk_FUN|switchD|caseD)_[0-9a-fA-F]{4,}\b|\bundefined[1248]?\b"
                          r"|\b(?:in|unaff|extraout)_[A-Za-z0-9]+\b|\b[a-z]Var\d+\b|\bpu[a-z]?Var\d+\b")
CODE_FENCE = re.compile(r"(?ms)^\s*(```|~~~)[^\n]*\n(.*?)^\s*\1\s*$")


def _sections(text: str) -> list[tuple[str, str]]:
    """(heading text, body) for each ## / ### heading, in order."""
    out = []
    marks = list(re.finditer(r"(?m)^(#{1,4})\s+(.+?)\s*$", text))
    for i, m in enumerate(marks):
        end = len(text)
        for later in marks[i + 1:]:
            if len(later.group(1)) <= len(m.group(1)):
                end = later.start()
                break
        out.append((m.group(2).strip("# ").lower(), text[m.end():end]))
    return out


def _examples(body: str) -> list[str]:
    """The items of an acceptance-examples section: list items or ### sub-headings, each with what follows."""
    items: list[str] = []
    for line in body.splitlines():
        if re.match(r"^\s{0,3}(?:[-*+]|\d+[.)]|#{3,6})\s+\S", line):
            items.append(line)
        elif items:
            items[-1] += "\n" + line
    return items


def _pseudocode_lines(workspace) -> set[str]:
    """Normalized code lines of the decompiler output saved as Evidence (to spot copies in a spec)."""
    lines: set[str] = set()

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str) and "\n" in v and (";" in v or "{" in v):
            for raw in v.splitlines():
                norm = " ".join(raw.split())
                if len(norm) >= 16:
                    lines.add(norm)
    for f in (f for w in _spaces(workspace) if (w / EVIDENCE_DIR).is_dir() for f in (w / EVIDENCE_DIR).glob("*.json")):
        try:
            if f.stat().st_size > 8 * 1024 * 1024:
                continue
            walk(json.loads(f.read_text(encoding="utf-8", errors="replace")))
        except (OSError, ValueError):
            continue
    return lines


# ---------------------------------------------------------------- quoted bytes (findings, spec, report)
# A byte quote is 4+ two-digit hex bytes separated by single spaces ("58 8A 2D 08"); "|", "/" or wider gaps
# end a quote. An address right before it ("0x0834F214: 58 8B ...", "@0x... ", "0x...→") anchors it.
BYTE_QUOTE = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{2}(?: [0-9A-Fa-f]{2}){3,}(?![0-9A-Za-z])")
QUOTE_ANCHOR = re.compile(r"(0x[0-9A-Fa-f]{6,8})\)?\s*(?::|=|→|->)?\s*$")
CITED_FILE = re.compile(r"\b(\d{3})-[\w.-]*?\.json\b|\bEvidence\s+(\d{3})\b")
CITED_ID = re.compile(r"\bev_([0-9a-f]{4,64})", re.I)
HEX_TEXT = re.compile(r"^[0-9a-fA-F]{8,}$")
MAX_BYTE_PROBLEMS = 4


@dataclass
class _EvidenceBytes:
    name: str
    ids: set[str]
    hex: list[str]                        # every hex string in the file, spaces removed, lower case
    reads: list[tuple[int, str]]          # read-bytes results: (start address, hex)


def _evidence_bytes(workspace) -> list[_EvidenceBytes]:
    out = []
    files = sorted(f for w in _spaces(workspace) if (w / EVIDENCE_DIR).is_dir() for f in (w / EVIDENCE_DIR).glob("*.json"))
    for f in files:
        try:
            if f.stat().st_size > 8 * 1024 * 1024:
                continue
            data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        hexes: list[str] = []

        def walk(v):
            if isinstance(v, dict):
                for x in v.values():
                    walk(x)
            elif isinstance(v, list):
                if v and len(v) >= 4 and all(isinstance(x, int) and 0 <= x <= 255 for x in v):
                    hexes.append(bytes(v).hex())
                else:
                    for x in v:
                        walk(x)
            elif isinstance(v, str):
                compact = v.replace(" ", "")
                if HEX_TEXT.match(compact) and len(compact) % 2 == 0:
                    hexes.append(compact.lower())
        walk(data)
        reads = []
        result = data.get("normalized_result") if isinstance(data, dict) else None
        if isinstance(result, dict) and isinstance(result.get("bytes_hex"), str):
            try:
                reads.append((int(str(result.get("address")), 16), result["bytes_hex"].replace(" ", "").lower()))
            except ValueError:
                pass
        out.append(_EvidenceBytes(f.name, evidence_ids(json.dumps(data)) if isinstance(data, dict) else set(), hexes, reads))
    return out


def _spaced(hexstr: str, n: int = 16) -> str:
    return " ".join(hexstr[i:i + 2] for i in range(0, min(len(hexstr), n * 2), 2)).upper()


def check_quoted_bytes(text: str, workspace, label: str = "The file") -> list[str]:
    """Bytes a findings file quotes must be in the Evidence it cites (and at the address it gives).

    Per paragraph: a quote must appear in one of the Evidence files the paragraph cites (by file name,
    "Evidence 077" or ev_ id), or in any saved Evidence if the paragraph cites none. A quote right after an
    address must match what a read-bytes Evidence holds at that address. Returns problems; [] passes.
    """
    evidence = _evidence_bytes(workspace)
    if not evidence:
        return []
    problems: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        quotes = list(BYTE_QUOTE.finditer(para))
        if not quotes:
            continue
        numbers = {a or b for a, b in CITED_FILE.findall(para)}
        prefixes = [p.lower() for p in CITED_ID.findall(para)]
        cited = [e for e in evidence if e.name[:3] in numbers
                 or any(i.lower().startswith("ev_" + p) for p in prefixes for i in e.ids)]
        for m in quotes:
            quote = m.group(0).replace(" ", "").lower()
            shown = m.group(0).upper()
            line_start = para.rfind("\n", 0, m.start()) + 1
            anchor = QUOTE_ANCHOR.search(para[line_start:m.start()].replace("`", "").rstrip("( "))
            if anchor:
                addr = int(anchor.group(1), 16)
                covering = [(e, start, h) for e in evidence for start, h in e.reads
                            if start <= addr and (addr - start + len(quote) // 2) * 2 <= len(h)]
                if covering:
                    if not any(h[(addr - start) * 2:(addr - start) * 2 + len(quote)] == quote for _, start, h in covering):
                        e, start, h = covering[0]
                        actual = h[(addr - start) * 2:(addr - start) * 2 + len(quote)]
                        problems.append(f"{label} says the bytes at {anchor.group(1)} are {shown}, but {e.name} "
                                        f"holds {_spaced(actual)} there. Quote bytes exactly as the Evidence shows them.")
                    continue
            if cited:
                if any(quote in h for e in cited for h in e.hex):
                    continue
                elsewhere = [e.name for e in evidence if e not in cited and any(quote in h for h in e.hex)]
                names = ", ".join(e.name for e in cited[:3])
                first = next((h for e in cited for h in e.hex if len(h) >= 16 and e.reads), "")
                hint = (f" They are in {', '.join(elsewhere[:2])}: cite that file, and check you didn't mix up "
                        "two reads." if elsewhere else
                        f" {cited[0].name} starts {_spaced(first)}." if first else "")
                problems.append(f"{label} quotes {shown} next to {names}, but those bytes are not in it.{hint}")
            elif not any(quote in h for e in evidence for h in e.hex):
                problems.append(f"{label} quotes {shown}, but those bytes are in no saved Evidence. "
                                "Quote bytes only from read-bytes Evidence, and cite the file.")
            if len(problems) >= MAX_BYTE_PROBLEMS:
                return problems + ["(more quoted bytes may be wrong; re-check every quote against its Evidence)"]
    return problems


def check_spec(text: str, workspace) -> list[str]:
    """The rebuild-spec gate (SPEC §6h.1). Returns problems; [] means it passes.

    The spec is what a separate build project writes a new app from, so it must describe behaviour and data
    with Evidence and must not carry decompiled code across."""
    problems = []
    sections = _sections(text)
    for words, name in SPEC_SECTIONS:
        if not any(any(w in head for w in words) for head, _ in sections):
            problems.append(f"SPEC.md has no '{name}' section")
    cited = evidence_ids(text)
    unknown = sorted(cited - workspace_evidence_ids(workspace))
    if unknown:
        problems.append("SPEC.md cites Evidence that ALIAS never saved: " + ", ".join(i[:20] + "..." for i in unknown[:5]))
    formats = "\n".join(body for head, body in sections if "format" in head)
    if formats.strip() and not evidence_ids(formats):
        problems.append("The Data formats section cites no Evidence (ev_...): each layout must cite what shows it")
    examples = [e for head, body in sections if any(w in head for w in ("acceptance", "example")) for e in _examples(body)]
    backed = [e for e in examples if evidence_ids(e)]
    if len(backed) < MIN_EXAMPLES:
        problems.append(f"SPEC.md needs at least {MIN_EXAMPLES} acceptance examples (real input and the expected output), "
                        f"each citing its Evidence; found {len(backed)}")
    return problems + _code_problems(text, workspace, "SPEC.md")


def _code_problems(text: str, workspace, label: str) -> list[str]:
    """Decompiled code carried across: Ghidra names in code blocks, or 3+ lines copied from saved pseudocode."""
    problems = []
    blocks = [m.group(2) for m in CODE_FENCE.finditer(text)]
    named = sorted({n for b in blocks for n in GHIDRA_NAMES.findall(b)})
    if named:
        problems.append(f"{label} has decompiled code in a code block (Ghidra names: " + ", ".join(named[:5]) +
                        "). Describe the logic in your own words or your own short pseudocode with meaningful names")
    if blocks:
        seen = _pseudocode_lines(workspace)
        copied = [ln for b in blocks for ln in (" ".join(r.split()) for r in b.splitlines()) if ln in seen]
        if len(copied) >= 3:
            problems.append(f"{label} copies {len(copied)} lines of decompiler output from the Evidence. "
                            "Describe the logic in your own words instead")
    return problems


# ---------------------------------------------------------------- spec gaps (SPEC §6h.4)
ADDENDUM_FILE = "ADDENDUM.md"
ADDENDUM_RULES = """ADDENDUM.md answers ONE question a build project asked about the rebuild spec. It is appended to SPEC.md, so the same rules hold: no decompiled code, every fact cites the ev_... ids that show it. Sections (## headings):
- Answer: the facts, written as spec text (data layout with offsets, sizes and encodings; or the behaviour or algorithm in your own words), each citing its ev_... ids.
- Acceptance examples: if the answer is a data format, at least one real instance as a list item: the hex bytes exactly as a read-bytes Evidence holds them, what they decode to, and the ev_... id.
- Unknowns: what the Evidence doesn't show.
If REA can't answer the question, write the Answer section as 'Not found.' plus what you tried, cite nothing there, and fill in Unknowns."""


def addendum_answered(text: str) -> bool:
    """Whether an addendum's Answer section cites Evidence (else REA could not answer the question)."""
    return any(evidence_ids(body) for head, body in _sections(text) if "answer" in head)


def check_addendum(text: str, workspace) -> list[str]:
    """The gate for a gap investigation's ADDENDUM.md. Returns problems; [] means it passes."""
    problems = []
    if not any("answer" in head for head, _ in _sections(text)):
        problems.append("ADDENDUM.md has no 'Answer' section")
    unknown = sorted(evidence_ids(text) - workspace_evidence_ids(workspace))
    if unknown:
        problems.append("ADDENDUM.md cites Evidence that ALIAS never saved: " + ", ".join(i[:20] + "..." for i in unknown[:5]))
    return problems + _code_problems(text, workspace, "ADDENDUM.md")


def merge_addendum(spec: str, addendum: str, n: int, question: str, note: str) -> str:
    """SPEC.md with a gap's answer appended as '## Addendum n: question' (its ## sections become ###)."""
    body = re.sub(r"\A\s*#\s[^\n]*\n?", "", addendum)                 # its own title, if any
    body = re.sub(r"(?m)^(#{2,5})(\s)", lambda m: "#" + m.group(1) + m.group(2), body).strip()
    return f"{spec.rstrip()}\n\n## Addendum {n}: {question}\n\n_{note}_\n\n{body}\n"
