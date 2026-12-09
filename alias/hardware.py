"""What this PC has for running models: GPUs (via nvidia-smi) and system RAM.

Used by the Models page and the memory budget (alias/runtime.py). Every probe is
read-only, cached for a few seconds and never raises: missing tools just mean
"unknown".
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

GIB = 1024 ** 3
CACHE_S = 5.0

Runner = Callable[..., subprocess.CompletedProcess]

_QUERY = "index,name,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu"


def _nvidia_smi() -> str | None:
    found = shutil.which("nvidia-smi")
    if found:
        return found
    candidate = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe")
    return candidate if os.path.exists(candidate) else None


def parse_gpus(csv_text: str) -> list[dict[str, Any]]:
    gpus = []
    for line in csv_text.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            idx, name, total, used, free = int(parts[0]), parts[1], float(parts[2]), float(parts[3]), float(parts[4])
        except ValueError:
            continue
        util = temp = None
        if len(parts) > 5:
            try:
                util = float(parts[5])
            except ValueError:
                pass
        if len(parts) > 6:
            try:
                temp = float(parts[6])
            except ValueError:
                pass
        gpus.append({"index": idx, "name": name, "vendor": "nvidia",
                     "vram_total_gib": round(total / 1024, 2), "vram_used_gib": round(used / 1024, 2),
                     "vram_free_gib": round(free / 1024, 2), "utilization_pct": util, "temperature_c": temp})
    return gpus


def detect_gpus(runner: Runner = subprocess.run) -> list[dict[str, Any]]:
    exe = _nvidia_smi()
    if not exe:
        return []
    try:
        out = runner([exe, f"--query-gpu={_QUERY}", "--format=csv,noheader,nounits"], capture_output=True,
                     text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_gpus(out.stdout or "") if out.returncode == 0 else []


def system_ram() -> dict[str, float | None]:
    if sys.platform == "win32":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(MemoryStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return {"ram_total_gib": round(status.ullTotalPhys / GIB, 1), "ram_free_gib": round(status.ullAvailPhys / GIB, 1)}
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        free = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_AVPHYS_PAGES")
        return {"ram_total_gib": round(total / GIB, 1), "ram_free_gib": round(free / GIB, 1)}
    except (ValueError, OSError, AttributeError):
        return {"ram_total_gib": None, "ram_free_gib": None}


class Hardware:
    def __init__(self, runner: Runner = subprocess.run, gpus: Callable[[], list[dict[str, Any]]] | None = None):
        self._gpus = gpus or (lambda: detect_gpus(runner))
        self._cache: tuple[float, dict[str, Any]] | None = None

    def profile(self, fresh: bool = False, max_age: float = CACHE_S) -> dict[str, Any]:
        if self._cache and not fresh and time.time() - self._cache[0] < max_age:
            return self._cache[1]
        gpus = self._gpus()
        prof = {"gpus": gpus, **system_ram(),
                "vram_total_gib": round(sum(g["vram_total_gib"] for g in gpus), 2),
                "vram_free_gib": round(sum(g["vram_free_gib"] for g in gpus), 2),
                "detected_at": time.time()}
        self._cache = (time.time(), prof)
        return prof
