"""Command line entry: ``python -m alias <command>``."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="alias")
    sub = parser.add_subparsers(dest="command", required=True)

    launch = sub.add_parser("launch", help="start the ALIAS server and open the UI")
    launch.add_argument("--mode", choices=["browser", "window", "none"], default=None,
                        help="how to open the UI (default: ask, Enter = last choice)")
    launch.add_argument("--port", type=int, default=None, help="fixed port (default: first free from 8627)")

    sub.add_parser("app", help="run ALIAS as a Windows app: own window, tray icon, no console (started by ALIAS.exe)")
    sub.add_parser("check", help="print environment diagnostics")
    worker = sub.add_parser("worker", help="run the background worker (normally started by launch)")
    worker.add_argument("--parent", type=int, default=0, help="exit when this process (the launcher) is gone")
    ev = sub.add_parser("eval", help="run an eval file against the real model in a sandbox (your chats and notes are untouched)")
    ev.add_argument("file", help="e.g. evals/core.json")
    ev.add_argument("--runs", type=int, default=None, help="runs per case (default: the file's 'runs', else 3)")

    args = parser.parse_args(argv)
    if args.command == "eval":
        from alias.evals import run_eval
        report = run_eval(args.file, runs=args.runs)
        return 0 if report["cases"] else 1
    if args.command == "worker":
        from alias.worker import main as run_worker
        return run_worker(parent_pid=args.parent)
    if args.command == "app":
        from alias.app import run as run_app
        return run_app()
    if args.command == "launch":
        from alias.launcher import launch as run_launch
        return run_launch(mode=args.mode, port=args.port)
    if args.command == "check":
        from alias.launcher import diagnostics
        print(diagnostics())
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
