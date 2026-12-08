"""ALIAS as a Windows app (SPEC §6f): ``pythonw -m alias app`` (started by ALIAS.exe).

One windowless process holds the native window (pywebview on Qt WebEngine / PySide6), the
server (uvicorn, in a thread), the tray icon and the worker supervisor.

* One copy at a time: a named mutex. A second launch asks the running copy to
  bring its window to the front and exits.
* The window opens at once on a startup screen that runs the startup checks.
  A failed check (LM Studio not answering) offers Retry / Continue anyway.
* Closing the window quits ALIAS, unless a project is running: then the page
  asks whether to keep working in the tray or stop.
* Quit (window, tray or ``POST /api/app/quit``) stops the server and worker.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path
from typing import Any

from alias import __version__
from alias.config import APP_DIR, data_dir, load_settings, logs_dir

log = logging.getLogger("alias.app")

ICON_ICO = APP_DIR / "alias" / "web" / "alias.ico"
STARTUP_HTML = APP_DIR / "alias" / "web" / "startup.html"
APP_ID = "ALIAS.LocalAIWorkstation"
ERROR_ALREADY_EXISTS = 183
RECHECK_S = 4.0                  # startup screen: re-run the checks this often while a problem shows


# ------------------------------------------------------------ helpers
def mutex_name(app_dir: Path = APP_DIR) -> str:
    """Per install folder, so a second checkout of ALIAS doesn't block this one."""
    return "Local\\ALIAS-" + hashlib.sha1(str(app_dir).lower().encode()).hexdigest()[:12]


def acquire_single_instance(name: str | None = None) -> tuple[Any, bool]:
    """(handle, already_running). Keep the handle alive for the life of the process."""
    if os.name != "nt":
        return None, False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    handle = k32.CreateMutexW(None, False, name or mutex_name())
    return handle, ctypes.get_last_error() == ERROR_ALREADY_EXISTS


def dark_title_bar(title_prefix: str = "ALIAS", wait_s: float = 5.0) -> bool:
    """Give our window(s) the dark Windows title bar, to match the dark UI. Cosmetic: never fails."""
    if os.name != "nt":
        return False
    try:
        from ctypes import wintypes as wt
        user32, dwm = ctypes.windll.user32, ctypes.windll.dwmapi
        me, hits = os.getpid(), []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def each(hwnd, _):
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == me and user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, buf, 256)
                if buf.value.startswith(title_prefix):
                    hits.append(hwnd)
            return True

        deadline = time.monotonic() + wait_s
        while not hits and time.monotonic() < deadline:     # the window may not be shown yet
            user32.EnumWindows(each, 0)
            if not hits:
                time.sleep(0.1)
        on = ctypes.c_int(1)
        for hwnd in hits:
            for attr in (20, 19):                            # DWMWA_USE_IMMERSIVE_DARK_MODE (new, old builds)
                if dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), ctypes.sizeof(on)) == 0:
                    break
            user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0027)   # NOSIZE|NOMOVE|NOZORDER|FRAMECHANGED
        return bool(hits)
    except Exception:
        log.debug("dark title bar not applied", exc_info=True)
        return False


def message_box(text: str, title: str = "ALIAS") -> None:
    """Last-resort error display: the app has no console."""
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    else:
        print(text, file=sys.stderr)


def post(port: int, path: str, timeout: float = 3.0) -> dict[str, Any] | None:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except Exception:
        return None


def project_busy(store) -> bool:
    """Is background work in progress that closing would stop?"""
    rows = store.rows("SELECT COUNT(*) AS n FROM projects WHERE status IN ('planning','running')")
    return bool(rows and rows[0]["n"])


