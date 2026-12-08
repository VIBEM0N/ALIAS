"""A stand-in for REA's CLI (``rea <command> ... --json``) so tests never run the real REA.

It answers the handful of commands the tests use with REA-shaped JSON: --llms, --schema,
doctor, guided-workflows, guidance, inspect-artifact, inspect-pe-imports, extract-artifact,
decompile (needs GHIDRA_INSTALL_DIR, like the real one), and 'slow' (sleeps, for timeouts).
``--mcp`` serves a small MCP session instead (open_binary, procedure_pseudo_code, list_procedures,
read_bytes, close_binary, and 'crash'). Every call is appended to $FAKE_REA_LOG as one JSON line.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

LLMS = """# REA commands

| Command | Description |
|---|---|
| `rea inspect-artifact <path>` | Inventory an artifact: format, size, hashes, embedded parts. |
| `rea inspect-pe-imports <path>` | List the DLLs and functions a Windows PE imports. |
| `rea decompile <path> <function>` | Decompile one native function (Ghidra). |
| `rea extract-artifact <path>` | Extract an archive or installer into a directory. |
| `rea capture-process <pid>` | Capture a running process (dynamic). |
"""

PATH_ARGS = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
EVIDENCE_OPTS = {"type": "object", "properties": {"evidence_output": {"type": "string"}, "detail": {"type": "string"},
                                                  "maxRows": {"type": "integer", "description": "Rows to return"}}}
SCHEMAS = {
    "inspect-artifact": {"args": PATH_ARGS, "options": EVIDENCE_OPTS},
    "inspect-pe-imports": {"args": PATH_ARGS, "options": EVIDENCE_OPTS},
    "decompile": {"args": {"type": "object", "properties": {"path": {}, "address": {}}, "required": ["path", "address"]},
                  "options": {"type": "object", "properties": {**EVIDENCE_OPTS["properties"],
                                                               "target-format": {"type": "string"},
                                                               "architecture": {"type": "string"},
                                                               "entry-point": {"type": "string"}}}},
    "list-procedures": {"args": PATH_ARGS, "options": {"type": "object", "properties": {
        **EVIDENCE_OPTS["properties"], "target-format": {"type": "string"}, "architecture": {"type": "string"},
        "entry-point": {"type": "string"}}}},
    "read-bytes": {"args": {"type": "object", "properties": {"path": {}, "address": {}}, "required": ["path", "address"]},
                   "options": {"type": "object", "properties": {"length": {"type": "integer"}}}},
    "extract-artifact": {"args": PATH_ARGS,
                         "options": {"type": "object", "properties": {"outputDirectory": {"type": "string"}}}},
    "capture-process": {"args": {"type": "object", "properties": {"pid": {}}, "required": ["pid"]}, "options": {}},
}


def ev_id(command: str, path: str) -> str:
    """The Evidence id this fake gives `command` on `path` (tests compute it the same way)."""
    return "ev_" + hashlib.sha256(f"{command}|{Path(path).name}".encode()).hexdigest()[:24]


def parse(argv: list[str]) -> tuple[str, list[str], dict[str, object]]:
    command = argv[0] if argv else ""
    positionals: list[str] = []
    flags: dict[str, object] = {}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                flags[a[2:]] = argv[i + 1]
                i += 2
                continue
            flags[a[2:]] = True
        else:
            positionals.append(a)
        i += 1
    return command, positionals, flags


def out(value: object, code: int = 0) -> None:
    sys.stdout.write(json.dumps(value))
    sys.exit(code)


def evidence(command: str, path: str, flags: dict[str, object], result: dict) -> None:
    eid = ev_id(command, path)
    bundle = {"evidence_id": eid, "command": command, "target": path, "records": [{"normalized_result": result}]}
    summary = {"evidence_id": eid, "command": command, "summary": {k: (len(v) if isinstance(v, list) else v)
                                                                   for k, v in result.items()}}
    if flags.get("evidence_output"):
        Path(str(flags["evidence_output"])).write_text(json.dumps(bundle), encoding="utf-8")
        summary["evidence_output"] = flags["evidence_output"]
        out(summary)
    out(bundle)


PROVIDER_UNAVAILABLE = {"error": "provider unavailable", "code": "provider_unavailable", "category": "unavailable",
                        "message": "No provider can decompile this target.", "retryable": False,
                        "remediation": {"action": "Install Ghidra 12.2 and set GHIDRA_INSTALL_DIR."},
                        "details": {"failure_kind": "missing_analysis_engine",
                                    "rejections": [{"provider_id": "ghidra", "reason": "GHIDRA_INSTALL_DIR is not set"}]}}
LOAD = {"format": {"type": "string"}, "architecture": {"type": "string"}, "entry_point": {"type": "string"},
        "provider_id": {"type": "string"}}
DETAIL = {"type": "string", "enum": ["complete", "summary"]}
MCP_TOOLS = {
    "open_binary": {"type": "object", "properties": {"path": {"type": "string"}, **LOAD}, "required": ["path"]},
    "close_binary": {"type": "object", "properties": {"snapshot_path": {"type": "string"}}},
    "procedure_pseudo_code": {"type": "object", "properties": {"procedure": {"type": "string"}, "detail": DETAIL},
                              "required": ["procedure"]},
    "list_procedures": {"type": "object", "properties": {"detail": DETAIL}},
    "read_bytes": {"type": "object", "properties": {"address": {"type": "string"}, "length": {"type": "integer"}},
                   "required": ["address"]},
    "inspect_artifact": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    "crash": {"type": "object", "properties": {}},
}


def log_call(entry: dict) -> None:
    log = os.environ.get("FAKE_REA_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({**entry, "ghidra": os.environ.get("GHIDRA_INSTALL_DIR", ""),
                                "startup_ms": os.environ.get("REA_GHIDRA_STARTUP_TIMEOUT_MS")}) + "\n")


def serve_mcp() -> None:
    """REA's MCP stdio server, in miniature: newline-delimited JSON-RPC, one open program at a time."""
    log_call({"command": "--mcp"})
    opened: dict | None = None

    def reply(mid, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": mid, **({"error": error} if error else {"result": result})}
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()

    def tool_result(data, is_error=False):
        return {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data, "isError": is_error}

    for line in sys.stdin:
        msg = json.loads(line)
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if mid is None:
            continue                                   # notifications
        if method == "initialize":
            reply(mid, {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                        "serverInfo": {"name": "rea", "version": "7.0.0"}})
        elif method == "tools/list":
            reply(mid, {"tools": [{"name": n, "inputSchema": s} for n, s in MCP_TOOLS.items()]})
        elif method == "tools/call":
            name, args = params["name"], params.get("arguments") or {}
            log_call({"command": "mcp:" + name, "arguments": args})
            if name == "crash":
                sys.exit(9)
            if name == "open_binary":
                if not os.environ.get("GHIDRA_INSTALL_DIR"):
                    reply(mid, tool_result(PROVIDER_UNAVAILABLE, True))
                    continue
                time.sleep(float(os.environ.get("FAKE_REA_OPEN_S", "0")))
                opened = args
                reply(mid, tool_result({"evidence_id": ev_id("open_binary", args["path"]), "format": args.get("format")
                                        or "pe", "path": args["path"]}))
            elif name == "close_binary":
                opened = None
                reply(mid, tool_result({"closed": True}))
            elif opened is None:
                reply(mid, tool_result({"code": "no_open_target", "message": "Open a binary first."}, True))
            elif name == "procedure_pseudo_code":
                reply(mid, tool_result({"evidence_id": ev_id("decompile", opened["path"]), "detail": args.get("detail"),
                                        "normalized_result": {"procedure": args["procedure"],
                                                              "pseudocode": "int main(void) { return 0; }"}}))
            elif name == "list_procedures":
                reply(mid, tool_result({"evidence_id": ev_id("list_procedures", opened["path"]),
                                        "normalized_result": {"procedures": [{"address": "0x08000000", "name": "entry"}]}}))
            elif name == "read_bytes":
                reply(mid, tool_result({"evidence_id": ev_id("read_bytes", opened["path"]), "address": args["address"],
                                        "length": args.get("length"), "bytes_hex": "2e0000ea"}))
            else:
                reply(mid, tool_result({"code": "unsupported", "message": name}, True))
        elif method == "ping":
            reply(mid, {})
        else:
            reply(mid, error={"code": -32601, "message": "unknown method"})


def main() -> None:
    argv = sys.argv[1:]
    if argv == ["--llms"]:
        sys.stdout.write(LLMS)
        return
    if argv == ["--mcp"]:
        serve_mcp()
        return
    command, pos, flags = parse(argv)
    log = os.environ.get("FAKE_REA_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"command": command, "positionals": pos, "flags": flags,
                                "ghidra": os.environ.get("GHIDRA_INSTALL_DIR", ""),
                                "retained": os.environ.get("REA_CLI_RETAINED_EVIDENCE_BYTES")}) + "\n")
    if flags.get("schema"):
        out(SCHEMAS.get(command, {"args": {}, "options": {}}))
    if command == "doctor":
        out({"providerInspections": [
            {"id": "ghidra", "available": bool(os.environ.get("GHIDRA_INSTALL_DIR")), "providerVersion": "12.2",
             "checks": [] if os.environ.get("GHIDRA_INSTALL_DIR") else
             [{"ok": False, "detail": "GHIDRA_INSTALL_DIR is not set.", "remediation": "Install Ghidra 12.2."}]},
            {"id": "jadx", "available": bool(os.environ.get("REA_JADX_MCP_JAR")), "checks": []}],
            "checks": [{"name": "node", "ok": True}, {"name": "registration:claude", "ok": False}]})
    if command == "guided-workflows":
        if flags.get("action") == "list":
            out({"workflows": [
                {"workflow_id": "investigate_feature", "description": "Find how a feature works.",
                 "arguments": [{"name": "feature"}, {"name": "target_path"}]},
                {"workflow_id": "prepare_bounded_process_capture", "description": "Capture a process.",
                 "arguments": [{"name": "target_path"}]}]})
        args = json.loads(str(flags.get("arguments-json") or "{}"))
        out({"rendered_prompt": f"Answer '{args.get('feature')}' for {args.get('target_path')}: run `inspect_artifact`, "
                                "then `inspect_pe_imports`, and cite Evidence."})
    if command == "guidance":
        out({"results": [{"locator": "guide/pe#imports", "title": "Windows PE imports"}]})
    if command == "slow":
        time.sleep(60)
        out({})
    if command in ("inspect-artifact", "inspect-pe-imports", "decompile", "extract-artifact"):
        path = pos[0] if pos else ""
        if not Path(path).exists():
            out({"error": "not found", "code": "artifact_not_found", "category": "input",
                 "message": f"No artifact at {path}.", "retryable": False}, 2)
        if command == "inspect-artifact":
            evidence(command, path, flags, {"format": "pe", "size": Path(path).stat().st_size,
                                            "strings": [f"string {i}" for i in range(40)] + ["python.exe"]})
        if command == "inspect-pe-imports":
            evidence(command, path, flags, {"imports": [
                {"dll": "KERNEL32.dll", "functions": ["CreateProcessW", "GetModuleFileNameW"]},
                {"dll": "SHELL32.dll", "functions": ["ShellExecuteW"]}]})
        if command == "decompile":
            if not os.environ.get("GHIDRA_INSTALL_DIR"):
                out(PROVIDER_UNAVAILABLE, 3)
            evidence(command, path, flags, {"function": pos[1], "c": "int main(void) { return 0; }"})
        if command == "extract-artifact":
            target = Path(str(flags.get("output-directory") or "."))
            target.mkdir(parents=True, exist_ok=True)
            (target / "inner.dll").write_bytes(b"MZ inner")
            evidence(command, path, flags, {"extracted": [str(target / "inner.dll")]})
    out({"error": "unknown command", "code": "VALIDATION_ERROR", "message": f"Unknown command {command}",
         "fieldErrors": [{"path": "command", "message": "unknown"}]}, 1)


if __name__ == "__main__":
    main()
