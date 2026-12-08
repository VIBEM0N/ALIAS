"""Skills module: agent tools over the skill library (see alias/skills)."""

from __future__ import annotations

from alias.modules import Result, ToolContext


def health(ctx: ToolContext) -> tuple[bool, str]:
    lib = ctx.services.skills
    if lib is None:
        return False, "Skill library is not available."
    skills = lib.all().values()
    usable = sum(1 for s in skills if not lib.blocked(s))
    pending = sum(1 for s in skills if s.status == "proposed")
    note = f"; {pending} proposal(s) waiting for approval" if pending else ""
    return True, f"{usable} skill(s) ready{note}."


def use_skill(ctx: ToolContext, name: str) -> Result:
    lib = ctx.services.skills
    try:
        skill, text = lib.load(name)
    except KeyError:
        names = ", ".join(s.name for s in lib.usable(True)) or "none"
        return Result.failure("skill.unknown", f"There is no skill named '{name}'.", f"Available skills: {names}.")
    except PermissionError as exc:
        return Result.failure("skill.blocked", f"The skill '{name}' can't be used: {exc}.")
    links = [("note", skill.path, "used_skill")] if skill.source == "user" else []
    return Result.success(text, evidence={"skill": skill.name, "source": skill.source}, links=links)


def propose_skill(ctx: ToolContext, name: str, description: str, instructions: str) -> Result:
    try:
        rel = ctx.services.skills.propose(name, description, instructions, source=f"chat:{ctx.conversation_id}")
    except ValueError as exc:
        return Result.failure("skill.invalid", str(exc), retriable=True)
    return Result.success(f"Proposed skill '{name}' saved to {rel}. It stays inactive until the user approves it "
                          "on the Modules page. Tell the user what it does.",
                          evidence={"note": rel}, links=[("note", rel, "wrote")])
