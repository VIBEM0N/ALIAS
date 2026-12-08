"""Skills: procedures written as Markdown (SPEC §6e.5).

A skill is a folder with a ``SKILL.md`` (agentskills.io style): YAML-ish frontmatter
plus Markdown instructions. Shipped skills live next to this file; the user's live
in the vault under ``_skills/<name>/SKILL.md`` (git-versioned, editable in
Library) and win on a name clash.

Frontmatter keys ALIAS reads::

    name: grill                       # lowercase, digits, hyphens; matches the folder
    description: one line: what it does and when to use it
    argument-hint: <topic>            # shown after /name in the UI
    disable-model-invocation: true    # only the user can start it (/name)
    user-invocable: false             # not offered as /name (used by ALIAS itself)
    sticky: true                      # stays active over several turns until /end
    platforms: [windows]              # gating: windows / linux / macos
    requires-bins: [ghidra]           # gating: programs on PATH
    requires-modules: [files]         # gating: ALIAS modules that must be on
    status: proposed                  # AI-proposed, inactive until approved

Only names and descriptions of usable skills go into the prompt, under a
character budget; ``use_skill`` loads the body when the model needs it.
"""

from __future__ import annotations

import logging
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("alias.skills")

BUILTIN_DIR = Path(__file__).parent
USER_FOLDER = "_skills"
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SLASH = re.compile(r"^/([a-z0-9][a-z0-9-]{0,63})(?:\s+([\s\S]*))?$")
BUILTIN_COMMANDS = {"end": "End the active multi-turn skill",
                    "compact": "Summarize older turns now to free context",
                    "handoff": "Write a brief and continue in a fresh chat"}
PLATFORM = {"win32": "windows", "linux": "linux", "darwin": "macos"}.get(sys.platform, sys.platform)
_FM = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """The YAML subset skills use: scalars, booleans, [a, b] lists and '- item' lists."""
    m = _FM.match(text)
    if not m:
        return {}, text
    meta: dict[str, Any] = {}
    key = None
    for raw in m.group(1).splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.match(r"^\s+-\s+(.*)$", line)
        if item and key is not None:
            if not isinstance(meta.get(key), list):
                meta[key] = []
            meta[key].append(_scalar(item.group(1)))
            continue
        kv = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not kv:
            continue
        key, value = kv.group(1).strip().lower(), kv.group(2).strip()
        if value.startswith("[") and value.endswith("]"):
            meta[key] = [_scalar(v) for v in value[1:-1].split(",") if v.strip()]
        elif value == "":
            meta[key] = ""                     # may become a '- item' list
        else:
            meta[key] = _scalar(value)
    return meta, text[m.end():]


def _scalar(v: str) -> Any:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    low = v.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    return v


def _list(v: Any) -> list[str]:
    if isinstance(v, list):
        return [str(x) for x in v if str(x).strip()]
    return [s.strip() for s in str(v or "").split(",") if s.strip()]


@dataclass
class Skill:
    name: str
    description: str
    body: str
    source: str                      # "builtin" | "user"
    path: str                        # vault-relative for user skills, absolute for builtin
    argument_hint: str = ""
    model_invocable: bool = True
    user_invocable: bool = True
    sticky: bool = False
    status: str = "active"           # "active" | "proposed"
    platforms: list[str] = field(default_factory=list)
    requires_bins: list[str] = field(default_factory=list)
    requires_modules: list[str] = field(default_factory=list)
    ai_written: bool = False
    files: list[str] = field(default_factory=list)       # sibling reference files

    def as_dict(self, blocked: str = "") -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "source": self.source, "path": self.path,
                "argument_hint": self.argument_hint, "model_invocable": self.model_invocable,
                "user_invocable": self.user_invocable, "sticky": self.sticky, "status": self.status,
                "platforms": self.platforms, "requires_bins": self.requires_bins,
                "requires_modules": self.requires_modules, "ai_written": self.ai_written,
                "files": self.files, "blocked": blocked, "usable": not blocked}


