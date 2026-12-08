"""Auto-start for other engines (SPEC: "Qwen4-35B-A3B on llama.cpp").

An engine with ``autostart`` is started by ALIAS when something needs it: the app starts it in the
background at launch, and every model request (chat, project steps in the worker, compaction) waits
for it through ``Runtime.ensure``. The start runs ``scripts\\start_llama_server.ps1`` (llama.cpp's
``llama-server``) with the engine's ``start_args`` and the port from its ``base_url``.

* One start at a time across ALIAS processes (a lock file), and never a second copy: a server that
  already answers is used as it is.
* A marker file in ``data\\engines`` records that ALIAS started it; Quit stops only such a server.
  A server you started yourself keeps running.
* ``ALIAS_ENGINE_AUTOSTART=none`` (set by the tests) turns real starts off.
* A router engine (``EngineConfig.router``) starts with no model and the presets file ALIAS
  writes from ``Settings.llama_models`` (alias/llama_models.py); ``sync_presets`` makes a running
  one re-read it. ``stop`` (the Models page) stops an engine whoever started it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from alias.config import APP_DIR, EngineConfig, Settings, data_dir, logs_dir
from alias.llama_models import Router, presets_path, write_presets
from alias.llm import ModelError, _interprocess_lock

log = logging.getLogger("alias.engines")

START_SCRIPT = APP_DIR / "scripts" / "start_llama_server.ps1"
START_TIMEOUT_S = 720.0        # the script itself gives up after 10 minutes
CREATE_NO_WINDOW = 0x08000000

Launcher = Callable[[str, EngineConfig, bool], tuple[bool, str]]   # (engine id, config, stop?) -> (ok, detail)


def root_url(base_url: str) -> str:
    url = base_url.rstrip("/")
    return url[:-3] if url.endswith("/v1") else url


def port_of(base_url: str) -> int:
    p = urlparse(base_url)
    return p.port or (443 if p.scheme == "https" else 80)


def script_launcher(engine_id: str, cfg: EngineConfig, stop: bool = False) -> tuple[bool, str]:
    """Run scripts\\start_llama_server.ps1 (or its -Stop) without a console window."""
    if os.environ.get("ALIAS_ENGINE_AUTOSTART") == "none":
        return False, "engine auto-start is switched off (ALIAS_ENGINE_AUTOSTART=none)"
    if not START_SCRIPT.exists():
        return False, f"{START_SCRIPT} is missing"
    args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(START_SCRIPT)]
    if stop:
        args += ["-Stop"]
    elif cfg.router:                    # no model: the router loads the ones in the presets file on request
        args += ["-Port", str(port_of(cfg.base_url)), "-Presets", str(presets_path(engine_id)),
                 "-ModelsMax", str(cfg.models_max)]
    else:
        args += ["-Port", str(port_of(cfg.base_url)), *shlex.split(cfg.start_args)]
    # Output goes to a file, never a pipe: the server the script starts inherits the script's handles,
    # so a pipe would stay open as long as the server runs and this call would never return.
    out_file = logs_dir() / f"engine_{engine_id}_{'stop' if stop else 'start'}.log"
    try:
        with open(out_file, "w", encoding="utf-8", errors="replace") as fh:
            proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                  timeout=START_TIMEOUT_S, creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
        text = out_file.read_text(encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    lines = [line.strip() for line in text.splitlines()
             if line.strip() and not line.lstrip().startswith(("At ", "+ ", "+", "CategoryInfo", "FullyQualifiedErrorId"))]
    return proc.returncode == 0, " ".join(lines[-3:])[-600:]


class Engines:
    def __init__(self, get_settings: Callable[[], Settings], launcher: Launcher = script_launcher,
                 marker_dir: Path | None = None, http_get: Callable[..., Any] = httpx.get,
                 router_factory: Callable[[str], Router] = Router):
        self.get_settings = get_settings
        self.launcher = launcher
        self.marker_dir = marker_dir
        self.http_get = http_get
        self.router_factory = router_factory
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}
        self._done: dict[str, threading.Event] = {}

    # ------------------------------------------------------------ state
    def _markers(self) -> Path:
        return self.marker_dir or data_dir() / "engines"

    def healthy(self, cfg: EngineConfig) -> bool:
        try:
            r = self.http_get(f"{root_url(cfg.base_url)}/health", timeout=2.0)
            return r.status_code == 200
        except (httpx.HTTPError, OSError):
            return False

    def state(self, engine_id: str) -> dict[str, Any] | None:
        """{state: starting | ready | failed, detail, since} for an engine ALIAS has started (or tried to)."""
        with self._lock:
            s = self._state.get(engine_id)
            return dict(s) if s else None

    def _set(self, engine_id: str, state: str, detail: str = "") -> None:
        with self._lock:
            self._state[engine_id] = {"state": state, "detail": detail, "since": time.time()}

    # ------------------------------------------------------------ start
    def ensure_running(self, engine_id: str, wait: bool = True) -> None:
        """Start an auto-start engine that doesn't answer; with ``wait``, block until it does."""
        cfg = self.get_settings().engines.get(engine_id)
        if cfg is None or not cfg.autostart:
            return
        if self.healthy(cfg):
            if (self.state(engine_id) or {}).get("state") != "ready":
                self._set(engine_id, "ready", "running")
            return
        with self._lock:
            done = self._done.get(engine_id)
            if done is None or done.is_set():                  # nobody is starting it right now
                done = self._done[engine_id] = threading.Event()
                self._state[engine_id] = {"state": "starting", "detail": "", "since": time.time()}
                threading.Thread(target=self._start, args=(engine_id, cfg, done), name=f"engine-{engine_id}",
                                 daemon=True).start()
        if not wait:
            return
        done.wait(START_TIMEOUT_S + 30)
        s = self.state(engine_id) or {}
        if s.get("state") != "ready":
            label = cfg.label or engine_id
            raise ModelError("engine.start_failed", f"ALIAS could not start {label}: {s.get('detail') or 'no answer'}",
                             "See logs\\llama_server.log.err, or start it yourself with scripts\\start_llama_server.ps1.")

    def start_background(self, engine_id: str) -> None:
        self.ensure_running(engine_id, wait=False)

    def _start(self, engine_id: str, cfg: EngineConfig, done: threading.Event) -> None:
        try:
            # One lock per ALIAS data folder and engine (the app and its worker share it; tests don't).
            tag = hashlib.sha1(str(self._markers().resolve()).encode()).hexdigest()[:10]
            with _interprocess_lock(f"alias_engine_{engine_id}_{tag}.lock", timeout=START_TIMEOUT_S):
                if self.healthy(cfg):                          # another ALIAS process started it meanwhile
                    self._set(engine_id, "ready", "running")
                    return
                log.info("starting engine %s (%s)", engine_id, cfg.base_url)
                started = time.time()
                if cfg.router:
                    write_presets(engine_id, self.get_settings().llama_models, self.presets_file(engine_id))
                ok, detail = self.launcher(engine_id, cfg, False)
                if self.healthy(cfg):                          # it answers: ALIAS started it, whatever the script said
                    self._markers().mkdir(parents=True, exist_ok=True)
                    (self._markers() / f"{engine_id}.json").write_text(
                        json.dumps({"engine": engine_id, "base_url": cfg.base_url, "started": time.time()}),
                        encoding="utf-8")
                    log.info("engine %s ready after %.0f s", engine_id, time.time() - started)
                    self._set(engine_id, "ready", f"started by ALIAS in {time.time() - started:.0f} s")
                else:
                    log.warning("engine %s did not start: %s", engine_id, detail)
                    self._set(engine_id, "failed", detail or "it did not answer after starting")
        except Exception as exc:                               # never leave waiters hanging
            log.exception("engine %s start crashed", engine_id)
            self._set(engine_id, "failed", str(exc))
        finally:
            done.set()

    # ------------------------------------------------------------ stop
    def started_by_alias(self) -> list[str]:
        folder = self._markers()
        return sorted(p.stem for p in folder.glob("*.json")) if folder.exists() else []

    def stop_started(self) -> list[str]:
        """Stop the engines ALIAS started (on Quit). Servers you started yourself keep running."""
        stopped = []
        engines = self.get_settings().engines
        for engine_id in self.started_by_alias():
            marker = self._markers() / f"{engine_id}.json"
            cfg = engines.get(engine_id)
            if cfg is not None:
                ok, detail = self.launcher(engine_id, cfg, True)
                log.info("stopping engine %s: %s", engine_id, detail if not ok else "stopped")
                if ok:
                    stopped.append(engine_id)
            marker.unlink(missing_ok=True)
            self._set(engine_id, "stopped", "")
        return stopped

    def stop(self, engine_id: str) -> tuple[bool, str]:
        """Stop an engine now (the Models page), whoever started it. A later model request starts it again."""
        cfg = self.get_settings().engines.get(engine_id)
        if cfg is None:
            raise ModelError("runtime.no_engine", f"There is no engine '{engine_id}'.")
        with self._lock:
            done = self._done.get(engine_id)
        if done is not None and not done.is_set():
            raise ModelError("engine.busy", f"{cfg.label or engine_id} is starting; stop it once it is up.")
        ok, detail = self.launcher(engine_id, cfg, True)
        (self._markers() / f"{engine_id}.json").unlink(missing_ok=True)
        self._set(engine_id, "stopped" if ok else "failed", detail if not ok else "stopped from the Models page")
        log.info("stopped engine %s: %s", engine_id, detail)
        return ok, detail

    # ------------------------------------------------------------ router mode (alias/llama_models.py)
    def presets_file(self, engine_id: str) -> Path:
        return self._markers() / f"{engine_id}_models.ini"

    def router(self, engine_id: str) -> Router:
        cfg = self.get_settings().engines.get(engine_id)
        if cfg is None or not cfg.router:
            raise ModelError("runtime.no_engine", f"'{engine_id}' isn't a llama.cpp router engine.")
        return self.router_factory(cfg.base_url)

    def sync_presets(self, settings: Settings | None = None) -> list[str]:
        """Rewrite each router's presets file; a running router re-reads a changed one. Returns those changed."""
        s = settings or self.get_settings()
        changed = []
        for engine_id, cfg in s.engines.items():
            if not cfg.router or not write_presets(engine_id, s.llama_models, self.presets_file(engine_id)):
                continue
            changed.append(engine_id)
            if self.healthy(cfg):
                r = self.router_factory(cfg.base_url)
                try:
                    r.models(reload=True)
                except ModelError as exc:
                    log.warning("router %s did not reload its presets: %s", engine_id, exc.message)
                finally:
                    r.close()
        return changed

    def autostart_ids(self, settings: Settings | None = None) -> list[str]:
        """Auto-start engines that some role uses."""
        s = settings or self.get_settings()
        used = {cfg.engine for cfg in s.roles.values()}
        return [k for k, cfg in s.engines.items() if cfg.autostart and k in used]
