"""Context discipline for chats (SPEC §6e.4): window size, meter, compaction and hand-off.

Local models have small windows (Gemma here: ~30K tokens). Instead of silently
dropping old turns, ALIAS *compacts* them: the model writes a summary with a fixed
template, the summary goes into the system prompt and the newest turns stay
verbatim. Summaries are stored in the ``compactions`` table, so a chat that has
been compacted reads the same after a restart. *Hand off* writes a brief and
continues in a fresh chat that links back to the old one.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable

from alias.attachments import note_for_model
from alias.config import Settings
from alias.db import Store, new_id
from alias.llm import ModelClient, ModelError

log = logging.getLogger("alias.context")

CHARS_PER_TOKEN = 3.2          # conservative for English + code; real counts come back in usage
DEFAULT_WINDOW = 8192          # when neither Settings nor LM Studio says
MIN_KEEP = 2                   # messages that always stay verbatim
KEEP_SHARE = 0.5               # after compacting, recent turns use at most this share of the history budget

COMPACT_PROMPT = """You compress the earlier part of a conversation between a user and ALIAS (a local AI assistant) so it can continue without it.
Write exactly these headings, each with short bullet points ("- none" if empty):
## Goal
## Constraints and preferences
## Progress
## Decisions
## Files
## Next steps
Keep names, numbers, paths, versions and the user's own wording of requirements exactly. Merge the summary so far with the new turns; drop small talk. Never invent anything. At most 350 words."""

HANDOFF_PROMPT = """Write a hand-off brief so a fresh chat can continue this work without the old conversation.
Write exactly these headings, each with short bullet points ("- none" if empty):
## Goal
## Where we are
## Decisions
## Files
## Open questions
## Next step
Keep names, numbers, paths and versions exactly. Never invent anything. At most 400 words."""


def estimate_tokens(chars: int | str) -> int:
    n = len(chars) if isinstance(chars, str) else chars
    return int(n / CHARS_PER_TOKEN) + 1 if n else 0


def message_text(m: dict[str, Any]) -> str:
    """A stored message as the model sees it in history (with its verified files)."""
    content = m["content"]
    meta = m.get("meta") or {}
    files = meta.get("artifacts") or []
    if files:
        content += "\n[Files from this reply: " + ", ".join(f"{a['relpath']} ({a['status']})" for a in files) + "]"
    if meta.get("attachments"):                   # the + button under the chat box (alias.attachments)
        content += "\n\n" + note_for_model(meta["attachments"])
    return content


_COMMAND = re.compile(r"^\s*/(compact|handoff)\s*$")


def _is_command(m: dict[str, Any]) -> bool:
    """/compact and /handoff turns (and ALIAS's replies to them) are housekeeping, not conversation."""
    if m["role"] == "user":
        return bool(_COMMAND.match(m["content"]))
    return bool((m.get("meta") or {}).get("command"))


