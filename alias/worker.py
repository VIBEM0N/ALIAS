"""Background worker: runs project plans and steps, and embeds notes when idle.

Runs as its own process (``python -m alias worker``), started and restarted by
the launcher, so long work survives closing the browser and a crash in a tool
can't take the UI down. Exactly one worker runs at a time (the ``workers``
row is a lock with a heartbeat). On start it puts steps a dead worker left
'running' back to 'pending'; completed steps are never re-run.

Two lanes (SPEC §6g.3): ``main`` runs ordinary projects and embeds notes; ``rea`` runs
reverse-engineering investigations in its own thread, so a long Ghidra analysis never
blocks a project and the reverse. Each lane has its own status row.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from pathlib import Path

from alias.config import data_dir, load_settings, logs_dir
from alias.core import Core, build_core
from alias.db import Store
from alias.llm import ModelError
from alias.projects import frontier

log = logging.getLogger("alias.worker")
WORKER_ID = "main"                  # the lock row; also the main lane's status
LANES = ("main", "rea")
HEARTBEAT_S = 2.0
STALE_S = 15.0
IDLE_SLEEP_S = 1.5
EMBED_BACKOFF_S = 60.0


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259                               # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class Worker:
    def __init__(self, core: Core, parent_pid: int = 0):
        self.core = core
        self.store = core.store
        self.pid = os.getpid()
        self.parent_pid = parent_pid
        self.stopping = threading.Event()
        self._embed_retry_at = 0.0

    # ------------------------------------------------------------ lock
    def acquire(self) -> bool:
        now = time.time()
        rows = self.store.rows("SELECT * FROM workers WHERE id=?", (WORKER_ID,))
        if rows:
            other = rows[0]
            if other["pid"] != self.pid and pid_alive(other["pid"]) and now - other["heartbeat"] < STALE_S:
                log.error("Another worker (pid %s) is running; exiting.", other["pid"])
                return False
        for lane in LANES:
            self.store.run("INSERT INTO workers (id, pid, started_at, heartbeat, state) VALUES (?,?,?,?, 'idle') "
                           "ON CONFLICT(id) DO UPDATE SET pid=excluded.pid, started_at=excluded.started_at, "
                           "heartbeat=excluded.heartbeat, state='idle', detail=''", (lane, self.pid, now, now))
        return True

    def still_owner(self) -> bool:
        rows = self.store.rows("SELECT pid FROM workers WHERE id=?", (WORKER_ID,))
        return bool(rows) and rows[0]["pid"] == self.pid

    def _state(self, state: str, detail: str = "", lane: str = "main") -> None:
        self.store.run("UPDATE workers SET state=?, detail=?, heartbeat=? WHERE id=? AND pid=?",
                       (state, detail[:300], time.time(), lane, self.pid))

    def _heartbeat_loop(self) -> None:
        while not self.stopping.wait(HEARTBEAT_S):
            try:
                for lane in LANES:
                    self.store.run("UPDATE workers SET heartbeat=? WHERE id=? AND pid=?", (time.time(), lane, self.pid))
                if not self.still_owner():
                    log.error("Lost the worker lock to another process; stopping.")
                    self.stopping.set()
                if self.parent_pid and not pid_alive(self.parent_pid):
                    log.info("ALIAS (pid %s) has stopped; the worker stops too.", self.parent_pid)
                    os._exit(0)       # don't wait for a running model call; the step is recovered next start
            except Exception:
                log.exception("heartbeat failed")

    # ------------------------------------------------------------ main loop
    def run(self) -> int:
        if not self.acquire():
            return 2
        recovered = self.core.projects.recover()
        if recovered:
            log.info("Recovered %d interrupted step(s); they will run again.", recovered)
        threading.Thread(target=self._heartbeat_loop, daemon=True).start()
        rea_lane = threading.Thread(target=self._lane_loop, args=("rea",), name="lane-rea", daemon=True)
        rea_lane.start()
        log.info("Worker %s ready (lanes: %s).", self.pid, ", ".join(LANES))
        self._lane_loop("main")
        rea_lane.join(timeout=5)
        self.core.rea.sessions.close()          # an investigation's live REA session (Ghidra) ends with the worker
        return 0

    def _lane_loop(self, lane: str) -> None:
        while not self.stopping.is_set():
            try:
                worked = self.tick(lane)
            except Exception:
                log.exception("worker tick failed (lane %s)", lane)
                self._state("idle", "last task crashed; see logs/worker_latest.log", lane)
                worked = False
            if not worked:
                self.stopping.wait(IDLE_SLEEP_S)
        self._state("stopped", "", lane)

    def tick(self, lane: str = "main") -> bool:
        """Do one unit of work on a lane. Returns False when there was nothing to do."""
        # campaigns (SPEC §6i) are scheduled from both lanes: either may be busy for an hour with one step
        scheduled = self.core.campaigns is not None and self.core.campaigns.tick()
        work = self.core.projects.next_work(lane)
        if work:
            kind, project = work
            if kind == "plan":
                self._state("planning", project["name"], lane)
                log.info("[%s] Planning project %s", lane, project["id"])
                self.core.projects.plan(project["id"])
            else:
                step = frontier(project["steps"])
                self._state("running", f"{project['name']}: step {step['idx'] + 1} {step['title']}", lane)
                log.info("[%s] Running %s step %d (%s)", lane, project["id"], step["idx"] + 1, step["title"])
                self.core.projects.run_step(project["id"], should_stop=self.stopping.is_set)
            self._state("idle", "", lane)
            return True
        return (self._embed_some() if lane == "main" else False) or scheduled

    def _embed_some(self) -> bool:
        if time.time() < self._embed_retry_at:
            return False
        try:
            n = self.core.brain.embed_pending(limit=32)
        except ModelError as exc:
            log.info("Embedding paused for %ds: %s", EMBED_BACKOFF_S, exc.message)
            self._embed_retry_at = time.time() + EMBED_BACKOFF_S
            return False
        if n:
            self._state("embedding", f"{n} passages")
            return True
        return False


def _lane_status(w: dict | None) -> dict:
    if not w:
        return {"alive": False, "state": "not started", "detail": ""}
    alive = time.time() - w["heartbeat"] < STALE_S and w["state"] != "stopped"
    return {"alive": alive, "pid": w["pid"], "state": w["state"] if alive else "stopped", "detail": w["detail"],
            "heartbeat_age_s": round(time.time() - w["heartbeat"], 1)}


def status(store: Store) -> dict:
    """The main lane's status (as before), plus every lane under 'lanes'."""
    rows = {r["id"]: r for r in store.rows("SELECT * FROM workers")}
    out = _lane_status(rows.get(WORKER_ID))
    out["lanes"] = {lane: _lane_status(rows.get(lane)) for lane in LANES}
    return out


def main(parent_pid: int = 0) -> int:
    path = logs_dir() / "worker_latest.log"
    logging.basicConfig(level=logging.INFO, force=True, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.FileHandler(path, mode="a", encoding="utf-8")])
    root = data_dir()
    store = Store(Path(root) / "alias.sqlite3")
    try:
        core = build_core(store, root, load_settings)
        return Worker(core, parent_pid).run()
    finally:
        store.close()
