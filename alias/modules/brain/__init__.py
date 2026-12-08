"""Second Brain module: agent tools over the vault (see alias/brain.py)."""

from __future__ import annotations

from alias.brain import ProfileFull
from alias.modules import Result, ToolContext

MAX_NOTE_CHARS = 16000


def health(ctx: ToolContext) -> tuple[bool, str]:
    brain = ctx.services.brain
    if brain is None:
        return False, "Vault is not available."
    versioning = "git-versioned" if brain.versioned else "NOT versioned (git not found)"
    emb = brain.embedding_status()
    if not emb["model"]:
        search = "keyword search only"
    elif emb["error"]:
        search = f"keyword search only for now (embedding model: {emb['error']['message']})"
    else:
        search = f"keyword + meaning search ({emb['embedded']}/{emb['chunks']} passages embedded)"
    return True, f"Vault at {brain.vault} ({versioning}; {search})."


def remember(ctx: ToolContext, text: str, title: str | None = None, folder: str = "00_Inbox") -> Result:
    if not text.strip():
        return Result.failure("brain.empty", "Nothing to remember.", retriable=True)
    cap = ctx.services.get_settings().profile_max_chars
    try:
        rel = ctx.services.brain.remember(text, title=title, folder=folder or "00_Inbox",
                                          source=f"chat:{ctx.conversation_id}", profile_cap=cap)
    except ProfileFull as exc:
        return Result.failure(
            "brain.profile_full", f"Not saved: {exc}",
            hint="Save it to a regular note instead (for example folder 02_Areas/<area> or 03_Resources/<topic>), "
                 "and tell the user their profile note is full so they can tidy it in the Library.",
            retriable=True)
    return Result.success(f"Saved to {rel}.", evidence={"note": rel}, links=[("note", rel, "wrote")])


def recall(ctx: ToolContext, query: str, limit: int = 6) -> Result:
    limit = max(1, min(int(limit or 6), 20))
    hits = ctx.services.brain.search(query, limit=limit + 1, include_system=False)   # profile is already in the prompt
    # Don't let a conversation recall its own live transcript as "memory".
    own = ctx.conversation_id[-6:]
    hits = [h for h in hits if not h["path"].endswith(f"_{own}.md")][:limit]
    if not hits:
        return Result.success(f"No notes found for '{query}'.")
    lines = [f"- {h['path']} | {h['title']}{' (AI-written)' if h['ai_written'] else ''}\n  {h['snippet']}"
             for h in hits]
    paths = [h["path"] for h in hits]
    return Result.success("\n".join(lines), evidence={"paths": paths},
                          links=[("note", p, "recalled") for p in paths])


def read_note(ctx: ToolContext, path: str) -> Result:
    text = ctx.services.brain.read(path)
    if len(text) > MAX_NOTE_CHARS:
        text = text[:MAX_NOTE_CHARS] + "\n[... note truncated]"
    return Result.success(text, evidence={"note": path}, links=[("note", path, "read")])
