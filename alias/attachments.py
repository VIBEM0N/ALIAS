"""Files and folders you attach with the + button under the chat box.

They are copied into the chat's workspace under ``attachments/``: the model reads the copies with its
file tools (read_file / list_files) and never touches your originals. Small text files are also put
into the message itself, so the model sees them without a tool call.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from alias.artifacts import PathError, safe_join

ROOT = "attachments"
MAX_FILE = 50 * 1024 * 1024
INLINE_FILE = 8_000              # characters: a text file up to this size goes into the message
INLINE_TOTAL = 16_000            # ...and all inlined files of one message together
LIST_FOLDER = 60                 # files of an attached folder named in the message
_BAD = re.compile(r'[<>:"|?*\x00-\x1f]')


def _clean(part: str) -> str:
    p = _BAD.sub("_", part).strip().rstrip(".")
    if not p or p in (".", ".."):
        raise PathError(f"'{part}' is not a usable file name.")
    return p[:120]


def _clean_rel(rel: str) -> str:
    parts = [p for p in rel.replace("\\", "/").split("/") if p.strip() not in ("", ".", "..")]
    if not parts or len(parts) > 24:
        raise PathError(f"'{rel}' is not a usable path.")
    return "/".join(_clean(p) for p in parts)


def _free(base: Path, name: str) -> Path:
    """base/name, or base/'name (2)' ... if that exists."""
    stem, suffix = (Path(name).stem, Path(name).suffix) if "." in name[1:] else (name, "")
    candidate, n = base / name, 2
    while candidate.exists():
        candidate = base / f"{stem} ({n}){suffix}"
        n += 1
    return candidate


def new_folder(workspace: Path, name: str) -> str:
    root = safe_join(workspace, ROOT)
    root.mkdir(parents=True, exist_ok=True)
    folder = _free(root, _clean(name))
    folder.mkdir()
    return folder.relative_to(workspace).as_posix()


def target(workspace: Path, name: str, folder: str = "") -> Path:
    """Where an uploaded file goes. Without ``folder``: attachments/<name> (a free name)."""
    if folder:
        base = safe_join(workspace, folder)
        if not folder.replace("\\", "/").startswith(ROOT + "/") or not base.is_dir():
            raise PathError("Reserve the folder first (POST .../attachments/folder).")
        path = safe_join(base, _clean_rel(name))
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    root = safe_join(workspace, ROOT)
    root.mkdir(parents=True, exist_ok=True)
    return _free(root, _clean(Path(name.replace("\\", "/")).name))


def _inside(workspace: Path, rel: str) -> Path:
    rel = rel.replace("\\", "/").rstrip("/")
    if not rel.startswith(ROOT + "/"):
        raise PathError(f"'{rel}' is not an attachment.")
    return safe_join(workspace, rel)


def _text_of(path: Path) -> str | None:
    """The file's text if it is small UTF-8 text, else None."""
    try:
        if path.stat().st_size > INLINE_FILE * 4:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text if len(text) <= INLINE_FILE else None


def describe(workspace: Path, paths: list[str]) -> list[dict[str, Any]]:
    """What is attached, for the message's meta (and the model). Raises for a path that isn't there."""
    out: list[dict[str, Any]] = []
    budget = INLINE_TOTAL
    for rel in dict.fromkeys(paths):
        path = _inside(workspace, rel)
        relposix = path.relative_to(workspace).as_posix()
        if path.is_dir():
            files = sorted(p for p in path.rglob("*") if p.is_file())
            out.append({"path": relposix + "/", "name": path.name, "kind": "folder", "files": len(files),
                        "size": sum(p.stat().st_size for p in files),
                        "list": [p.relative_to(workspace).as_posix() for p in files[:LIST_FOLDER]]})
        elif path.is_file():
            item: dict[str, Any] = {"path": relposix, "name": path.name, "kind": "file", "size": path.stat().st_size}
            text = _text_of(path)
            if text is not None and len(text) <= budget:
                item["text"] = text
                budget -= len(text)
            out.append(item)
        else:
            raise FileNotFoundError(f"The attachment '{rel}' isn't there any more. Attach it again.")
    return out


def remove(workspace: Path, rel: str) -> bool:
    path = _inside(workspace, rel)
    if path.is_dir():
        shutil.rmtree(path)
        return True
    if path.is_file():
        path.unlink()
        return True
    return False


def note_for_model(files: list[dict[str, Any]]) -> str:
    """The text added to the user's message in the model's history."""
    if not files:
        return ""
    lines = ["[The user attached these. They are copies in your workspace: read them with read_file, "
             "list a folder with list_files. The text of small files is included below.]"]
    for f in files:
        if f["kind"] == "folder":
            lines.append(f"- folder {f['path']} ({f['files']} files, {_size(f['size'])})")
            lines += [f"    {p}" for p in f.get("list", [])]
            if f["files"] > len(f.get("list", [])):
                lines.append(f"    ... and {f['files'] - len(f['list'])} more (use list_files)")
        else:
            lines.append(f"- {f['path']} ({_size(f['size'])})")
    for f in files:
        if f.get("text") is not None:
            lines.append(f"\n--- {f['path']} ---\n{f['text']}\n--- end of {f['path']} ---")
    return "\n".join(lines)


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1048576:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1048576:.1f} MB"
