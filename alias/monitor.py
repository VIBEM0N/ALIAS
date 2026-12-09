"""Live monitor for the UI: what the PC is doing (CPU, RAM, GPU) and what the model is doing (tokens).

Polled every second or two by the monitor widget while something runs. Everything is read-only, quick
(short timeouts) and never raises: anything it can't read is left out.

Token counts come from llama-server's ``/slots``: the prompt size, how much of it is processed, and the
tokens generated so far in the current reply. The speed is worked out here from two readings of the same
task. LM Studio has no such endpoint, so its replies show their speed only when they finish.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from typing import Any, Callable

import httpx

from alias.engines import root_url
from alias.hardware import Hardware

GIB = 1024 ** 3


def _filetime(ft) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


class _CpuMeter:
    """Whole-PC CPU use since the previous reading (Windows GetSystemTimes)."""

    def __init__(self):
        self._prev: tuple[int, int] | None = None

    def read(self) -> float | None:
        if sys.platform != "win32":
            return None

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]
        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        now = (_filetime(idle), _filetime(kernel) + _filetime(user))      # kernel time includes idle time
        prev, self._prev = self._prev, now
        if prev is None:
            return None
        d_idle, d_total = now[0] - prev[0], now[1] - prev[1]
        return round(max(0.0, min(100.0, 100.0 * (1 - d_idle / d_total))), 1) if d_total > 0 else None


def slot_activity(slot: dict[str, Any]) -> dict[str, Any]:
    """One llama-server slot as {phase, prompt_tokens, prompt_done, generated, n_ctx, task}."""
    nt = slot.get("next_token")
    if isinstance(nt, list):
        nt = nt[0] if nt else {}
    nt = nt or {}
    generated = int(nt.get("n_decoded") or 0)
    prompt = int(slot.get("n_prompt_tokens") or 0)
    done = int(slot.get("n_prompt_tokens_processed") or 0) + int(slot.get("n_prompt_tokens_cache") or 0)
    if not slot.get("is_processing"):
        phase = "idle"
    elif generated == 0:
        phase = "reading"                       # processing the prompt, nothing generated yet
    else:
        phase = "writing"
    return {"phase": phase, "prompt_tokens": prompt, "prompt_done": min(done, prompt) if prompt else done,
            "generated": generated, "n_ctx": slot.get("n_ctx"), "task": slot.get("id_task")}


class Monitor:
    def __init__(self, get_settings: Callable[[], Any], hardware: Hardware | None = None,
                 http_get: Callable[..., Any] | None = None, clock: Callable[[], float] = time.time,
                 is_local: Callable[[str], bool] | None = None):
        self.get_settings = get_settings
        self.hardware = hardware or Hardware()
        self.http_get = http_get or (lambda url, timeout: httpx.get(url, timeout=timeout))
        self.clock = clock
        self.is_local = is_local or (lambda url: any(h in url for h in ("127.0.0.1", "localhost", "[::1]")))
        self._cpu = _CpuMeter()
        self._lock = threading.Lock()
        self._last: dict[str, tuple[Any, int, float, str]] = {}  # slot -> (task, generated, time, phase)
        self._rates: dict[str, float] = {}

    # ---------------------------------------------------------------- resources
    def resources(self) -> dict[str, Any]:
        hw = self.hardware.profile(max_age=1.5)
        ram_total, ram_free = hw.get("ram_total_gib"), hw.get("ram_free_gib")
        return {"cpu_pct": self._cpu.read(),
                "ram_total_gib": ram_total,
                "ram_used_gib": round(ram_total - ram_free, 1) if ram_total is not None and ram_free is not None else None,
                "gpus": [{k: g.get(k) for k in ("index", "name", "vram_total_gib", "vram_used_gib", "utilization_pct",
                                                 "temperature_c")} for g in hw.get("gpus", [])]}

    # ---------------------------------------------------------------- models
    def _get_json(self, url: str) -> Any:
        try:
            r = self.http_get(url, timeout=1.5)
            return r.json() if r.status_code == 200 else None
        except Exception:
            return None

    def models(self) -> list[dict[str, Any]]:
        out = []
        settings = self.get_settings()
        for engine_id, cfg in (getattr(settings, "engines", None) or {}).items():
            if not self.is_local(cfg.base_url):
                continue
            root = root_url(cfg.base_url)
            listed = self._get_json(f"{root}/models")
            if not isinstance(listed, dict):
                continue
            loaded = [m.get("id") for m in listed.get("data", [])
                      if (m.get("status") or {}).get("value", "loaded") == "loaded" and m.get("id")]
            for model in loaded:
                slots = self._get_json(f"{root}/slots?model={model}")
                if slots is None:
                    slots = self._get_json(f"{root}/slots")       # a single-model server
                if not isinstance(slots, list):
                    continue
                for slot in slots:
                    a = slot_activity(slot)
                    a.update({"engine": engine_id, "model": model, "tok_s": self._rate(f"{engine_id}/{model}/{slot.get('id')}", a)})
                    out.append(a)
        return out

    def _rate(self, key: str, a: dict[str, Any]) -> float | None:
        """Tokens per second from the previous reading of the same task; kept while the reply goes on."""
        now = self.clock()
        with self._lock:
            prev = self._last.get(key)
            self._last[key] = (a["task"], a["generated"], now, a["phase"])
            if a["phase"] != "writing":
                self._rates.pop(key, None)
                return None
            # Only between two readings of the same reply while it is being written: an earlier idle or
            # prompt reading would count tokens written before it as if they came in this interval.
            if prev and prev[3] == "writing" and prev[0] == a["task"] and now > prev[2] and a["generated"] >= prev[1]:
                if a["generated"] > prev[1]:
                    self._rates[key] = round((a["generated"] - prev[1]) / (now - prev[2]), 1)
            elif not prev or prev[0] != a["task"] or prev[3] != "writing":
                self._rates.pop(key, None)
            return self._rates.get(key)

    def snapshot(self) -> dict[str, Any]:
        """One reading; several windows polling at once share it for about a second."""
        with self._lock:
            cached = getattr(self, "_snap", None)
            if cached and self.clock() - cached["at"] < 0.9:
                return cached
        snap = {"at": self.clock(), "resources": self.resources(), "models": self.models()}
        with self._lock:
            self._snap = snap
        return snap
