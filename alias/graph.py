"""The Map: a graph of things ALIAS actually recorded (SPEC 6d).

Every edge comes from stored facts, never from guesses:

* ``links`` table: conversation recalled/read/wrote note, conversation captured
  as note, project has chat/step, project recalled note, note links_to note.
* ``artifacts`` + ``jobs``: which conversation or project step produced a file.
* ``project_steps.blocked_by``: step blocks step (Wayfinder plans).

Node ids are ``"<type>:<id>"``. The view is a neighborhood around a focus node
(or an overview of recent work), never the whole vault at once.
"""

from __future__ import annotations

import json
import time
from collections import deque
from pathlib import PurePosixPath
from typing import Any

from alias.brain import CONVERSATIONS, ref_key
from alias.db import Store

STALE_DAYS = 180
MAX_NODES = 300


class MapBuilder:
    def __init__(self, store: Store):
        self.store = store
        self._refs: dict[str, str] | None = None

    # ------------------------------------------------------------ edges
    def _resolve_ref(self, key: str) -> str | None:
        if self._refs is None:
            self._refs = {}
            for r in self.store.rows("SELECT path FROM notes"):
                full = ref_key(r["path"])
                self._refs.setdefault(full, r["path"])
                self._refs.setdefault(PurePosixPath(full).name, r["path"])
        return self._refs.get(key)

    def neighbors(self, node: str) -> list[tuple[str, str, str]]:
        """Edges touching ``node`` as (source, target, kind)."""
        ntype, nid = node.split(":", 1)
        edges: list[tuple[str, str, str]] = []
        for r in self.store.rows("SELECT * FROM links WHERE src_type=? AND src_id=?", (ntype, nid)):
            if r["dst_type"] == "ref":
                target = self._resolve_ref(r["dst_id"])
                if target:
                    edges.append((node, f"note:{target}", r["kind"]))
            else:
                edges.append((node, f"{r['dst_type']}:{r['dst_id']}", r["kind"]))
        for r in self.store.rows("SELECT * FROM links WHERE dst_type=? AND dst_id=?", (ntype, nid)):
            edges.append((f"{r['src_type']}:{r['src_id']}", node, r["kind"]))
        if ntype == "note":
            key = ref_key(nid)
            for k in {key, PurePosixPath(key).name}:
                for r in self.store.rows("SELECT src_id FROM links WHERE dst_type='ref' AND dst_id=?", (k,)):
                    if self._resolve_ref(k) == nid:
                        edges.append((f"note:{r['src_id']}", node, "links_to"))
        elif ntype == "conversation":
            for a in self.store.rows("SELECT a.id FROM artifacts a LEFT JOIN jobs j ON j.id = a.job_id "
                                     "WHERE a.conversation_id=? AND (j.step_id IS NULL)", (nid,)):
                edges.append((node, f"artifact:{a['id']}", "produced"))
        elif ntype == "project":
            for s in self.store.rows("SELECT id FROM project_steps WHERE project_id=?", (nid,)):
                edges.append((node, f"step:{s['id']}", "has_step"))
            edges += self._blocking(nid)
        elif ntype == "step":
            for s in self.store.rows("SELECT project_id FROM project_steps WHERE id=?", (nid,)):
                edges.append((f"project:{s['project_id']}", node, "has_step"))
                edges += [e for e in self._blocking(s["project_id"]) if node in (e[0], e[1])]
            for a in self.store.rows("SELECT a.id FROM artifacts a JOIN jobs j ON j.id = a.job_id WHERE j.step_id=?",
                                     (nid,)):
                edges.append((node, f"artifact:{a['id']}", "produced"))
        elif ntype == "artifact":
            for a in self.store.rows("SELECT a.conversation_id, j.step_id FROM artifacts a "
                                     "LEFT JOIN jobs j ON j.id = a.job_id WHERE a.id=?", (nid,)):
                src = f"step:{a['step_id']}" if a["step_id"] else f"conversation:{a['conversation_id']}"
                edges.append((src, node, "produced"))
        return edges

    def _blocking(self, project_id: str) -> list[tuple[str, str, str]]:
        """Wayfinder edges: (step that must finish first, step waiting for it, 'blocks')."""
        steps = self.store.rows("SELECT id, idx, blocked_by FROM project_steps WHERE project_id=?", (project_id,))
        by_idx = {s["idx"]: s["id"] for s in steps}
        edges = []
        for s in steps:
            try:
                blockers = json.loads(s["blocked_by"] or "[]")
            except ValueError:
                continue
            edges += [(f"step:{by_idx[b]}", f"step:{s['id']}", "blocks") for b in blockers if b in by_idx]
        return edges

    # ------------------------------------------------------------ graph
    def build(self, focus: str | None = None, depth: int = 1, limit: int = MAX_NODES) -> dict[str, Any]:
        self._refs = None
        if focus:
            seeds = [focus]
        else:
            seeds = [f"project:{r['id']}" for r in self.store.rows(
                "SELECT id FROM projects ORDER BY updated_at DESC LIMIT 10")]
            seeds += [f"conversation:{r['id']}" for r in self.store.rows(
                "SELECT id FROM conversations WHERE project_id IS NULL ORDER BY updated_at DESC LIMIT 25")]
            depth = 1
        nodes: dict[str, int] = {}
        edges: dict[tuple[str, str, str], None] = {}
        queue = deque((s, 0) for s in seeds)
        for s in seeds:
            nodes[s] = 0
        truncated = False
        while queue:
            node, d = queue.popleft()
            if d >= depth:
                continue
            for src, dst, kind in self.neighbors(node):
                edges[(src, dst, kind)] = None
                for other in (src, dst):
                    if other not in nodes:
                        if len(nodes) >= limit:
                            truncated = True
                            continue
                        nodes[other] = d + 1
                        queue.append((other, d + 1))
        described = {n: self.describe(n) for n in nodes}
        described = {n: v for n, v in described.items() if v}          # drop dangling references
        out_edges = [{"source": s, "target": t, "kind": k} for s, t, k in edges if s in described and t in described]
        degree: dict[str, int] = {}
        for e in out_edges:
            degree[e["source"]] = degree.get(e["source"], 0) + 1
            degree[e["target"]] = degree.get(e["target"], 0) + 1
        for n, v in described.items():
            v["distance"] = nodes[n]
            if v["type"] == "note" and "orphan" not in v["flags"] and self._is_orphan(v["ref"]):
                v["flags"].append("orphan")
        return {"focus": focus, "nodes": list(described.values()), "edges": out_edges, "truncated": truncated}

    def _is_orphan(self, path: str) -> bool:
        if path.startswith(CONVERSATIONS + "/") or path.startswith("_profile/"):
            return False
        used = self.store.rows("SELECT 1 FROM links WHERE (dst_type='note' AND dst_id=?) OR "
                               "(src_type='note' AND src_id=?) LIMIT 1", (path, path))
        if used:
            return False
        key = ref_key(path)
        return not self.store.rows("SELECT 1 FROM links WHERE dst_type='ref' AND dst_id IN (?,?) LIMIT 1",
                                   (key, PurePosixPath(key).name))

    def describe(self, node: str) -> dict[str, Any] | None:
        ntype, nid = node.split(":", 1)
        base = {"id": node, "type": ntype, "ref": nid, "flags": []}
        if ntype == "note":
            r = self.store.rows("SELECT title, folder, mtime, ai_written FROM notes WHERE path=?", (nid,))
            if not r:
                return None
            r = r[0]
            if nid.startswith(CONVERSATIONS + "/"):
                base["type"] = "transcript"
            if r["ai_written"]:
                base["flags"].append("ai_written")
            if time.time() - r["mtime"] > STALE_DAYS * 86400:
                base["flags"].append("stale")
            return {**base, "label": r["title"], "detail": nid}
        if ntype == "conversation":
            r = self.store.rows("SELECT title, project_id FROM conversations WHERE id=?", (nid,))
            return {**base, "label": r[0]["title"], "detail": "chat"} if r else None
        if ntype == "artifact":
            r = self.store.rows("SELECT relpath, status, kind FROM artifacts WHERE id=?", (nid,))
            if not r:
                return None
            if r[0]["status"] == "failed":
                base["flags"].append("failed")
            return {**base, "label": PurePosixPath(r[0]["relpath"]).name,
                    "detail": f"{r[0]['relpath']} ({r[0]['kind']}, {r[0]['status']})"}
        if ntype == "project":
            r = self.store.rows("SELECT name, status FROM projects WHERE id=?", (nid,))
            if not r:
                return None
            if r[0]["status"] in ("needs_review", "failed"):
                base["flags"].append("failed")
            lane = self.store.rows("SELECT lane FROM projects WHERE id=?", (nid,))[0]["lane"]
            what = "investigation" if lane == "rea" else "project"
            return {**base, "label": r[0]["name"], "detail": f"{what} ({r[0]['status']})"}
        if ntype == "campaign":
            r = self.store.rows("SELECT name, status FROM campaigns WHERE id=?", (nid,))
            if not r:
                return None
            if r[0]["status"] == "needs_review":
                base["flags"].append("failed")
            return {**base, "label": r[0]["name"], "detail": f"rebuild campaign ({r[0]['status']})"}
        if ntype == "rea_target":
            r = self.store.rows("SELECT name, path, kind FROM rea_targets WHERE id=?", (nid,))
            return {**base, "label": r[0]["name"], "detail": f"REA target ({r[0]['kind']}): {r[0]['path']}"} if r else None
        if ntype == "step":
            r = self.store.rows("SELECT idx, title, status, kind, project_id FROM project_steps WHERE id=?", (nid,))
            if not r:
                return None
            if r[0]["status"] == "failed":
                base["flags"].append("failed")
            if r[0]["status"] == "running":
                base["flags"].append("running")
            kind = "for you" if r[0]["kind"] == "task" else r[0]["kind"]
            return {**base, "label": f"{r[0]['idx'] + 1}. {r[0]['title']}",
                    "detail": f"{kind} step ({r[0]['status']})", "project": r[0]["project_id"]}
        return None