def parse_skill(text: str, source: str, path: str, folder_name: str, files: list[str] | None = None) -> Skill:
    meta, body = parse_frontmatter(text)
    name = str(meta.get("name") or folder_name).strip().lower()
    if not NAME.match(name):
        raise ValueError(f"skill name '{name}' must be lowercase letters, digits and hyphens")
    description = " ".join(str(meta.get("description") or "").split())
    if not description:
        raise ValueError(f"skill '{name}' has no description")
    return Skill(
        name=name, description=description, body=body.strip(), source=source, path=path,
        argument_hint=str(meta.get("argument-hint") or ""),
        model_invocable=not bool(meta.get("disable-model-invocation", False)),
        user_invocable=bool(meta.get("user-invocable", True)),
        sticky=bool(meta.get("sticky", False)),
        status="proposed" if str(meta.get("status", "")).lower() == "proposed" else "active",
        platforms=[p.lower() for p in _list(meta.get("platforms"))],
        requires_bins=_list(meta.get("requires-bins")),
        requires_modules=_list(meta.get("requires-modules")),
        ai_written=bool(meta.get("ai_written", False)),
        files=files or [])


class SkillLibrary:
    def __init__(self, brain: Any = None, builtin_dir: Path = BUILTIN_DIR,
                 module_enabled: Callable[[str], bool] | None = None, which: Callable[[str], Any] = shutil.which):
        self.brain = brain
        self.builtin_dir = Path(builtin_dir)
        self.module_enabled = module_enabled or (lambda mid: True)
        self.which = which
        self.errors: dict[str, str] = {}

    # ------------------------------------------------------------ reading
    def _builtin(self) -> list[Skill]:
        out = []
        for md in sorted(self.builtin_dir.glob("*/SKILL.md")):
            try:
                files = sorted(p.name for p in md.parent.iterdir() if p.is_file() and p.name != "SKILL.md")
                out.append(parse_skill(md.read_text(encoding="utf-8"), "builtin", str(md), md.parent.name, files))
            except (ValueError, OSError) as exc:
                self.errors[f"builtin:{md.parent.name}"] = str(exc)
        return out

    def _user(self) -> list[Skill]:
        if not self.brain:
            return []
        root = Path(self.brain.vault) / USER_FOLDER
        out = []
        for md in sorted(root.glob("*/SKILL.md")) if root.is_dir() else []:
            rel = md.relative_to(self.brain.vault).as_posix()
            try:
                files = sorted(p.name for p in md.parent.iterdir() if p.is_file() and p.name != "SKILL.md")
                out.append(parse_skill(md.read_text(encoding="utf-8"), "user", rel, md.parent.name, files))
            except (ValueError, OSError) as exc:
                self.errors[rel] = str(exc)
        return out

    def all(self) -> dict[str, Skill]:
        """Every skill by name; the user's version wins over a shipped one."""
        self.errors = {}
        skills = {s.name: s for s in self._builtin()}
        for s in self._user():
            skills[s.name] = s
        return skills

    def blocked(self, s: Skill) -> str:
        """Why a skill can't be used right now, or ''."""
        if s.status == "proposed":
            return "proposed by ALIAS; waiting for your approval"
        if s.platforms and PLATFORM not in s.platforms:
            return f"only for {', '.join(s.platforms)}"
        missing = [b for b in s.requires_bins if not self.which(b)]
        if missing:
            return f"needs {', '.join(missing)} on PATH"
        off = [m for m in s.requires_modules if not self.module_enabled(m)]
        if off:
            return f"needs the {', '.join(off)} module turned on"
        return ""

    def get(self, name: str) -> Skill | None:
        return self.all().get((name or "").strip().lower().lstrip("/"))

    def describe(self) -> list[dict[str, Any]]:
        return [s.as_dict(self.blocked(s)) for s in sorted(self.all().values(), key=lambda s: s.name)]

    def usable(self, for_model: bool = True) -> list[Skill]:
        return [s for s in sorted(self.all().values(), key=lambda s: s.name)
                if not self.blocked(s) and (s.model_invocable if for_model else s.user_invocable)]

    def index_text(self, budget: int) -> str:
        """Names + descriptions for the prompt, within ``budget`` characters.

        Over budget, descriptions are shortened to their first sentence, then cut,
        then skills are dropped (names stay findable through use_skill errors).
        """
        skills = self.usable(for_model=True)
        if not skills or budget <= 0:
            return ""
        full = [f"- {s.name}: {s.description}" for s in skills]
        if sum(len(x) + 1 for x in full) <= budget:
            return "\n".join(full)
        short = [f"- {s.name}: {re.split(r'(?<=[.!?])\s', s.description, 1)[0]}" for s in skills]
        if sum(len(x) + 1 for x in short) <= budget:
            return "\n".join(short)
        each = max(20, budget // len(skills) - 2)
        lines, used = [], 0
        for line in short:
            line = line if len(line) <= each else line[: each - 3] + "..."
            if used + len(line) + 1 > budget:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines)

    def load(self, name: str) -> tuple[Skill, str]:
        """(skill, text for the model). Raises KeyError / PermissionError."""
        s = self.get(name)
        if not s:
            raise KeyError(name)
        why = self.blocked(s)
        if why:
            raise PermissionError(why)
        text = f"# Skill: {s.name}\n\n{s.body}"
        if s.files:
            where = s.path.rsplit("/", 1)[0] if s.source == "user" else ""
            text += ("\n\nReference files in this skill: " + ", ".join(s.files)
                     + (f" (read them with read_note '{where}/<file>')" if where else ""))
        return s, text

    def slash(self, text: str) -> tuple[str, str] | None:
        """('name', 'arguments') if ``text`` starts with /name for a known skill or built-in command."""
        m = SLASH.match(text.strip())
        if not m:
            return None
        name, args = m.group(1), (m.group(2) or "").strip()
        if name in BUILTIN_COMMANDS:
            return name, args
        s = self.get(name)
        return (name, args) if s and s.user_invocable else None

    # ------------------------------------------------------------ proposals
    def propose(self, name: str, description: str, instructions: str, source: str) -> str:
        """Write an AI-proposed skill to the vault, inactive until the user approves it."""
        name = name.strip().lower()
        if not NAME.match(name):
            raise ValueError("Skill names use lowercase letters, digits and hyphens, e.g. 'triage-exe'.")
        if name in BUILTIN_COMMANDS:
            raise ValueError(f"'{name}' is a built-in command.")
        if not self.brain:
            raise ValueError("The vault is not available.")
        existing = self.get(name)
        if existing and existing.source == "user" and existing.status == "active":
            raise ValueError(f"You already have an active skill '{name}'; propose a different name.")
        description = " ".join(description.split())[:300]
        if len(description) < 10 or len(instructions.strip()) < 40:
            raise ValueError("A skill needs a one-line description and real step-by-step instructions.")
        content = (f"---\nname: {name}\ndescription: {description}\nstatus: proposed\n"
                   f"title: Skill: {name}\nai_written: true\nsource: {source}\n---\n\n{instructions.strip()}\n")
        rel = f"{USER_FOLDER}/{name}/SKILL.md"
        return self.brain.write(rel, content, f"Propose skill: {name}", ai_written=True, source=source)

    def approve(self, name: str) -> Skill:
        s = self.get(name)
        if not s or s.source != "user":
            raise KeyError(name)
        if s.status != "proposed":
            return s
        text = self.brain.read(s.path)
        text = re.sub(r"(?m)^status:\s*proposed\s*$\n?", "", text, count=1)
        self.brain.write(s.path, text, f"Approve skill: {name}", ai_written=True, source="user")
        return self.get(name)

    def reject(self, name: str) -> None:
        s = self.get(name)
        if not s or s.source != "user" or s.status != "proposed":
            raise KeyError(name)
        self.brain.delete(s.path, f"Reject skill proposal: {name}")
