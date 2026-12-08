"""A live REA session for an investigation (SPEC §6g, "REA sessions").

REA's CLI opens the target, runs one command and closes it again, so Ghidra imports and analyzes
the program on every call: about 9 minutes per command for a 16 MB GBA ROM. REA's MCP server
(``rea.mjs --mcp``) keeps a target open instead. ALIAS starts one, opens the target once with
``open_binary`` and sends the investigation's later analysis commands to it.

* Only the analysis of an opened program goes through a session: the commands whose MCP tool works
  on the open target (no ``path`` of their own), such as decompile, list-procedures, xrefs, search,
  read-bytes. Everything else still runs through the CLI.
* At most one session per ALIAS process (a Ghidra JVM uses gigabytes); opening another target closes
  the previous one. An unused session closes after ``rea_session_idle_s``; the process closes its
  session when it exits.
* The MCP framing is newline-delimited JSON-RPC 2.0 over the child's stdin/stdout. REA's log goes
  to ``logs/rea_session.log``, never to a pipe nobody reads.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("alias.rea.session")

PROTOCOL = "2025-06-18"

# CLI options that choose how REA loads the target: they belong to open_binary, not to each tool.
LOAD_OPTIONS = {"target-format": "format", "target_format": "format", "targetFormat": "format",
                "architecture": "architecture", "entry-point": "entry_point", "entry_point": "entry_point",
                "entryPoint": "entry_point", "base-address": "base_address", "base_address": "base_address",
                "baseAddress": "base_address", "architecture-variant": "architecture_variant",
                "architecture_variant": "architecture_variant", "architectureVariant": "architecture_variant",
                "vector-table-address": "vector_table_address", "vector_table_address": "vector_table_address",
                "vectorTableAddress": "vector_table_address", "flash-offset": "flash_offset",
                "flash_offset": "flash_offset", "flashOffset": "flash_offset",
                "partition-table-offset": "partition_table_offset", "partition_table_offset": "partition_table_offset",
                "partitionTableOffset": "partition_table_offset", "provider": "provider_id"}
# CLI-only switches with no meaning in a session.
CLI_ONLY = {"no-retain", "no_retain", "evidence_output", "evidence-output", "snapshot", "json", "schema", "format"}

# CLI commands whose MCP tool has another name (REA's CLI registrations, dist/cli/coreBinaryCommands.js),
# and the CLI spellings of their fields. Others: kebab-case -> snake_case.
TOOL_FOR = {"decompile": "procedure_pseudo_code", "function": "analyze_function",
            "instructions": "read_function_instructions", "inspect": "binary_overview", "analyze": "binary_overview",
            "trace": "trace_feature"}
FIELD_RENAMES = {"procedure_pseudo_code": {"address": "procedure"}, "analyze_function": {"address": "procedure"},
                 "read_function_instructions": {"address": "procedure"}}


_job = None


def _kill_with_this_process(proc: subprocess.Popen) -> None:
    """Windows: put the session (node, and the Ghidra JVM it starts later) in a job that is killed when this
    ALIAS process ends, however it ends (the worker leaves with os._exit when ALIAS quits)."""
    global _job
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes as wt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wt.HANDLE
    if _job is None:
        job = k32.CreateJobObjectW(None, None)
        if not job:
            log.warning("CreateJobObject failed (%s); the REA session may outlive ALIAS", ctypes.get_last_error())
            return

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(wt.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info)):
            log.warning("SetInformationJobObject failed (%s)", ctypes.get_last_error())
            return
        _job = job                                              # kept open for this process's lifetime
    if not k32.AssignProcessToJobObject(wt.HANDLE(_job), wt.HANDLE(int(proc._handle))):  # type: ignore[attr-defined]
        log.warning("AssignProcessToJobObject failed (%s); the REA session may outlive ALIAS", ctypes.get_last_error())


def snake(key: str) -> str:
    key = re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: "_" + m.group(1).lower(), key)
    return key.replace("-", "_")


class SessionError(Exception):
    """The session itself failed (could not start, died, timed out): its state is unknown."""


class ReaSession:
    """One ``rea --mcp`` child process with at most one open target."""

    def __init__(self, argv: list[str], env: dict[str, str], cwd: Path, log_path: Path):
        self.argv, self.env, self.cwd, self.log_path = argv, env, cwd, log_path
        self.proc: subprocess.Popen | None = None
        self._next = 0
        self._replies: dict[int, dict[str, Any]] = {}
        self._cv = threading.Condition()
        self._write = threading.Lock()
        self._use = threading.Lock()                 # one tool call at a time
        self._tools: dict[str, dict[str, Any]] | None = None
        self.target: tuple[str, tuple] | None = None   # (path, load options) of the open program
        self.opened: dict[str, Any] | None = None       # open_binary's answer
        self.last_used = time.time()
        self.dead = ""
        self.engines: Any = None                         # the engine paths it was started with (alias.rea)
        self.analyzed = False
        self.analysis_s = 0.0                            # how long the open program's first command (analysis) took

    # ------------------------------------------------------------ process and framing
    def start(self, timeout: float = 120) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        with open(self.log_path, "ab") as err:
            self.proc = subprocess.Popen([*self.argv, "--mcp"], cwd=str(self.cwd), stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=err, env=self.env, creationflags=flags)
        _kill_with_this_process(self.proc)
        threading.Thread(target=self._read, name="rea-session-reader", daemon=True).start()
        info = self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                           "clientInfo": {"name": "alias", "version": "1"}}, timeout)
        self.notify("notifications/initialized")
        log.info("REA session started (pid %s, %s)", self.proc.pid, (info.get("serverInfo") or {}).get("version"))

    def _read(self) -> None:
        assert self.proc and self.proc.stdout
        for raw in self.proc.stdout:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                with self._cv:
                    self._replies[msg["id"]] = msg
                    self._cv.notify_all()
            elif "id" in msg and msg.get("method"):          # a request from REA to us
                if msg["method"] == "ping":
                    self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                else:
                    self._send({"jsonrpc": "2.0", "id": msg["id"],
                                "error": {"code": -32601, "message": "ALIAS does not offer this"}})
        with self._cv:                                       # stdout closed: REA exited
            self.dead = self.dead or f"REA's session process exited (code {self.proc.poll()})"
            self._cv.notify_all()

    def _send(self, msg: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise SessionError("REA session is not running")
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._write:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
        except OSError as exc:
            self.dead = self.dead or f"REA's session process is gone ({exc})"
            raise SessionError(self.dead) from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})})

    def request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self.dead:
            raise SessionError(self.dead)
        with self._cv:
            self._next += 1
            rid = self._next
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.time() + timeout
        with self._cv:
            while rid not in self._replies:
                if self.dead:
                    raise SessionError(self.dead)
                left = deadline - time.time()
                if left <= 0:
                    raise SessionError(f"REA did not answer {method} within {int(timeout)} s")
                self._cv.wait(min(left, 5))
            msg = self._replies.pop(rid)
        if "error" in msg:
            err = msg["error"] or {}
            raise SessionError(f"REA refused {method}: {err.get('message')} ({err.get('code')})")
        return msg.get("result") or {}

    @property
    def alive(self) -> bool:
        return bool(self.proc) and self.proc.poll() is None and not self.dead

    # ------------------------------------------------------------ tools
    def tools(self) -> dict[str, dict[str, Any]]:
        if self._tools is None:
            found: dict[str, dict[str, Any]] = {}
            cursor = None
            for _ in range(20):
                result = self.request("tools/list", {"cursor": cursor} if cursor else {}, 120)
                for t in result.get("tools") or []:
                    found[t["name"]] = t.get("inputSchema") or {}
                cursor = result.get("nextCursor")
                if not cursor:
                    break
            self._tools = found
        return self._tools

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float) -> tuple[bool, Any]:
        """(ok, data): data is REA's JSON answer, or its error object when ok is False."""
        with self._use:
            self.last_used = time.time()
            try:
                result = self.request("tools/call", {"name": name, "arguments": arguments}, timeout)
            finally:
                self.last_used = time.time()
        data = result.get("structuredContent")
        if data is None:
            text = "".join(c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text")
            try:
                data = json.loads(text) if text.strip() else None
            except json.JSONDecodeError:
                data = {"message": text[:4000]} if result.get("isError") else {"text": text}
        return not result.get("isError"), data

    # ------------------------------------------------------------ the open program
    def open(self, path: str, load: dict[str, Any], timeout: float, key: tuple | None = None) -> tuple[bool, Any]:
        """Bind ``path``. ``key`` names what is open (alias.rea uses the file's SHA-256, so an identical copy
        under another path reuses the analysis); default: the path and load options."""
        args = {"path": path, **load}
        ok, data = self.call_tool("open_binary", args, timeout)
        self.analyzed = False                            # Ghidra analyzes on the first command after the open
        self.analysis_s = 0.0
        if ok:
            self.target = key or (os.path.normcase(path), tuple(sorted(load.items())))
            self.opened = data if isinstance(data, dict) else {}
        return ok, data

    def close(self, timeout: float = 120) -> None:
        if self.alive and self.target is not None:
            try:
                self.call_tool("close_binary", {}, timeout)
            except SessionError as exc:
                log.warning("close_binary: %s", exc)
        self.target = None
        if self.proc:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                from alias.rea import _kill_tree
                _kill_tree(self.proc)
                try:
                    self.proc.wait(15)
                except subprocess.TimeoutExpired:
                    pass
        self.dead = self.dead or "closed"
        log.info("REA session closed")


def session_tool(command: str, options: dict[str, Any], tools: dict[str, dict[str, Any]]) -> str | None:
    """The MCP tool that runs this CLI command on the open program, or None (then it stays a CLI call)."""
    if command == "search":
        kind = str(options.get("kind") or "strings")
        name = "search_procedures" if kind == "procedures" else "search_strings"
    else:
        name = TOOL_FOR.get(command, command.replace("-", "_"))
    schema = tools.get(name)
    if schema is None or "path" in (schema.get("properties") or {}):
        return None                                  # unknown, or a tool that opens its own file
    return name


def split_options(options: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """CLI options -> (open_binary's load options, the rest)."""
    load, rest = {}, {}
    for key, value in options.items():
        if value is None or value is False or key in CLI_ONLY:
            continue
        if key in LOAD_OPTIONS:
            load[LOAD_OPTIONS[key]] = value
        else:
            rest[key] = value
    return load, rest


def tool_arguments(tool: str, command: str, fields: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """CLI positionals and options (kebab-case, CLI names) -> the tool's own arguments, typed by its schema.

    Raises ValueError naming the fields the tool takes when one doesn't fit."""
    props = schema.get("properties") or {}
    renames = FIELD_RENAMES.get(tool, {})
    out: dict[str, Any] = {}
    unknown = []
    for key, value in fields.items():
        if command == "search" and key == "kind":
            continue                                   # chose the tool
        name = snake(renames.get(key, key))
        name = renames.get(name, name)
        if name not in props:
            unknown.append(key)
            continue
        out[name] = _typed(value, props[name])
    if unknown:
        raise ValueError(f"{', '.join(unknown)} (in a live session '{command}' takes: "
                         f"{', '.join(sorted(props)) or 'nothing'})")
    detail = props.get("detail") or {}
    if "detail" not in out and "complete" in (detail.get("enum") or []):
        out["detail"] = "complete"                    # ALIAS keeps complete Evidence in the workspace
    return out


def _typed(value: Any, prop: dict[str, Any]) -> Any:
    kind = prop.get("type")
    if isinstance(value, str):
        if kind == "integer" and re.fullmatch(r"-?\d+", value.strip()):
            return int(value)
        if kind == "number":
            try:
                return float(value)
            except ValueError:
                return value
        if kind == "boolean" and value.lower() in ("true", "false"):
            return value.lower() == "true"
        if kind in ("object", "array"):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
    return value


class Sessions:
    """This process's REA session: at most one, opened on demand, closed when idle or at exit."""

    def __init__(self, factory: Callable[[], ReaSession], idle_s: Callable[[], float]):
        self.factory = factory
        self.idle_s = idle_s
        self._lock = threading.Lock()
        self.current: ReaSession | None = None
        self._reaper: threading.Thread | None = None

    def get(self) -> ReaSession:
        """The running session (started if needed)."""
        with self._lock:
            if self.current is None or not self.current.alive:
                if self.current is not None:
                    self.current.close(timeout=10)
                s = self.factory()
                s.start()
                self.current = s
                if self._reaper is None:
                    self._reaper = threading.Thread(target=self._reap, name="rea-session-reaper", daemon=True)
                    self._reaper.start()
            return self.current

    def drop(self) -> None:
        """Forget a session whose state is unknown (timed out, died)."""
        with self._lock:
            s, self.current = self.current, None
        if s is not None:
            s.dead = s.dead or "dropped"
            s.close(timeout=10)

    def close(self) -> None:
        with self._lock:
            s, self.current = self.current, None
        if s is not None:
            s.close()

    def _reap(self) -> None:
        while True:
            time.sleep(30)
            s = self.current
            if s is not None and not s._use.locked() and time.time() - s.last_used > self.idle_s():
                log.info("closing the idle REA session")
                with self._lock:
                    if self.current is s:
                        self.current = None
                s.close()
