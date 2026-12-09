"""SQLite store: the single source of truth for ALIAS state.

Markdown files written elsewhere are readable projections only and are never
read back as state. Schema changes are append-only migrations.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

MIGRATIONS: list[str] = [
    # 1: conversations and messages
    """
    CREATE TABLE conversations (
        id          TEXT PRIMARY KEY,
        title       TEXT NOT NULL DEFAULT 'New chat',
        project_id  TEXT,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    );
    CREATE TABLE messages (
        id               TEXT PRIMARY KEY,
        conversation_id  TEXT NOT NULL REFERENCES conversations(id),
        role             TEXT NOT NULL CHECK (role IN ('user','assistant','system','tool')),
        content          TEXT NOT NULL,
        meta             TEXT NOT NULL DEFAULT '{}',
        created_at       REAL NOT NULL
    );
    CREATE INDEX messages_by_conversation ON messages(conversation_id, created_at);
    """,
    # 2: jobs, their events, verified artifacts, and the second-brain note index
    """
    CREATE TABLE jobs (
        id               TEXT PRIMARY KEY,
        conversation_id  TEXT,
        project_id       TEXT,
        kind             TEXT NOT NULL,
        status           TEXT NOT NULL,
        request          TEXT NOT NULL,
        result           TEXT NOT NULL DEFAULT '{}',
        created_at       REAL NOT NULL,
        finished_at      REAL
    );
    CREATE TABLE events (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id      TEXT NOT NULL REFERENCES jobs(id),
        kind        TEXT NOT NULL,
        data        TEXT NOT NULL DEFAULT '{}',
        created_at  REAL NOT NULL
    );
    CREATE INDEX events_by_job ON events(job_id, id);
    CREATE TABLE artifacts (
        id               TEXT PRIMARY KEY,
        conversation_id  TEXT NOT NULL,
        project_id       TEXT,
        job_id           TEXT,
        relpath          TEXT NOT NULL,
        abspath          TEXT NOT NULL,
        kind             TEXT NOT NULL,
        size             INTEGER NOT NULL,
        sha256           TEXT NOT NULL,
        status           TEXT NOT NULL,
        verification     TEXT NOT NULL DEFAULT '{}',
        version          INTEGER NOT NULL DEFAULT 1,
        created_at       REAL NOT NULL,
        updated_at       REAL NOT NULL,
        UNIQUE (conversation_id, relpath)
    );
    CREATE TABLE notes (
        path        TEXT PRIMARY KEY,
        title       TEXT NOT NULL,
        folder      TEXT NOT NULL,
        sha256      TEXT NOT NULL,
        mtime       REAL NOT NULL,
        ai_written  INTEGER NOT NULL DEFAULT 0
    );
    CREATE VIRTUAL TABLE notes_fts USING fts5(path UNINDEXED, title, body, tokenize = 'porter unicode61')
    """,
    # 3: projects run by the worker, provenance links, note chunks with embeddings
    """
    CREATE TABLE projects (
        id               TEXT PRIMARY KEY,
        name             TEXT NOT NULL,
        goal             TEXT NOT NULL,
        status           TEXT NOT NULL,
        conversation_id  TEXT,
        error            TEXT NOT NULL DEFAULT '',
        created_at       REAL NOT NULL,
        updated_at       REAL NOT NULL
    );
    CREATE TABLE project_steps (
        id            TEXT PRIMARY KEY,
        project_id    TEXT NOT NULL REFERENCES projects(id),
        idx           INTEGER NOT NULL,
        title         TEXT NOT NULL,
        instructions  TEXT NOT NULL,
        outputs       TEXT NOT NULL DEFAULT '[]',
        status        TEXT NOT NULL DEFAULT 'pending',
        attempts      INTEGER NOT NULL DEFAULT 0,
        summary       TEXT NOT NULL DEFAULT '',
        error         TEXT NOT NULL DEFAULT '',
        job_id        TEXT,
        started_at    REAL,
        finished_at   REAL
    );
    CREATE INDEX steps_by_project ON project_steps(project_id, idx);
    ALTER TABLE jobs ADD COLUMN step_id TEXT;
    CREATE INDEX jobs_by_step ON jobs(step_id);
    CREATE TABLE workers (
        id          TEXT PRIMARY KEY,
        pid         INTEGER NOT NULL,
        started_at  REAL NOT NULL,
        heartbeat   REAL NOT NULL,
        state       TEXT NOT NULL DEFAULT 'idle',
        detail      TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE links (
        src_type    TEXT NOT NULL,
        src_id      TEXT NOT NULL,
        dst_type    TEXT NOT NULL,
        dst_id      TEXT NOT NULL,
        kind        TEXT NOT NULL,
        created_at  REAL NOT NULL,
        PRIMARY KEY (src_type, src_id, dst_type, dst_id, kind)
    );
    CREATE INDEX links_by_dst ON links(dst_type, dst_id);
    CREATE TABLE note_chunks (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        path    TEXT NOT NULL,
        idx     INTEGER NOT NULL,
        text    TEXT NOT NULL,
        model   TEXT,
        vector  BLOB
    );
    CREATE INDEX chunks_by_path ON note_chunks(path)
    """,
    # 4: harness (SPEC §6e): plan-approved risky tools, Wayfinder step types and blocking
    #    edges, planner questions, and chat compactions / hand-off briefs
    """
    ALTER TABLE projects ADD COLUMN allowed_tools TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE projects ADD COLUMN questions TEXT NOT NULL DEFAULT '';
    ALTER TABLE project_steps ADD COLUMN kind TEXT NOT NULL DEFAULT 'build';
    ALTER TABLE project_steps ADD COLUMN blocked_by TEXT NOT NULL DEFAULT '[]';
    CREATE TABLE compactions (
        id               TEXT PRIMARY KEY,
        conversation_id  TEXT NOT NULL,
        kind             TEXT NOT NULL DEFAULT 'compaction',
        upto_created_at  REAL NOT NULL,
        summary          TEXT NOT NULL,
        source_id        TEXT,
        created_at       REAL NOT NULL
    );
    CREATE INDEX compactions_by_conversation ON compactions(conversation_id, created_at)
    """,
    # 5: REA lane (SPEC §6g): authorized targets, and projects on their own worker lane
    """
    CREATE TABLE rea_targets (
        id          TEXT PRIMARY KEY,
        path        TEXT NOT NULL,
        name        TEXT NOT NULL,
        kind        TEXT NOT NULL,
        size        INTEGER NOT NULL DEFAULT 0,
        sha256      TEXT NOT NULL DEFAULT '',
        statement   TEXT NOT NULL,
        source      TEXT NOT NULL DEFAULT 'path',
        created_at  REAL NOT NULL
    );
    ALTER TABLE projects ADD COLUMN lane TEXT NOT NULL DEFAULT 'main';
    ALTER TABLE projects ADD COLUMN target_id TEXT;
    ALTER TABLE projects ADD COLUMN method TEXT NOT NULL DEFAULT ''
    """,
    # 6: archive (hidden from the sidebar and lists, kept; see alias.cleanup)
    """
    ALTER TABLE conversations ADD COLUMN archived_at REAL;
    ALTER TABLE projects ADD COLUMN archived_at REAL
    """,
    # 7: rebuild hand-off (SPEC §6h): an investigation's purpose, and the build made from one
    """
    ALTER TABLE projects ADD COLUMN purpose TEXT NOT NULL DEFAULT '';
    ALTER TABLE projects ADD COLUMN systems TEXT NOT NULL DEFAULT '';
    ALTER TABLE projects ADD COLUMN source_project_id TEXT;
    ALTER TABLE projects ADD COLUMN app_type TEXT NOT NULL DEFAULT ''
    """,
    # 8: spec gaps (SPEC §6h.4): a build's questions about its spec, answered by a small REA investigation
    """
    CREATE TABLE spec_gaps (
        id TEXT PRIMARY KEY,
        build_project_id TEXT NOT NULL,
        source_project_id TEXT,
        step_id TEXT,
        n INTEGER NOT NULL,
        question TEXT NOT NULL,
        needed_for TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        gap_project_id TEXT,
        error TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX spec_gaps_build ON spec_gaps(build_project_id);
    CREATE INDEX spec_gaps_gap ON spec_gaps(gap_project_id)
    """,
    # 9: rebuild campaigns (SPEC §6i): many systems, one engine
    """
    CREATE TABLE campaigns (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        goal TEXT NOT NULL,
        target_id TEXT NOT NULL,
        status TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'review',
        allowed_tools TEXT NOT NULL DEFAULT '[]',
        leave_out TEXT NOT NULL DEFAULT '',
        survey_project_id TEXT,
        engine_project_id TEXT,
        assembly_step_id TEXT,
        error TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        approved_at REAL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE campaign_systems (
        id TEXT PRIMARY KEY,
        campaign_id TEXT NOT NULL,
        idx INTEGER NOT NULL,
        name TEXT NOT NULL,
        slug TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT '',
        depends_on TEXT NOT NULL DEFAULT '[]',
        size TEXT NOT NULL DEFAULT 'medium',
        investigation_project_id TEXT,
        build_step_id TEXT,
        spec_approved INTEGER NOT NULL DEFAULT 0,
        stage TEXT NOT NULL DEFAULT 'waiting',
        error TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL
    );
    CREATE INDEX campaign_systems_c ON campaign_systems(campaign_id, idx);
    ALTER TABLE projects ADD COLUMN campaign_id TEXT
    """,
]


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class Store:
    """Thread-safe wrapper around one SQLite connection (WAL mode)."""

    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    # -- infrastructure -------------------------------------------------
    def _migrate(self) -> None:
        with self._lock:
            self._conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            for version, sql in enumerate(MIGRATIONS, start=1):
                # IMMEDIATE takes the write lock first, so the server and the worker
                # starting together can't both apply the same migration.
                self._conn.execute("BEGIN IMMEDIATE")
                current = self._conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] or 0
                if version <= current:
                    self._conn.execute("COMMIT")
                    continue
                try:
                    # executescript() would auto-commit; run statements one by one inside our transaction.
                    for statement in _split(sql):
                        self._conn.execute(statement)
                    self._conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise

    @property
    def schema_version(self) -> int:
        return self._conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] or 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- conversations --------------------------------------------------
    def create_conversation(self, title: str = "New chat", project_id: str | None = None) -> dict[str, Any]:
        now = time.time()
        cid = new_id("c")
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversations (id, title, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
                (cid, title, project_id, now, now),
            )
        return self.get_conversation(cid)

    def get_conversation(self, cid: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
        return dict(row) if row else None

    def list_conversations(self, limit: int = 100, archived: bool = False) -> list[dict[str, Any]]:
        where = "archived_at IS NOT NULL" if archived else "archived_at IS NULL"
        rows = self._conn.execute(
            f"SELECT * FROM conversations WHERE {where} ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def rename_conversation(self, cid: str, title: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE conversations SET title=?, updated_at=? WHERE id=?", (title[:120], time.time(), cid)
            )

    # -- messages -------------------------------------------------------
    def add_message(self, cid: str, role: str, content: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        now = time.time()
        mid = new_id("m")
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute(
                    "INSERT INTO messages (id, conversation_id, role, content, meta, created_at) VALUES (?,?,?,?,?,?)",
                    (mid, cid, role, content, json.dumps(meta or {}), now),
                )
                self._conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, cid))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {"id": mid, "conversation_id": cid, "role": role, "content": content,
                "meta": meta or {}, "created_at": now}

    def list_messages(self, cid: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at, rowid", (cid,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["meta"] = json.loads(d["meta"] or "{}")
            out.append(d)
        return out


    # -- generic access for core services (artifacts, brain index) -----
    def run(self, sql: str, params: tuple | list = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.rowcount

    def rows(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def transaction(self, statements: list[tuple[str, tuple | list]]) -> None:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for sql, params in statements:
                    self._conn.execute(sql, params)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # -- jobs and events --------------------------------------------------
    def create_job(self, kind: str, request: dict[str, Any], conversation_id: str | None = None,
                   project_id: str | None = None, step_id: str | None = None) -> str:
        jid = new_id("j")
        self.run(
            "INSERT INTO jobs (id, conversation_id, project_id, kind, status, request, created_at, step_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (jid, conversation_id, project_id, kind, "running", json.dumps(request), time.time(), step_id),
        )
        return jid

    def finish_job(self, jid: str, status: str, result: dict[str, Any]) -> None:
        self.run("UPDATE jobs SET status=?, result=?, finished_at=? WHERE id=?",
                 (status, json.dumps(result), time.time(), jid))

    def get_job(self, jid: str) -> dict[str, Any] | None:
        rows = self.rows("SELECT * FROM jobs WHERE id=?", (jid,))
        if not rows:
            return None
        job = rows[0]
        job["request"] = json.loads(job["request"])
        job["result"] = json.loads(job["result"])
        return job

    def add_event(self, jid: str, kind: str, data: dict[str, Any]) -> None:
        self.run("INSERT INTO events (job_id, kind, data, created_at) VALUES (?,?,?,?)",
                 (jid, kind, json.dumps(data, default=str), time.time()))

    def list_events(self, jid: str, tail: int | None = None) -> list[dict[str, Any]]:
        if tail:
            out = self.rows("SELECT * FROM (SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT ?) "
                            "ORDER BY id", (jid, tail))
        else:
            out = self.rows("SELECT * FROM events WHERE job_id=? ORDER BY id", (jid,))
        for e in out:
            e["data"] = json.loads(e["data"])
        return out

    # -- provenance links -------------------------------------------------
    def add_link(self, src_type: str, src_id: str, dst_type: str, dst_id: str, kind: str) -> None:
        """Record a fact like 'conversation X recalled note Y'. Idempotent."""
        self.run("INSERT OR IGNORE INTO links (src_type, src_id, dst_type, dst_id, kind, created_at) "
                 "VALUES (?,?,?,?,?,?)", (src_type, src_id, dst_type, dst_id, kind, time.time()))


def _split(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]
