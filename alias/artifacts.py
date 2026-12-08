"""Artifact registry: the only way a file becomes visible in Chat.

Every file a tool produces is registered here with its owner (conversation,
optional project, job), a SHA-256 hash and a verification result for its type.
Chat renders download links from this table, never from model text, so a model
cannot "claim" a file into existence or leak another owner's file.
"""

from __future__ import annotations

import ast
import hashlib
import json
import mimetypes
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alias.db import Store, new_id

TEXT_KINDS = {".md": "markdown", ".txt": "text", ".csv": "csv", ".log": "text", ".ini": "text",
              ".toml": "text", ".yaml": "text", ".yml": "text", ".xml": "text", ".css": "text",
              ".js": "javascript", ".ts": "text", ".bat": "text", ".ps1": "text", ".c": "text",
              ".cpp": "text", ".h": "text", ".java": "text", ".rs": "text", ".go": "text", ".sql": "text"}
MAX_TEXT_VERIFY = 20 * 1024 * 1024


class PathError(ValueError):
    """A requested path escapes its workspace or is otherwise unusable."""


def safe_join(root: Path, relpath: str) -> Path:
    """Resolve ``relpath`` inside ``root``; refuse anything that escapes it."""
    rel = (relpath or "").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
        raise PathError(f"Path must be relative to the workspace, got '{relpath}'.")
    root = root.resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise PathError(f"Path '{relpath}' is outside the workspace.")
    return target


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Verification:
    status: str          # "verified" | "failed" | "unverified"
    kind: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"status": self.status, "kind": self.kind, "detail": self.detail}


def verify_file(path: Path) -> Verification:
    """Check that a file really is what its extension says. Cheap, local, deterministic."""
    ext = path.suffix.lower()
    try:
        size = path.stat().st_size
    except OSError as exc:
        return Verification("failed", "missing", f"File not found: {exc}")
    if size == 0:
        return Verification("failed", ext.lstrip(".") or "file", "File is empty.")

    with path.open("rb") as f:
        head = f.read(16)

    if ext == ".py":
        try:
            ast.parse(_read_text(path), filename=path.name)
            return Verification("verified", "python", "Valid Python syntax.")
        except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
            return Verification("failed", "python", f"Python syntax error: {exc}")
    if ext == ".json":
        try:
            json.loads(_read_text(path))
            return Verification("verified", "json", "Valid JSON.")
        except (ValueError, UnicodeDecodeError) as exc:
            return Verification("failed", "json", f"Invalid JSON: {exc}")
    if ext in (".html", ".htm"):
        try:
            text = _read_text(path)
        except (UnicodeDecodeError, ValueError) as exc:
            return Verification("failed", "html", f"Not UTF-8 text: {exc}")
        ok = "<" in text and ">" in text
        return Verification("verified" if ok else "failed", "html", "Contains HTML markup." if ok else "No HTML tags found.")
    if ext in TEXT_KINDS:
        try:
            text = _read_text(path)
        except (UnicodeDecodeError, ValueError) as exc:
            return Verification("failed", TEXT_KINDS[ext], f"Not UTF-8 text: {exc}")
        if not text.strip():
            return Verification("failed", TEXT_KINDS[ext], "Only whitespace.")
        return Verification("verified", TEXT_KINDS[ext], f"UTF-8 text, {len(text.splitlines())} lines.")

    signatures = {
        ".png": (b"\x89PNG\r\n\x1a\n", "image"), ".jpg": (b"\xff\xd8\xff", "image"), ".jpeg": (b"\xff\xd8\xff", "image"),
        ".gif": (b"GIF8", "image"), ".pdf": (b"%PDF-", "pdf"), ".zip": (b"PK\x03\x04", "zip"),
        ".wav": (b"RIFF", "audio"), ".mp3": (b"ID3", "audio"), ".flac": (b"fLaC", "audio"), ".ogg": (b"OggS", "audio"),
    }
    if ext == ".webp":
        ok = head[:4] == b"RIFF" and head[8:12] == b"WEBP"
        return Verification("verified" if ok else "failed", "image", "WebP signature." if ok else "Not a WebP file.")
    if ext == ".mp4":
        ok = head[4:8] == b"ftyp"
        return Verification("verified" if ok else "failed", "video", "MP4 signature." if ok else "Not an MP4 file.")
    if ext in signatures:
        sig, kind = signatures[ext]
        ok = head.startswith(sig)
        return Verification("verified" if ok else "failed", kind,
                            f"{ext} signature matches." if ok else f"Content does not match {ext} format.")
    if ext in (".exe", ".dll"):
        return _verify_pe(path)
    return Verification("unverified", ext.lstrip(".") or "file", "Stored and hashed; no checker for this type.")