def setup_app_logging(fresh: bool = True) -> Path:
    from alias.launcher import setup_logging
    path = setup_logging(fresh)

    def hook(exc_type, exc, tb):
        log.critical("Unhandled error:\n%s", "".join(traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = hook
    threading.excepthook = lambda args: hook(args.exc_type, args.exc_value, args.exc_traceback)
    return path


# ------------------------------------------------------------ the app
class StartupApi:
    """Methods the window's pages call (window.pywebview.api.*): the startup screen's buttons,
    and the file pickers of the Reverse engineering page."""

    def __init__(self, app: "AliasApp"):
        self._app = app

    def retry(self) -> None:
        self._app.decision = "retry"
        self._app.decided.set()

    def proceed(self) -> None:
        self._app.decision = "proceed"
        self._app.decided.set()

    # The Reverse engineering page's Browse buttons (a web page can't learn a file's full path itself).
    def pick_file(self) -> str:
        return self._pick(10)                    # webview.FileDialog.OPEN

    def pick_folder(self) -> str:
        return self._pick(20)                    # webview.FileDialog.FOLDER

    def _pick(self, kind: int) -> str:
        window = self._app.window
        if window is None:
            return ""
        chosen = window.create_file_dialog(kind)
        if not chosen:
            return ""
        return str(chosen if isinstance(chosen, str) else chosen[0])


class AliasApp:
    mode = "app"

    def __init__(self) -> None:
        self.window = None
        self.tray = None
        self.server = None
        self.server_thread: threading.Thread | None = None
        self.worker = None
        self.store = None
        self.url = ""
        self.port = 0
        self.quitting = threading.Event()
        self.decided = threading.Event()
        self.decision = ""

    # -------------------------------------------------- controller (used by the server)
    def focus(self) -> None:
        if self.window is None:
            return
        self.window.show()
        self.window.restore()                    # Qt backend: un-minimize, raise_() and activateWindow()

    def hide(self) -> None:
        if self.window is not None:
            self.window.hide()
            self._notify("ALIAS keeps working in the background. Open it again from the tray icon.")

    def quit(self) -> None:
        if self.quitting.is_set():
            return
        self.quitting.set()
        log.info("Quitting ALIAS.")
        threading.Thread(target=self._quit, daemon=True).start()
        threading.Thread(target=self._force_exit, daemon=True).start()

    def _force_exit(self, after_s: float = 8.0) -> None:
        """If the window doesn't close (a broken web engine, a hung page), stop anyway: Quit must quit."""
        time.sleep(after_s)
        log.warning("The window did not close within %.0f s; stopping ALIAS directly.", after_s)
        try:
            self.shutdown()
        finally:
            logging.shutdown()
            os._exit(0)

    def _quit(self) -> None:
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        if self.window is not None:
            try:
                self.window.destroy()
            except Exception:
                pass

    # -------------------------------------------------- window events
    def on_closing(self):
        if self.quitting.is_set() or self.store is None:
            return True
        if project_busy(self.store):
            threading.Thread(target=self._ask_close, daemon=True).start()
            return False                         # keep the window; the page asks what to do
        self.quitting.set()
        return True

    def _ask_close(self) -> None:
        asked = False
        try:
            asked = bool(self.window.evaluate_js("window.aliasAskClose ? window.aliasAskClose() : false"))
        except Exception:
            asked = False
        if not asked:                            # page not ready: fall back to a plain dialog
            keep = self.window.create_confirmation_dialog(
                "ALIAS is still working", "A project is running. Keep ALIAS working in the tray?\n\n"
                                          "OK = keep working in the tray    Cancel = stop and quit")
            self.hide() if keep else self.quit()

    # -------------------------------------------------- tray
    def _tray_status(self, _item=None) -> str:
        from alias.worker import status as worker_status
        try:
            w = worker_status(self.store)
            if not w.get("alive"):
                return "Worker: not running"
            return f"Worker: {w.get('state') or 'idle'}" + (f" - {w['detail'][:60]}" if w.get("detail") else "")
        except Exception:
            return "Worker: unknown"

    @staticmethod
    def _preload_chat(runtime: Any) -> None:
        """Load the chat model on a llama.cpp router at launch (as the single-model server did), so
        the first message doesn't wait. Unloading it on the Models page keeps it out until it's needed."""
        try:
            target = runtime.resolve("chat")
            if target.router and runtime.get_settings().engines[target.engine].autostart:
                runtime.ensure(target)
        except Exception as exc:                       # the first message reports a real problem
            log.warning("could not preload the chat model: %s", exc)

    def start_tray(self) -> None:
        try:
            import pystray
            from PIL import Image
        except ImportError:
            log.warning("pystray/Pillow missing: no tray icon.")
            return
        menu = pystray.Menu(
            pystray.MenuItem("Open ALIAS", lambda *_: self.focus(), default=True),
            pystray.MenuItem(self._tray_status, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit ALIAS", lambda *_: self.quit()),
        )
        self.tray = pystray.Icon("ALIAS", Image.open(ICON_ICO), f"ALIAS {__version__}", menu)
        self.tray.run_detached()

    def _notify(self, text: str) -> None:
        try:
            if self.tray is not None:
                self.tray.notify(text, "ALIAS")
        except Exception:
            pass

    # -------------------------------------------------- startup
    def _js(self, code: str) -> None:
        try:
            self.window.evaluate_js(code)
        except Exception:
            pass

    def _screen(self, status: str, steps: list[dict[str, str]], problem: bool = False) -> None:
        self._js(f"aliasStartup.status({json.dumps(status)}); aliasStartup.checks({json.dumps(steps)}); "
                 f"aliasStartup.problem({'true' if problem else 'false'})")

    def boot(self) -> None:
        """Runs once the window is up: server, worker, tray, checks, then the main page."""
        from alias.launcher import WorkerSupervisor, _health, _instance_file, bind_free_port
        from alias.startup import blocking, check, run_checks

        dark_title_bar()
        self._js(f"aliasStartup.version({json.dumps('version ' + __version__)}); "
                 f"aliasStartup.foot({json.dumps('Logs: ' + str(logs_dir()))})")
        steps = [check("server", "ALIAS server", "running", "Starting...")]
        self._screen("Starting ALIAS...", steps)
        try:
            self._start_server(bind_free_port())
        except Exception as exc:
            log.exception("server failed to start")
            steps[0] = check("server", "ALIAS server", "fail", str(exc), "See the log file below, then restart ALIAS.")
            self._screen("ALIAS could not start.", steps)
            return
        for _ in range(200):
            if _health(self.port, timeout=0.5):
                break
            time.sleep(0.1)
        else:
            steps[0] = check("server", "ALIAS server", "fail", "Did not answer within 20 s.",
                             "See the log file below, then restart ALIAS.")
            self._screen("ALIAS could not start.", steps)
            return
        _instance_file().write_text(json.dumps({"pid": os.getpid(), "port": self.port, "mode": self.mode,
                                                "started": time.time()}), encoding="utf-8")
        steps[0] = check("server", "ALIAS server", "ok", f"Running on this PC only ({self.url}).")
        self.worker = WorkerSupervisor()
        self.worker.start()
        steps.append(check("worker", "Background worker", "ok", "Started (runs projects and indexing)."))
        self.start_tray()

        core = self.server.config.app.state.core
        for engine_id in core.runtime.engines.autostart_ids():
            core.runtime.engines.start_background(engine_id)   # e.g. llama-server; chat waits for it if needed
        threading.Thread(target=self._preload_chat, args=(core.runtime,), name="preload-chat", daemon=True).start()

        def checks() -> list[dict[str, str]]:
            return run_checks(load_settings(), lms_exe=core.runtime.lms_exe, hardware=core.runtime.hardware.profile,
                              engines=core.runtime.engines)

        results = None
        while not self.quitting.is_set():
            if results is None:
                self._screen("Checking LM Studio and your hardware...", steps + [
                    check("lmstudio", "LM Studio", "running", "Checking...")])
                results = checks()
            for r in results:
                (log.warning if r["status"] != "ok" else log.info)("startup check %s: %s - %s", r["id"], r["status"], r["detail"])
            if not blocking(results):
                self._screen("Ready.", steps + results)
                time.sleep(0.6)
                break
            self._screen("Something needs your attention. ALIAS checks again every few seconds.",
                         steps + results, problem=True)
            self.decided.clear()
            results = None
            while not self.decided.wait(RECHECK_S) and not self.quitting.is_set():
                again = checks()                     # fixed meanwhile (LM Studio started)? go on by itself
                if not blocking(again):
                    log.info("startup problem solved while waiting")
                    results = again
                    break
            if self.decided.is_set() and self.decision == "proceed":
                break
        if not self.quitting.is_set():
            self._allow_microphone()
            self.window.load_url(self.url)

    def _allow_microphone(self) -> None:
        """Dictation records the microphone in the page. pywebview answers Qt's old permission signal;
        Qt 6.8+ also has permissionRequested. Grant the microphone only, and only to ALIAS's own page."""
        try:
            from PySide6.QtWebEngineCore import QWebEnginePermission
            page = self.window.native.webview.page()
        except Exception as exc:
            log.info("microphone permission hook not installed: %s", exc)
            return
        origin = self.url.rstrip("/")

        def on_request(permission) -> None:
            ours = permission.origin().toString().rstrip("/") == origin
            if ours and permission.permissionType() == QWebEnginePermission.PermissionType.MediaAudioCapture:
                permission.grant()
            else:
                permission.deny()

        page.permissionRequested.connect(on_request)

    def _start_server(self, sock) -> None:
        import uvicorn

        from alias.db import Store
        from alias.server import create_app

        self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        self.store = Store(data_dir() / "alias.sqlite3")
        app = create_app(self.store, data_dir(), app_controller=self)
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, log_config=None))
        self.server_thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]},
                                              name="alias-server", daemon=True)
        self.server_thread.start()

    def shutdown(self) -> None:
        from alias.launcher import _instance_file
        self.quitting.set()
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        if self.worker is not None:
            self.worker.stop()
        if self.server is not None:
            try:                                             # engines ALIAS started (llama-server); yours keep running
                self.server.config.app.state.core.runtime.engines.stop_started()
            except Exception:
                log.exception("could not stop the engines ALIAS started")
            self.server.should_exit = True
            if self.server_thread is not None:
                self.server_thread.join(timeout=10)
        if self.store is not None:
            self.store.close()
        try:
            info = json.loads(_instance_file().read_text(encoding="utf-8"))
            if info.get("pid") == os.getpid():
                _instance_file().unlink()
        except Exception:
            pass
        log.info("ALIAS stopped.")


