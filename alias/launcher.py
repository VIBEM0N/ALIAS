"""Start ALIAS: single instance, free port, server, then open the UI.

- Reuses an already-running ALIAS instead of starting a second one.
- Binds the port itself and hands the socket to uvicorn (no WinError 10048 race).
- Opens the UI only after /api/health answers.
- Browser or Edge app-window, asked at startup (Enter = last choice).
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from alias import __version__
from alias.config import APP_DIR, data_dir, load_settings, logs_dir, save_settings

PORT_RANGE = range(8627, 8700)
log = logging.getLogger("alias.launcher")


# ---------------------------------------------------------------- logging
def setup_logging(fresh: bool | None = None) -> Path:
    """Log to logs/alias_latest.log. A new run starts the file afresh, but a second copy that only
    hands over to a running ALIAS appends: truncating a file another process still writes to
    leaves a run of NUL bytes in it. ``fresh=None``: decide by whether ALIAS already runs."""
    path = logs_dir() / "alias_latest.log"
    if fresh is None:
        fresh = running_instance() is None
    handlers: list[logging.Handler] = [logging.FileHandler(path, mode="w" if fresh else "a", encoding="utf-8")]
    if sys.stdout is not None:                     # None under pythonw (the windowless app)
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return path


# ---------------------------------------------------------- single instance
def _instance_file() -> Path:
    return data_dir() / "instance.json"


def _health(port: int, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            return json.loads(r.read().decode()).get("app") == "alias"
    except Exception:
        return False


def running_instance() -> int | None:
    path = _instance_file()
    if not path.exists():
        return None
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        port = int(info["port"])
    except Exception:
        return None
    return port if _health(port) else None


# ---------------------------------------------------------------- port
def bind_free_port(preferred: int | None = None) -> socket.socket:
    candidates = [preferred] if preferred else list(PORT_RANGE)
    for port in candidates:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind(("127.0.0.1", port))
            sock.listen(128)
            return sock
        except OSError:
            sock.close()
    raise RuntimeError(f"No free port in {candidates[0]}-{candidates[-1]}. Close the program using it and retry.")


# ---------------------------------------------------------------- UI opening
def find_edge() -> str | None:
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            exe = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if exe.exists():
                return str(exe)
    return shutil.which("msedge")


def open_ui(url: str, mode: str) -> None:
    if mode == "window":
        edge = find_edge()
        if edge:
            profile = data_dir() / "edge-window-profile"
            subprocess.Popen([edge, f"--app={url}", f"--user-data-dir={profile}",
                              "--no-first-run", "--no-default-browser-check", "--window-size=1280,860"])
            log.info("Opened Edge app window: %s", url)
            return
        log.warning("Microsoft Edge not found; opening the default browser instead.")
    if mode != "none":
        webbrowser.open(url)
        log.info("Opened browser: %s", url)


def ask_mode(last: str, seconds: int = 6) -> str:
    """Ask Browser/Window on the console. Enter or timeout keeps the last choice."""
    if not sys.stdin or not sys.stdin.isatty() or os.name != "nt":
        return last
    import msvcrt

    default = "B" if last == "browser" else "W"
    print(f"\n  Open ALIAS in  [B]rowser  or  [W]indow ?   (Enter = {default}, auto in {seconds}s) ",
          end="", flush=True)
    deadline = time.time() + seconds
    while time.time() < deadline:
        if msvcrt.kbhit():
            key = msvcrt.getwch().lower()
            if key == "b":
                print("Browser"); return "browser"
            if key == "w":
                print("Window"); return "window"
            if key in ("\r", "\n"):
                break
        time.sleep(0.05)
    print("Browser" if last == "browser" else "Window")
    return last


# ---------------------------------------------------------------- worker
class WorkerSupervisor:
    """Starts the background worker process and restarts it if it dies."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.stopping = threading.Event()
        self.restarts = 0

    def _spawn(self) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen([sys.executable, "-m", "alias", "worker", "--parent", str(os.getpid())],
                                     cwd=str(APP_DIR), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=flags)
        self.started = time.time()
        log.info("Worker started (pid %s).", self.proc.pid)

    def _watch(self) -> None:
        backoff = 1.0
        self._spawn()
        while not self.stopping.wait(1.0):
            if self.proc.poll() is None:
                if time.time() - self.started > 60:
                    backoff = 1.0          # it ran fine for a while: reset the back-off
                continue
            log.warning("Worker exited with code %s; restarting in %.0fs. See logs/worker_latest.log.",
                        self.proc.returncode, backoff)
            self.restarts += 1
            if self.stopping.wait(backoff):
                break
            backoff = min(backoff * 2, 30.0)
            self._spawn()

    def start(self) -> None:
        threading.Thread(target=self._watch, daemon=True).start()

    def stop(self) -> None:
        self.stopping.set()
        if not self.proc or self.proc.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            self.proc.kill()


