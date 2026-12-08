"""Move files and folders to the Windows Recycle Bin (so a deleted chat's files can be restored)."""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import sys
from pathlib import Path

log = logging.getLogger(__name__)

FO_DELETE = 3
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("wFunc", ctypes.c_uint), ("pFrom", ctypes.c_wchar_p),
                ("pTo", ctypes.c_wchar_p), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", ctypes.c_int),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", ctypes.c_wchar_p)]


def to_recycle_bin(path: Path | str) -> bool:
    """Recycle one file or folder. Returns False if it didn't exist. Off Windows it is deleted."""
    p = Path(path)
    if not p.exists():
        return False
    if sys.platform != "win32":
        shutil.rmtree(p) if p.is_dir() else p.unlink()
        return True
    op = _SHFILEOPSTRUCTW(wFunc=FO_DELETE, pFrom=os.path.abspath(p) + "\0\0",
                          fFlags=FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0 or op.fAnyOperationsAborted or p.exists():
        raise OSError(f"Could not move {p} to the Recycle Bin (code {rc}).")
    return True
