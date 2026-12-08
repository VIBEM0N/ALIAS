"""Second brain. See docs/SECOND_BRAIN.md and SPEC section 6d.

* ``vault/``: Obsidian-compatible Markdown, organized by PARA, git-versioned.
  The vault is authoritative for knowledge content; you may edit it in Obsidian.
* SQLite ``notes`` + ``notes_fts`` + ``note_chunks``: a rebuildable index of the
  vault (keywords, and embedding vectors for meaning-based search).
* ``_profile/``: small core memory that goes into every system prompt.
* ``_index.md``: auto-generated "where things live" router, also in the prompt.
* Conversations are captured into ``00_Inbox/Conversations``.
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from alias.artifacts import PathError, safe_join
from alias.db import Store
from alias.embeddings import DOC_PREFIX, QUERY_PREFIX, Embedder

log = logging.getLogger("alias.brain")

PARA = ["00_Inbox", "01_Projects", "02_Areas", "03_Resources", "04_Archive"]
SPECIAL = ["_sources", "_skills", "_profile"]
CONVERSATIONS = "00_Inbox/Conversations"
INDEX_NOTE = "_index.md"
PROFILE_LIMIT = 3000
INDEX_LIMIT = 1800
CHUNK_CHARS = 1000
MAX_CHUNKS = 40
# Calibrated on nomic-embed-text v1.5 (2026-12-07): related passages scored 0.63-0.70, unrelated
# 0.44-0.61. An absolute floor alone can't separate them; "close to the best match" can.
MIN_SIMILARITY = 0.55
RELATIVE_MARGIN = 0.06
TRANSCRIPT_WEIGHT = 0.5        # curated notes outrank raw conversation transcripts
RRF_K = 60
STOPWORDS = frozenset("""a about after all also am an and any are as at be been but by can could did do does
for from had has have he her his how i if in into is it its just me my no not of on or our she so than that the
their them then there these they this to too us was we were what when where which who why will with would you
your yours i'm i've don't what's tell know remember recall""".split())

PROFILE_TEMPLATE = """---
title: About you
ai_written: false
---
# About you

ALIAS reads this file before every answer. Keep it short and edit it freely
(in ALIAS's Library or in Obsidian).

## Preferences
- Be direct; prefer doing over asking when a sensible default exists.
- Local-first: use LM Studio models on this PC unless told otherwise.

## Environment
- Windows 10, NVIDIA RTX 5070 (12 GB VRAM).
- LM Studio at http://127.0.0.1:1234 (models: gemma-4-12b-qat, qwen2.5-coder-14b,
  glm-4.6v-flash, deepseek-r1-qwen3-8b, nomic-embed-text).
- ComfyUI installed locally (image/video/music).

## Interests and ongoing areas
- (add your own: e.g. reverse engineering, automotive MS42/MS43, music, games)
"""

VAULT_README = """# ALIAS Vault

Your second brain. Plain Markdown, organized by PARA:

- `00_Inbox`: captured things not yet filed (conversations land here)
- `01_Projects`: one folder per active project
- `02_Areas`: ongoing areas of responsibility or interest
- `03_Resources`: reference topics and compiled notes
- `04_Archive`: inactive material
- `_profile`: what ALIAS always knows about you (keep it short)
- `_skills`: procedures ALIAS can follow
- `_sources`: raw captured sources (never edited)
- `_index.md`: written by ALIAS, a short map of where things live