def _verify_pe(path: Path) -> Verification:
    with path.open("rb") as f:
        dos = f.read(64)
        if len(dos) < 64 or dos[:2] != b"MZ":
            return Verification("failed", "executable", "Missing MZ header.")
        offset = int.from_bytes(dos[60:64], "little")
        f.seek(offset)
        if f.read(4) != b"PE\x00\x00":
            return Verification("failed", "executable", "Missing PE signature.")
    # Format only: launching and GUI checks belong to the exe_builder module.
    return Verification("verified", "executable", "Valid Windows PE structure (format only, not run).")


def _read_text(path: Path) -> str:
    if path.stat().st_size > MAX_TEXT_VERIFY:
        raise ValueError("file too large to verify as text")
    return path.read_text(encoding="utf-8")


class ArtifactRegistry:
    def __init__(self, store: Store, data_root: Path):
        self.store = store
        self.data_root = Path(data_root)

    def workspace(self, conversation_id: str, project_id: str | None = None) -> Path:
        base = self.data_root / ("projects" if project_id else "workspaces") / (project_id or conversation_id)
        base.mkdir(parents=True, exist_ok=True)
        return base

    def register(self, conversation_id: str, path: Path, job_id: str | None = None,
                 project_id: str | None = None) -> dict[str, Any]:
        ws = self.workspace(conversation_id, project_id).resolve()
        path = Path(path).resolve()
        if ws not in path.parents:
            raise PathError("Only files inside the owner's workspace can be registered.")
        relpath = path.relative_to(ws).as_posix()
        v = verify_file(path)
        digest = sha256_file(path)
        size = path.stat().st_size
        now = time.time()
        existing = self.store.rows("SELECT id, sha256, version FROM artifacts WHERE conversation_id=? AND relpath=?",
                                   (conversation_id, relpath))
        if existing:
            aid = existing[0]["id"]
            version = existing[0]["version"] + (0 if existing[0]["sha256"] == digest else 1)
            self.store.run(
                "UPDATE artifacts SET job_id=?, kind=?, size=?, sha256=?, status=?, verification=?, version=?, "
                "updated_at=? WHERE id=?",
                (job_id, v.kind, size, digest, v.status, json.dumps(v.as_dict()), version, now, aid),
            )
        else:
            aid = new_id("a")
            self.store.run(
                "INSERT INTO artifacts (id, conversation_id, project_id, job_id, relpath, abspath, kind, size, "
                "sha256, status, verification, version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, conversation_id, project_id, job_id, relpath, str(path), v.kind, size, digest, v.status,
                 json.dumps(v.as_dict()), 1, now, now),
            )
        return self.get(aid)

    def get(self, aid: str) -> dict[str, Any] | None:
        rows = self.store.rows("SELECT * FROM artifacts WHERE id=?", (aid,))
        return _public(rows[0]) if rows else None

    def list_for(self, conversation_id: str) -> list[dict[str, Any]]:
        rows = self.store.rows("SELECT * FROM artifacts WHERE conversation_id=? ORDER BY updated_at DESC",
                               (conversation_id,))
        return [_public(r) for r in rows]

    def search(self, query: str = "", kind: str = "", limit: int = 200) -> list[dict[str, Any]]:
        """All artifacts, newest first, with their owner's name (the Files gallery)."""
        sql = ("SELECT a.*, c.title AS conversation_title, p.name AS project_name FROM artifacts a "
               "LEFT JOIN conversations c ON c.id = a.conversation_id "
               "LEFT JOIN projects p ON p.id = a.project_id WHERE 1=1")
        params: list[Any] = []
        if query.strip():
            sql += " AND (a.relpath LIKE ? OR c.title LIKE ? OR p.name LIKE ?)"
            like = f"%{query.strip()}%"
            params += [like, like, like]
        if kind:
            sql += " AND a.kind = ?"
            params.append(kind)
        sql += " ORDER BY a.updated_at DESC LIMIT ?"
        params.append(max(1, min(limit, 1000)))
        return [_public(r) for r in self.store.rows(sql, params)]

    def file_for_download(self, aid: str) -> tuple[Path, dict[str, Any]] | None:
        """Return the file only if it still exists; re-verify if it changed on disk."""
        rows = self.store.rows("SELECT * FROM artifacts WHERE id=?", (aid,))
        if not rows:
            return None
        row = rows[0]
        path = Path(row["abspath"])
        if not path.is_file():
            return None
        if sha256_file(path) != row["sha256"]:
            refreshed = self.register(row["conversation_id"], path, row["job_id"], row["project_id"])
            return path, refreshed
        return path, _public(row)


def _public(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k != "abspath"}
    out["verification"] = json.loads(row["verification"]) if isinstance(row["verification"], str) else row["verification"]
    out["name"] = Path(row["relpath"]).name
    out["mime"] = mimetypes.guess_type(row["relpath"])[0] or "application/octet-stream"
    return out