class ContextKeeper:
    def __init__(self, store: Store, runtime: Any, client_factory: Callable[[str], ModelClient] = ModelClient):
        self.store = store
        self.runtime = runtime
        self.client_factory = client_factory

    # ------------------------------------------------------------ sizes
    def window(self, settings: Settings, role: str = "chat") -> tuple[int, str]:
        """(context window in tokens, where that number came from)."""
        if settings.context_tokens:
            return settings.context_tokens, "settings"
        try:
            target = self.runtime.resolve(role, settings)
        except ModelError:
            return DEFAULT_WINDOW, "default"
        if target.config.context_length:
            return target.config.context_length, "role"
        if target.managed:
            try:
                loaded = self.runtime.loaded_context(target.request_model)
            except ModelError:
                loaded = None
            if loaded:
                return loaded, "loaded"
        else:
            reported = self.runtime.engine_context(target.base_url)
            if reported:
                return reported, "engine"
        return DEFAULT_WINDOW, "default"

    def budget(self, settings: Settings, fixed_tokens: int) -> int:
        """Tokens history may use: the window minus the fixed prompt, the reply and one tool result."""
        window, _ = self.window(settings)
        reply = min(settings.max_tokens, window // 4)
        tool = min(estimate_tokens(settings.tool_output_chars), window // 8)
        return max(512, window - fixed_tokens - reply - tool)

    # ------------------------------------------------------------ stored state
    def latest(self, conversation_id: str) -> dict[str, Any] | None:
        # A hand-off brief counts as the summary of a fresh chat until its first compaction.
        rows = self.store.rows("SELECT * FROM compactions WHERE conversation_id=? AND kind IN ('compaction','handoff') "
                               "ORDER BY created_at DESC LIMIT 1", (conversation_id,))
        return rows[0] if rows else None

    def _live(self, conversation_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """The latest summary and the user/assistant messages after it."""
        summary = self.latest(conversation_id)
        upto = summary["upto_created_at"] if summary else -1.0
        msgs = [m for m in self.store.list_messages(conversation_id)
                if m["role"] in ("user", "assistant") and m["created_at"] > upto and message_text(m).strip()
                and not _is_command(m)]
        return summary, msgs

    def history(self, conversation_id: str, settings: Settings, fixed_tokens: int
                ) -> tuple[str | None, list[dict[str, str]], int]:
        """(summary or None, messages for the model, how many old messages had to be dropped).

        Dropping only happens when compaction failed (the model was unreachable, say).
        """
        summary, msgs = self._live(conversation_id)
        budget = self.budget(settings, fixed_tokens)
        text = summary["summary"] if summary else None
        used = estimate_tokens(text or "")
        kept: list[dict[str, Any]] = []
        for m in reversed(msgs):
            t = estimate_tokens(message_text(m))
            if len(kept) >= MIN_KEEP and used + t > budget:
                break
            used += t
            kept.append(m)
        kept.reverse()
        while len(kept) > 1 and kept[0]["role"] != "user":      # chat templates want a user turn first
            kept.pop(0)
        dropped = len(msgs) - len(kept)
        return text, [{"role": m["role"], "content": message_text(m)} for m in kept], dropped

    def meter(self, conversation_id: str, settings: Settings, fixed_tokens: int) -> dict[str, Any]:
        window, source = self.window(settings)
        summary, msgs = self._live(conversation_id)
        history = sum(estimate_tokens(message_text(m)) for m in msgs) + estimate_tokens(summary["summary"] if summary else "")
        count = self.store.rows("SELECT COUNT(*) AS n FROM compactions WHERE conversation_id=? AND kind='compaction'",
                                (conversation_id,))[0]["n"]
        budget = self.budget(settings, fixed_tokens)
        return {"window": window, "source": source, "fixed": fixed_tokens, "history": history,
                "used": fixed_tokens + history, "budget": budget, "compactions": count,
                "will_compact": history > budget}

    def needs_compaction(self, conversation_id: str, settings: Settings, fixed_tokens: int) -> bool:
        summary, msgs = self._live(conversation_id)
        total = sum(estimate_tokens(message_text(m)) for m in msgs) + estimate_tokens(summary["summary"] if summary else "")
        return total > self.budget(settings, fixed_tokens) and len(msgs) > MIN_KEEP

    # ------------------------------------------------------------ model calls
    def _ask(self, settings: Settings, system: str, user: str, max_tokens: int = 1500) -> str:
        target = self.runtime.resolve("chat", settings)
        client = self.client_factory(target.base_url)
        try:
            model_id = self.runtime.ensure(target, client)
            extra = target.extra or {"reasoning_effort": "none"}     # a summary needs no long thinking
            text = client.complete(model_id, [{"role": "system", "content": system}, {"role": "user", "content": user}],
                                   temperature=target.temperature(0.2), max_tokens=max_tokens, extra=extra)
        finally:
            client.close()
        text = text.strip()
        if not text:
            raise ModelError("context.empty_summary", "The model returned an empty summary.")
        return text

    def _transcript(self, msgs: list[dict[str, Any]], settings: Settings) -> str:
        window, _ = self.window(settings)
        limit = int(window * CHARS_PER_TOKEN * 0.55)            # leave room for the prompt and the summary itself
        texts = [message_text(m) for m in msgs]
        if sum(len(t) for t in texts) > limit and texts:
            each = max(300, limit // len(texts))
            texts = [t if len(t) <= each else t[: each - 40] + " [...cut for length...]" for t in texts]
        lines = [f"{'User' if m['role'] == 'user' else 'ALIAS'}: {t}" for m, t in zip(msgs, texts)]
        return "\n\n".join(lines)[:limit]

    def compact(self, conversation_id: str, settings: Settings, fixed_tokens: int, force: bool = False
                ) -> dict[str, Any] | None:
        """Summarize older turns. None if nothing needed compacting. Raises ModelError."""
        summary, msgs = self._live(conversation_id)
        budget = self.budget(settings, fixed_tokens)
        if len(msgs) <= MIN_KEEP:
            return None
        total = sum(estimate_tokens(message_text(m)) for m in msgs) + estimate_tokens(summary["summary"] if summary else "")
        if not force and total <= budget:
            return None
        keep, acc = 0, 0
        for m in reversed(msgs):
            t = estimate_tokens(message_text(m))
            if keep >= MIN_KEEP and acc + t > budget * KEEP_SHARE:
                break
            acc += t
            keep += 1
        cut = len(msgs) - keep
        if force:
            cut = max(cut, len(msgs) - MIN_KEEP)
        c = cut                                                   # kept turns start with the user
        while 0 < c < len(msgs) and msgs[c]["role"] != "user":
            c -= 1
        if c == 0:
            c = cut
            while c < len(msgs) and msgs[c]["role"] != "user":
                c += 1
        cut = min(c, len(msgs) - 1)
        old = msgs[:cut]
        if not old:
            return None
        prior = f"Summary so far:\n{summary['summary']}\n\n" if summary else ""
        text = self._ask(settings, COMPACT_PROMPT, prior + "New turns to fold in:\n\n" + self._transcript(old, settings))
        row_id = new_id("k")
        self.store.run("INSERT INTO compactions (id, conversation_id, kind, upto_created_at, summary, source_id, created_at) "
                       "VALUES (?,?,?,?,?,?,?)", (row_id, conversation_id, "compaction", old[-1]["created_at"], text,
                                                   summary["id"] if summary else None, time.time()))
        log.info("compacted %d messages of %s into %d chars", len(old), conversation_id, len(text))
        return {"id": row_id, "compacted": len(old), "kept": len(msgs) - cut, "summary": text}

    def handoff(self, conversation_id: str, settings: Settings, prompt: str | None = None) -> dict[str, Any]:
        """Write a brief and start a fresh chat seeded with it. Returns the new conversation.

        ``prompt``: the brief's instructions (the 'handoff' skill); defaults to HANDOFF_PROMPT.
        """
        conv = self.store.get_conversation(conversation_id)
        if not conv:
            raise KeyError(conversation_id)
        summary, msgs = self._live(conversation_id)
        if not msgs and not summary:
            raise ValueError("This chat is empty; there is nothing to hand off.")
        prior = f"Summary of the earliest part:\n{summary['summary']}\n\n" if summary else ""
        brief = self._ask(settings, prompt or HANDOFF_PROMPT,
                          prior + "Conversation:\n\n" + self._transcript(msgs, settings))
        title = conv["title"] if conv["title"] != "New chat" else "earlier chat"
        new = self.store.create_conversation(title=f"Continued: {title}"[:120], project_id=conv.get("project_id"))
        self.store.add_message(new["id"], "assistant",
                               f"**Continuing from \"{title}\".** Here is where we left off:\n\n{brief}",
                               {"handoff_from": conversation_id})
        self.store.run("INSERT INTO compactions (id, conversation_id, kind, upto_created_at, summary, source_id, created_at) "
                       "VALUES (?,?,?,?,?,?,?)", (new_id("k"), new["id"], "handoff", 0.0, brief, conversation_id, time.time()))
        self.store.add_link("conversation", new["id"], "conversation", conversation_id, "continues")
        return self.store.get_conversation(new["id"])