Every change ALIAS makes is a git commit in this folder, so you can see or undo it.
Open this folder as a vault in Obsidian if you like.
"""

FOLDER_PURPOSE = {
    "00_Inbox": "unfiled captures", "01_Projects": "active projects", "02_Areas": "ongoing areas",
    "03_Resources": "reference topics", "04_Archive": "inactive", "_skills": "procedures you can follow",
}

_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)
_WIKILINK = re.compile(r"\[\[([^\]|#\n]+)")
_MDLINK = re.compile(r"\]\(([^)\s]+?\.md)\)")


def slugify(text: str, limit: int = 60) -> str:
    s = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE).strip()
    s = re.sub(r"[\s-]+", "_", s)
    return (s[:limit].rstrip("_") or "note")


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    m = _FRONTMATTER.match(text)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, text[m.end():]


def chunk_text(body: str, size: int = CHUNK_CHARS, max_chunks: int = MAX_CHUNKS) -> list[str]:
    """Paragraph-packed chunks of about ``size`` characters; headings start a new chunk."""
    chunks: list[str] = []
    cur = ""
    for para in re.split(r"\n\s*\n", body.strip()):
        para = para.strip()
        if not para:
            continue
        if para.startswith("#") and cur:
            chunks.append(cur)
            cur = ""
        while len(para) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(para[:size])
            para = para[size:]
        if cur and len(cur) + len(para) + 2 > size:
            chunks.append(cur)
            cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        chunks.append(cur)
    return chunks[:max_chunks]


def ref_key(target: str) -> str:
    """Normalize a wikilink/markdown-link target the way Obsidian resolves it."""
    t = target.strip().replace("\\", "/").lower()
    return t[:-3] if t.endswith(".md") else t


def find_git() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    for candidate in (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe"):
        if Path(candidate).exists():
            return candidate
    return None


class Brain:
    def __init__(self, vault_dir: Path, store: Store, git_exe: str | None = "auto",
                 embedder: Embedder | None = None):
        self.vault = Path(vault_dir)
        self.store = store
        self.git = find_git() if git_exe == "auto" else git_exe
        self.embedder = embedder
        self._lock = threading.RLock()
        self._matrix_cache: tuple[Any, Any] | None = None     # (signature, (ids, paths, matrix))
        self.ensure_structure()
        self.reindex()

    # ------------------------------------------------------------ setup
    def ensure_structure(self) -> None:
        self.vault.mkdir(parents=True, exist_ok=True)
        for folder in PARA + SPECIAL:
            (self.vault / folder).mkdir(exist_ok=True)
        (self.vault / CONVERSATIONS).mkdir(exist_ok=True)
        profile = self.vault / "_profile" / "about_you.md"
        if not profile.exists():
            profile.write_text(PROFILE_TEMPLATE, encoding="utf-8")
        readme = self.vault / "README.md"
        if not readme.exists():
            readme.write_text(VAULT_README, encoding="utf-8")
        if self.git and not (self.vault / ".git").exists():
            self._git("init", "-q")
            self._git("config", "user.name", "ALIAS")
            self._git("config", "user.email", "alias@localhost")
            self._git("config", "core.autocrlf", "false")
            self.commit("Create vault")

    @property
    def versioned(self) -> bool:
        return bool(self.git) and (self.vault / ".git").exists()

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run([self.git, "-C", str(self.vault), *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30, creationflags=flags)

    def commit(self, message: str) -> bool:
        if not self.git:
            return False
        with self._lock:
            for attempt in range(6):          # the server and the worker may commit at the same moment
                self._git("add", "-A")
                if not self._git("status", "--porcelain").stdout.strip():
                    return False
                r = self._git("commit", "-q", "-m", message)
                if r.returncode == 0:
                    return True
                if "index.lock" not in r.stderr:
                    break
                time.sleep(0.3 * (attempt + 1))
            log.warning("vault commit failed: %s", r.stderr.strip())
            return False

    def history(self, limit: int = 20) -> list[dict[str, str]]:
        if not self.versioned:
            return []
        r = self._git("log", f"-{limit}", "--pretty=format:%h|%ad|%s", "--date=format:%Y-%m-%d %H:%M")
        out = []
        for line in r.stdout.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                out.append({"commit": parts[0], "date": parts[1], "message": parts[2]})
        return out

    # ------------------------------------------------------------ index
    def _iter_notes(self):
        for path in self.vault.rglob("*.md"):
            rel = path.relative_to(self.vault)
            if rel.parts and rel.parts[0].startswith("."):
                continue
            if rel.as_posix() == INDEX_NOTE:
                continue
            yield rel.as_posix(), path

    def reindex(self) -> dict[str, int]:
        """Bring the search index in line with the vault (vault wins)."""
        with self._lock:
            known = {r["path"]: r["sha256"] for r in self.store.rows("SELECT path, sha256 FROM notes")}
            # Notes indexed before chunks existed (an older ALIAS) get chunked now.
            chunked = {r["path"] for r in self.store.rows("SELECT DISTINCT path FROM note_chunks")}
            known = {p: (h if p in chunked else None) for p, h in known.items()}
            seen, changed = set(), 0
            for rel, path in self._iter_notes():
                seen.add(rel)
                try:
                    text = path.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if known.get(rel) != digest:
                    self._index(rel, text, digest, path.stat().st_mtime)
                    changed += 1
            removed = [p for p in known if p not in seen]
            for rel in removed:
                self._unindex(rel)
            if self.update_index() and (changed or removed):
                self.commit("Re-index vault")
        return {"indexed": changed, "removed": len(removed), "total": len(seen)}

    def _index(self, rel: str, text: str, digest: str, mtime: float) -> None:
        meta, body = split_frontmatter(text)
        title = meta.get("title") or _first_heading(body) or Path(rel).stem.replace("_", " ")
        folder = rel.split("/", 1)[0] if "/" in rel else ""
        ai = 1 if meta.get("ai_written", "").lower() == "true" else 0
        statements: list[tuple[str, tuple | list]] = [
            ("INSERT INTO notes (path, title, folder, sha256, mtime, ai_written) VALUES (?,?,?,?,?,?) "
             "ON CONFLICT(path) DO UPDATE SET title=excluded.title, folder=excluded.folder, "
             "sha256=excluded.sha256, mtime=excluded.mtime, ai_written=excluded.ai_written",
             (rel, title, folder, digest, mtime, ai)),
            ("DELETE FROM notes_fts WHERE path=?", (rel,)),
            ("INSERT INTO notes_fts (path, title, body) VALUES (?,?,?)", (rel, title, body)),
            ("DELETE FROM note_chunks WHERE path=?", (rel,)),
            ("DELETE FROM links WHERE src_type='note' AND src_id=? AND kind='links_to'", (rel,)),
        ]
        for i, chunk in enumerate(chunk_text(body)):
            statements.append(("INSERT INTO note_chunks (path, idx, text) VALUES (?,?,?)", (rel, i, chunk)))
        now = time.time()
        targets = {ref_key(t) for t in _WIKILINK.findall(body) + _MDLINK.findall(body) if not t.startswith("http")}
        for target in sorted(targets):
            statements.append(("INSERT OR IGNORE INTO links VALUES ('note', ?, 'ref', ?, 'links_to', ?)",
                                (rel, target, now)))
        self.store.transaction(statements)

    def _unindex(self, rel: str) -> None:
        self.store.transaction([("DELETE FROM notes WHERE path=?", (rel,)),
                                ("DELETE FROM notes_fts WHERE path=?", (rel,)),
                                ("DELETE FROM note_chunks WHERE path=?", (rel,)),
                                ("DELETE FROM links WHERE src_type='note' AND src_id=?", (rel,))])

    # ------------------------------------------------------------ router index
    def build_index(self) -> str:
        notes = self.store.rows("SELECT path, title, folder FROM notes ORDER BY path")
        lines = ["# Vault index", "", "_Written by ALIAS: where things live. Rewritten automatically; don't edit._", ""]
        for folder in PARA + ["_skills"]:
            inside = [n for n in notes if n["folder"] == folder]
            convs = [n for n in inside if n["path"].startswith(CONVERSATIONS + "/")]
            inside = [n for n in inside if n not in convs]
            groups: dict[str, int] = {}
            loose: list[str] = []
            for n in inside:
                parts = n["path"].split("/")
                if len(parts) > 2:
                    groups[parts[1]] = groups.get(parts[1], 0) + 1
                else:
                    loose.append(n["title"])
            bits = [f"{g}/ ({c})" for g, c in sorted(groups.items())] + loose[:10]
            if len(loose) > 10:
                bits.append(f"+{len(loose) - 10} more")
            extra = f"; {len(convs)} captured conversations" if convs else ""
            body = ", ".join(bits) if bits else "(empty)"
            lines.append(f"- **{folder}** ({FOLDER_PURPOSE.get(folder, '')}{extra}): {body}")
        return "\n".join(lines) + "\n"

    def update_index(self) -> bool:
        """Rewrite _index.md if its content changed. Returns True when it changed."""
        text = self.build_index()
        path = self.vault / INDEX_NOTE
        if path.exists() and path.read_text(encoding="utf-8") == text:
            return False
        path.write_text(text, encoding="utf-8")
        return True

    def index_text(self) -> str:
        path = self.vault / INDEX_NOTE
        if not path.exists():
            return ""
        lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.startswith("- ")]
        return "\n".join(lines)[:INDEX_LIMIT]

    # ------------------------------------------------------------ embeddings
    def embed_pending(self, limit: int = 32, batch: int = 16) -> int:
        """Embed chunks that have no vector for the current model. Raises ModelError if LM Studio fails."""
        if not self.embedder or not self.embedder.model():
            return 0
        model = self.embedder.model()
        rows = self.store.rows(
            "SELECT c.id, c.text, n.title FROM note_chunks c JOIN notes n ON n.path = c.path "
            "WHERE c.vector IS NULL OR c.model IS NOT ? ORDER BY c.id LIMIT ?", (model, limit))
        done = 0
        for i in range(0, len(rows), batch):
            part = rows[i:i + batch]
            vectors = self.embedder.embed([f"{DOC_PREFIX}{r['title']}\n{r['text']}" for r in part])
            self.store.transaction([("UPDATE note_chunks SET vector=?, model=? WHERE id=?",
                                     (v.tobytes(), model, r["id"])) for r, v in zip(part, vectors)])
            done += len(part)
        return done

    def embedding_status(self) -> dict[str, Any]:
        model = self.embedder.model() if self.embedder else ""
        total = self.store.rows("SELECT COUNT(*) AS n FROM note_chunks")[0]["n"]
        done = self.store.rows("SELECT COUNT(*) AS n FROM note_chunks WHERE vector IS NOT NULL AND model IS ?",
                               (model,))[0]["n"] if model else 0
        return {"model": model, "chunks": total, "embedded": done,
                "error": self.embedder.last_error if self.embedder else None}

    def _matrix(self):
        model = self.embedder.model() if self.embedder else ""
        sig = tuple(self.store.rows(
            "SELECT COUNT(*) AS n, COALESCE(MAX(id),0) AS mx, COALESCE(SUM(id),0) AS sm FROM note_chunks "
            "WHERE vector IS NOT NULL AND model IS ?", (model,))[0].values()) + (model,)
        if self._matrix_cache and self._matrix_cache[0] == sig:
            return self._matrix_cache[1]
        rows = self.store.rows("SELECT id, path, vector FROM note_chunks WHERE vector IS NOT NULL AND model IS ?",
                               (model,))
        if not rows:
            data = ([], [], None)
        else:
            dims = {len(r["vector"]) for r in rows}
            keep = [r for r in rows if len(r["vector"]) == max(dims)]
            matrix = np.vstack([np.frombuffer(r["vector"], dtype=np.float32) for r in keep])
            data = ([r["id"] for r in keep], [r["path"] for r in keep], matrix)
        self._matrix_cache = (sig, data)
        return data

    # ------------------------------------------------------------ read/search
    def _fts_hits(self, query: str, limit: int, include_conversations: bool) -> list[dict[str, Any]]:
        words = re.findall(r"\w+", query.lower(), flags=re.UNICODE)
        terms = [w for w in words if w not in STOPWORDS] or words   # "which ... do I have" must not match everything
        if not terms:
            return []
        fts_query = " OR ".join(f'"{t}"' for t in terms[:12])
        sql = ("SELECT n.path, snippet(notes_fts, 2, '[', ']', ' ... ', 18) AS snippet, bm25(notes_fts) AS score "
               "FROM notes_fts JOIN notes n ON n.path = notes_fts.path WHERE notes_fts MATCH ?")
        if not include_conversations:
            sql += f" AND n.path NOT LIKE '{CONVERSATIONS}/%'"
        sql += " ORDER BY score LIMIT ?"
        return self.store.rows(sql, (fts_query, limit))

    def _vector_hits(self, query: str, limit: int, include_conversations: bool,
                     include_system: bool = True) -> list[tuple[str, float, int]]:
        if not self.embedder or not self.embedder.available() or not query.strip():
            return []
        ids, paths, matrix = self._matrix()
        if matrix is None:
            return []
        try:
            q = self.embedder.embed([QUERY_PREFIX + query])[0]
        except Exception as exc:
            log.info("meaning search unavailable, using keywords only: %s", exc)
            return []
        if q.shape[0] != matrix.shape[1]:
            return []
        sims = matrix @ q
        best: dict[str, tuple[float, int]] = {}
        order = np.argsort(-sims)[: limit * 4]
        floor = max(MIN_SIMILARITY, float(sims[order[0]]) - RELATIVE_MARGIN) if len(order) else 1.0
        for i in order:
            s = float(sims[i])
            if s < floor:
                break
            p = paths[i]
            if not include_conversations and p.startswith(CONVERSATIONS + "/"):
                continue
            if not include_system and _is_system(p):
                continue
            if p not in best:
                best[p] = (s, ids[i])
        return [(p, s, cid) for p, (s, cid) in list(best.items())[:limit]]

    def search(self, query: str, limit: int = 8, include_conversations: bool = True,
               include_system: bool = True) -> list[dict[str, Any]]:
        """Hybrid search: keyword (BM25) and meaning (embeddings) fused by rank.

        Curated notes outrank raw conversation transcripts. Every hit names its note path.
        ``include_system=False`` leaves out the profile and vault-root files, which the
        agent already has in its prompt.
        """
        fts = [h for h in self._fts_hits(query, 50, include_conversations)
               if include_system or not _is_system(h["path"])]
        vec = self._vector_hits(query, 50, include_conversations, include_system)
        scores: dict[str, float] = {}
        snippets: dict[str, str] = {}
        match: dict[str, set[str]] = {}
        for rank, h in enumerate(fts):
            scores[h["path"]] = scores.get(h["path"], 0) + 1 / (RRF_K + rank)
            snippets[h["path"]] = h["snippet"]
            match.setdefault(h["path"], set()).add("keyword")
        chunk_ids = {}
        for rank, (p, sim, cid) in enumerate(vec):
            scores[p] = scores.get(p, 0) + 1 / (RRF_K + rank)
            match.setdefault(p, set()).add("meaning")
            chunk_ids[p] = cid
        if not scores:
            return []
        for p in scores:
            if p.startswith(CONVERSATIONS + "/"):
                scores[p] *= TRANSCRIPT_WEIGHT
        top = sorted(scores, key=lambda p: -scores[p])[:limit]
        meta = {r["path"]: r for r in self.store.rows(
            f"SELECT path, title, folder, ai_written FROM notes WHERE path IN ({','.join('?' * len(top))})", top)}
        missing = [chunk_ids[p] for p in top if p not in snippets and p in chunk_ids]
        if missing:
            for r in self.store.rows(f"SELECT path, text FROM note_chunks WHERE id IN ({','.join('?' * len(missing))})",
                                     missing):
                snippets[r["path"]] = " ".join(r["text"].split())[:220] + " ..."
        out = []
        for p in top:
            if p not in meta:
                continue
            out.append({**meta[p], "snippet": snippets.get(p, ""), "score": round(scores[p], 5),
                        "match": "+".join(sorted(match[p]))})
        return out

    def read(self, rel: str) -> str:
        path = safe_join(self.vault, rel)
        if path.suffix.lower() != ".md" or not path.is_file():
            raise PathError(f"No note at '{rel}'.")
        return path.read_text(encoding="utf-8")

    def list_notes(self, folder: str | None = None) -> list[dict[str, Any]]:
        if folder:
            return self.store.rows("SELECT path, title, folder, mtime, ai_written FROM notes WHERE path LIKE ? "
                                   "ORDER BY mtime DESC", (folder.rstrip("/") + "/%",))
        return self.store.rows("SELECT path, title, folder, mtime, ai_written FROM notes ORDER BY mtime DESC")

    def profile_text(self, limit: int = PROFILE_LIMIT) -> str:
        parts = []
        for path in sorted((self.vault / "_profile").glob("*.md")):
            _, body = split_frontmatter(path.read_text(encoding="utf-8"))
            parts.append(body.strip())
        text = "\n\n".join(p for p in parts if p)
        return text[:limit]

    def profile_size(self) -> int:
        """Characters of profile text (what goes into every prompt), uncut."""
        return len(self.profile_text(limit=10**9))

    # ------------------------------------------------------------ write
    def write(self, rel: str, content: str, message: str, ai_written: bool = True,
              source: str = "alias") -> str:
        path = safe_join(self.vault, rel)
        if path.suffix.lower() != ".md":
            raise PathError("Notes must be Markdown files ending in .md.")
        relposix = path.relative_to(self.vault).as_posix()
        top = relposix.split("/")[0]
        if top == "_sources":
            raise PathError("_sources holds raw captured sources and is not edited.")
        if relposix == INDEX_NOTE:
            raise PathError("_index.md is written by ALIAS automatically.")
        meta, _ = split_frontmatter(content)
        if not meta:
            title = _first_heading(content) or path.stem.replace("_", " ")
            content = (f"---\ntitle: {title}\ncreated: {datetime.now():%Y-%m-%d %H:%M}\n"
                       f"source: {source}\nai_written: {'true' if ai_written else 'false'}\n---\n" + content)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            self._index(relposix, content, hashlib.sha256(content.encode("utf-8")).hexdigest(), path.stat().st_mtime)
            self.update_index()
            self.commit(message)
        return relposix

    def delete(self, rel: str, message: str) -> None:
        """Remove a note (git keeps its history). Used for rejected skill proposals."""
        path = safe_join(self.vault, rel)
        relposix = path.relative_to(self.vault).as_posix()
        if path.suffix.lower() != ".md" or not path.is_file():
            raise PathError(f"No note at '{rel}'.")
        if relposix == INDEX_NOTE or relposix.split("/")[0] == "_sources":
            raise PathError("That note can't be deleted.")
        with self._lock:
            path.unlink()
            try:
                path.parent.rmdir()          # only if now empty
            except OSError:
                pass
            self._unindex(relposix)
            self.update_index()
            self.commit(message)

    def remember(self, text: str, title: str | None = None, folder: str = "00_Inbox",
                 source: str = "alias", profile_cap: int | None = None) -> str:
        """Save a memory. Same title in the same folder appends instead of duplicating.

        ``profile_cap``: the profile goes into every prompt, so a write that would take it past this many
        characters is refused with ProfileFull (the user consolidates it; nothing is cut silently).
        """
        folder = folder.replace("\\", "/").strip("/") or "00_Inbox"
        if folder.split("/")[0] not in PARA + ["_skills", "_profile"]:
            folder = "03_Resources/" + slugify(folder)
        if profile_cap and folder.split("/")[0] == "_profile":
            now = self.profile_size()
            after = now + len(text.strip()) + 30            # + the heading of the new entry
            if after > profile_cap:
                raise ProfileFull(now, profile_cap)
        title = (title or _auto_title(text)).strip()
        rel = f"{folder}/{slugify(title)}.md"
        stamp = f"{datetime.now():%Y-%m-%d %H:%M}"
        path = safe_join(self.vault, rel)
        if path.exists():
            existing = path.read_text(encoding="utf-8").rstrip()
            content = f"{existing}\n\n## {stamp}\n{text.strip()}\n"
        else:
            content = f"# {title}\n\n{text.strip()}\n"
        return self.write(rel, content, f"Remember: {title}", ai_written=True, source=source)

    def capture_conversation(self, conversation: dict[str, Any], messages: list[dict[str, Any]],
                             artifacts: list[dict[str, Any]]) -> str:
        """Write/refresh the readable transcript of a conversation in the Inbox."""
        created = datetime.fromtimestamp(conversation["created_at"])
        rel = (f"{CONVERSATIONS}/{created:%Y-%m-%d}_{slugify(conversation['title'], 40)}_"
               f"{conversation['id'][-6:]}.md")
        lines = [
            "---", f"title: {conversation['title']}", f"conversation_id: {conversation['id']}",
            f"created: {created:%Y-%m-%d %H:%M}", "source: alias-chat", "ai_written: true", "---",
            f"# {conversation['title']}", "",
        ]
        for m in messages:
            if m["role"] not in ("user", "assistant"):
                continue
            who = "**You**" if m["role"] == "user" else "**ALIAS**"
            body = m["content"].strip() or ("_(error: " + m.get("meta", {}).get("error", {}).get("message", "no reply") + ")_")
            lines += [f"{who} - {datetime.fromtimestamp(m['created_at']):%H:%M}", "", body, ""]
        if artifacts:
            lines += ["## Files", ""]
            lines += [f"- `{a['relpath']}` ({a['status']}, sha256 {a['sha256'][:12]})" for a in artifacts]
        with self._lock:
            # Remove an older capture of the same conversation if its title changed.
            for old in (self.vault / CONVERSATIONS).glob(f"*_{conversation['id'][-6:]}.md"):
                old_rel = old.relative_to(self.vault).as_posix()
                if old_rel != rel:
                    old.unlink()
                    self._unindex(old_rel)
            rel = self.write(rel, "\n".join(lines) + "\n", f"Capture conversation: {conversation['title']}")
        self.store.run("DELETE FROM links WHERE src_type='conversation' AND src_id=? AND kind='captured_as'",
                       (conversation["id"],))
        self.store.add_link("conversation", conversation["id"], "note", rel, "captured_as")
        return rel


class ProfileFull(ValueError):
    """A profile write that would pass the size cap (Settings.profile_max_chars)."""

    def __init__(self, size: int, cap: int):
        self.size, self.cap = size, cap
        super().__init__(f"The profile is {size} characters and the cap is {cap}.")


def _is_system(path: str) -> bool:
    return path.startswith("_profile/") or "/" not in path


def _first_heading(text: str) -> str | None:
    m = re.search(r"^#\s+(.+)$", text, re.M)
    return m.group(1).strip() if m else None


def _auto_title(text: str) -> str:
    words = re.findall(r"\w+", text)[:8]
    return " ".join(words) or f"Note {int(time.time())}"