class ServerController:
    """What /api/app/* can do when ALIAS runs from ALIAS.bat (browser or Edge window, with a console)."""
    mode = "server"

    def __init__(self, url: str, ui_mode: str):
        self.url, self.ui_mode, self.server = url, ui_mode, None

    def focus(self) -> None:
        open_ui(self.url, self.ui_mode)

    def quit(self) -> None:
        if self.server is not None:
            log.info("Quit requested.")
            self.server.should_exit = True


# ---------------------------------------------------------------- launch
def launch(mode: str | None = None, port: int | None = None) -> int:
    log_path = setup_logging()
    log.info("ALIAS %s starting from %s", __version__, APP_DIR)

    settings = load_settings()
    if mode is None:
        mode = ask_mode(settings.launch_mode)
    if mode in ("browser", "window") and mode != settings.launch_mode:
        settings.launch_mode = mode
        save_settings(settings)

    existing = running_instance()
    if existing:
        url = f"http://127.0.0.1:{existing}/"
        try:
            running_mode = json.loads(_instance_file().read_text(encoding="utf-8")).get("mode")
        except Exception:
            running_mode = None
        if running_mode == "app":
            from alias.app import post
            post(existing, "/api/app/focus")
            log.info("The ALIAS app is already running; brought its window to the front.")
            return 0
        log.info("ALIAS is already running at %s; opening it instead of starting a second copy.", url)
        open_ui(url, mode)
        return 0

    import uvicorn

    from alias.db import Store
    from alias.server import create_app

    sock = bind_free_port(port)
    bound_port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{bound_port}/"

    store = Store(data_dir() / "alias.sqlite3")
    controller = ServerController(url, mode or "browser")
    app = create_app(store, data_dir(), app_controller=controller)
    config = uvicorn.Config(app, log_level="warning", access_log=False, log_config=None)
    server = uvicorn.Server(config)
    controller.server = server

    def _after_start() -> None:
        for _ in range(200):
            if _health(bound_port, timeout=0.5):
                _instance_file().write_text(json.dumps({"pid": os.getpid(), "port": bound_port, "mode": "server",
                                                       "started": time.time()}), encoding="utf-8")
                print(f"\n  ALIAS is running at {url}\n  Keep this window open. Close it (or press Ctrl+C) to stop ALIAS.\n",
                      flush=True)
                open_ui(url, mode or "browser")
                return
            time.sleep(0.1)
        log.error("Server did not answer /api/health within 20 s. See %s", log_path)

    threading.Thread(target=_after_start, daemon=True).start()
    worker = WorkerSupervisor()
    worker.start()
    try:
        server.run(sockets=[sock])
    finally:
        worker.stop()
        store.close()
        try:
            info = json.loads(_instance_file().read_text(encoding="utf-8"))
            if info.get("pid") == os.getpid():
                _instance_file().unlink()
        except Exception:
            pass
        log.info("ALIAS stopped.")
    return 0


def diagnostics() -> str:
    settings = load_settings()
    lines = [
        f"ALIAS {__version__}",
        f"App folder : {APP_DIR}",
        f"Data folder: {data_dir()}",
        f"Python     : {sys.version.split()[0]} at {sys.executable}",
        f"Windows    : {platform.platform()}",
        f"Edge       : {find_edge() or 'not found'}",
        f"Running    : {running_instance() or 'no'}",
        f"Model URL  : {settings.lm_url}  (model {settings.model})",
    ]
    try:
        from alias.llm import ModelClient
        client = ModelClient(settings.lm_url)
        h = client.health()
        client.close()
        lines.append("LM Studio  : " + (f"ok, models: {', '.join(h['models'])}" if h["ok"] else h["error"]["message"]))
    except Exception as exc:
        lines.append(f"LM Studio  : check failed ({exc})")
    chat = settings.roles.get("chat")
    if chat and chat.engine != "lmstudio":
        engine = settings.engines.get(chat.engine)
        url = engine.base_url if engine else "(engine not configured)"
        lines.append(f"Chat role  : {chat.model or settings.model} on {chat.engine} at {url}")
        if engine:
            try:
                from alias.llm import ModelClient
                client = ModelClient(engine.base_url)
                h = client.health()
                client.close()
                lines.append(f"{chat.engine:<11}: " + (f"ok, models: {', '.join(h['models'])}" if h["ok"] else h["error"]["message"]))
            except Exception as exc:
                lines.append(f"{chat.engine:<11}: check failed ({exc})")
    return "\n".join(lines)