# ------------------------------------------------------------ entry
def run() -> int:
    handle, running = acquire_single_instance()
    log_path = setup_app_logging(fresh=not running)      # never truncate the running copy's log
    log.info("ALIAS %s app starting from %s", __version__, APP_DIR)
    if running:
        from alias.launcher import running_instance
        for _ in range(60):                      # the other copy may still be starting
            port = running_instance()
            if port:
                if os.name == "nt":                  # we were started by the user's click, so we may hand
                    try:                             # the foreground to the running copy (ASFW_ANY)
                        ctypes.windll.user32.AllowSetForegroundWindow(-1)
                    except Exception:
                        pass
                post(port, "/api/app/focus")
                log.info("ALIAS is already running (port %s); brought it to the front.", port)
                return 0
            time.sleep(0.5)
        message_box("ALIAS is already starting. If no window appears, see the logs folder:\n" + str(logs_dir()))
        return 1

    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass
    # The window is Qt WebEngine (PySide6), which brings its own browser engine: ALIAS does not
    # use Edge or WebView2 (SPEC §6f.1). qtpy must pick PySide6 even if another Qt binding exists.
    os.environ["QT_API"] = "pyside6"
    try:
        import webview
        import qtpy.QtWebEngineWidgets  # noqa: F401  (fail here, with a clear message, not inside webview)
    except Exception as exc:
        log.exception("window libraries missing")
        message_box(f"ALIAS can't open its window: {exc}\n\nRun ALIAS.bat once to repair the installation.")
        return 1

    app = AliasApp()
    try:
        app.window = webview.create_window(
            f"ALIAS {__version__}", html=STARTUP_HTML.read_text(encoding="utf-8"), js_api=StartupApi(app),
            width=1280, height=860, min_size=(820, 560), background_color="#0d1117", text_select=True)
        app.window.events.closing += app.on_closing
        storage = data_dir() / "webview"
        storage.mkdir(parents=True, exist_ok=True)
        webview.start(app.boot, gui="qt", private_mode=False, storage_path=str(storage),
                      icon=str(ICON_ICO) if ICON_ICO.exists() else None)
    except Exception:
        log.exception("app window failed")
        message_box(f"ALIAS stopped because of an error. Details are in:\n{log_path}")
        return 1
    finally:
        app.shutdown()
        del handle
    return 0
