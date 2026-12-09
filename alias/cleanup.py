"""Archive and delete chats and projects.

Archive hides a chat or project from the sidebar and lists and keeps everything; it can be undone.
Delete removes it from ALIAS's database. What it made on disk is not destroyed outright: its workspace
folder goes to the Windows Recycle Bin and its transcript note is removed from the vault (the vault's
git history keeps it). Notes it saved to the Library on purpose stay.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable

from alias.artifacts import PathError
from alias.db import Store
from alias.trash import to_recycle_bin

log = logging.getLogger(__name__)

BUSY = ("planning", "running")


class CleanupError(ValueError):
    """A delete or archive that can't be done in the current state (message is for the user)."""


class Cleanup:
    def __init__(self, store: Store, data_root: Path, brain=None, trash: Callable[[Path], bool] = to_recycle_bin):
        self.store = store
        self.data_root = Path(data_root)
        self.brain = brain
        self.trash = trash

    # ------------------------------------------------------------ chats
    def _conversation(self, cid: str) -> dict[str, Any]:
        conv = self.store.get_conversation(cid)
        if not conv:
            raise KeyError(cid)
        return conv

    def archive_conversation(self, cid: str, archived: bool = True) -> dict[str, Any]:
        self._conversation(cid)
        self.store.run("UPDATE conversations SET archived_at=? WHERE id=?", (time.time() if archived else None, cid))
        return self.store.get_conversation(cid)

    def conversation_info(self, cid: str) -> dict[str, Any]:
        """What deleting this chat removes (for the confirmation dialog)."""
        conv = self._conversation(cid)
        project = self._project_of(conv)
        folder = self.data_root / ("projects" if project else "workspaces") / (project["id"] if project else cid)
        return {"id": cid, "title": conv["title"], "archived": conv.get("archived_at") is not None,
                "messages": self._count("SELECT COUNT(*) AS n FROM messages WHERE conversation_id=?", cid),
                # files it made and files you attached: everything in its folder
                "files": sum(1 for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else 0,
                "project": {"id": project["id"], "name": project["name"], "status": project["status"]} if project else None}

    def delete_conversation(self, cid: str) -> dict[str, Any]:
        conv = self._conversation(cid)
        project = self._project_of(conv)
        if project:
            raise CleanupError(f"This chat belongs to the project '{project['name']}'. Delete the project on the "
                               "Projects page (or archive this chat to hide it).")
        info = self.conversation_info(cid)
        recycled = self._recycle(self.data_root / "workspaces" / cid)
        self._remove_conversation(conv)
        return {**info, "deleted": True, "recycled": recycled}

    def _remove_conversation(self, conv: dict[str, Any]) -> None:
        cid = conv["id"]
        for row in self.store.rows("SELECT dst_id FROM links WHERE src_type='conversation' AND src_id=? "
                                   "AND kind='captured_as'", (cid,)):
            self._delete_note(row["dst_id"], f"Delete conversation: {conv['title']}")
        self.store.transaction([
            ("DELETE FROM events WHERE job_id IN (SELECT id FROM jobs WHERE conversation_id=?)", (cid,)),
            ("DELETE FROM jobs WHERE conversation_id=?", (cid,)),
            ("DELETE FROM messages WHERE conversation_id=?", (cid,)),
            ("DELETE FROM compactions WHERE conversation_id=?", (cid,)),
            ("DELETE FROM artifacts WHERE conversation_id=?", (cid,)),
            ("DELETE FROM links WHERE (src_type='conversation' AND src_id=?) OR (dst_type='conversation' AND dst_id=?)",
             (cid, cid)),
            ("DELETE FROM conversations WHERE id=?", (cid,)),
        ])
        log.info("Deleted conversation %s (%s)", cid, conv["title"])

    # ------------------------------------------------------------ projects
    def _project(self, pid: str) -> dict[str, Any]:
        rows = self.store.rows("SELECT * FROM projects WHERE id=?", (pid,))
        if not rows:
            raise KeyError(pid)
        return rows[0]

    def archive_project(self, pid: str, archived: bool = True) -> dict[str, Any]:
        p = self._project(pid)
        if archived and p["status"] in BUSY:
            raise CleanupError("This project is still working. Pause or cancel it first.")
        stamp = time.time() if archived else None
        statements = [("UPDATE projects SET archived_at=? WHERE id=?", (stamp, pid))]
        if p["conversation_id"]:                      # its chat leaves (or returns to) the sidebar with it
            statements.append(("UPDATE conversations SET archived_at=? WHERE id=?", (stamp, p["conversation_id"])))
        self.store.transaction(statements)
        return self._project(pid)

    def delete_project(self, pid: str) -> dict[str, Any]:
        p = self._project(pid)
        if p["status"] in BUSY:
            raise CleanupError("This project is still working. Pause or cancel it first, then delete it.")
        files = self._count("SELECT COUNT(*) AS n FROM artifacts WHERE project_id=?", pid)
        recycled = self._recycle(self.data_root / "projects" / pid)
        conv = self.store.get_conversation(p["conversation_id"]) if p["conversation_id"] else None
        if conv:
            self._remove_conversation(conv)
        self.store.transaction([
            ("DELETE FROM events WHERE job_id IN (SELECT id FROM jobs WHERE project_id=?)", (pid,)),
            ("DELETE FROM jobs WHERE project_id=?", (pid,)),
            ("DELETE FROM artifacts WHERE project_id=?", (pid,)),
            ("DELETE FROM project_steps WHERE project_id=?", (pid,)),
            ("DELETE FROM spec_gaps WHERE build_project_id=?", (pid,)),         # a build's own questions
            ("UPDATE spec_gaps SET gap_project_id=NULL, status=CASE WHEN status='asking' THEN 'open' ELSE status END "
             "WHERE gap_project_id=?", (pid,)),                                  # a deleted gap investigation
            ("DELETE FROM links WHERE (src_type='project' AND src_id=?) OR (dst_type='project' AND dst_id=?)", (pid, pid)),
            ("DELETE FROM projects WHERE id=?", (pid,)),
        ])
        log.info("Deleted project %s (%s)", pid, p["name"])
        return {"id": pid, "name": p["name"], "deleted": True, "files": files, "recycled": recycled}

    # ------------------------------------------------------------ helpers
    def _project_of(self, conv: dict[str, Any]) -> dict[str, Any] | None:
        if not conv.get("project_id"):
            return None
        rows = self.store.rows("SELECT * FROM projects WHERE id=?", (conv["project_id"],))
        return rows[0] if rows else None

    def _count(self, sql: str, *params: Any) -> int:
        return int(self.store.rows(sql, params)[0]["n"])

    def _recycle(self, folder: Path) -> bool:
        """Files first: if the Recycle Bin refuses, nothing is removed from the database."""
        if not folder.exists():
            return False
        try:
            return bool(self.trash(folder))
        except OSError as exc:
            raise CleanupError(f"Could not move {folder} to the Recycle Bin ({exc}). Close any program using "
                               "those files and try again.") from exc

    def _delete_note(self, rel: str, message: str) -> None:
        if not self.brain:
            return
        try:
            self.brain.delete(rel, message)
        except PathError:
            pass                                       # already gone
        except Exception:
            log.exception("could not delete transcript note %s", rel)
