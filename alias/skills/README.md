# Shipped skills

Each folder holds a `SKILL.md` (frontmatter + Markdown instructions); see `__init__.py` for the keys ALIAS reads.
Your own skills live in the vault under `_skills/<name>/SKILL.md` and replace a shipped skill of the same name,
so copy one there to change it.

| Skill | Started by | What it does |
|---|---|---|
| grill | you (`/grill`) | Interviews you one question at a time until the work is clear (multi-turn; `/end` stops it) |
| spec | you or ALIAS | Writes a spec file: goal, requirements, non-goals, acceptance checks |
| research | you or ALIAS | Answers a question from your notes and files, with sources |
| retro | you (`/retro`) | Reviews recent runs in the job journal and suggests improvements |
| handoff | ALIAS | The brief written by `/handoff` and the Hand off button |

Built-in commands (not skills): `/end`, `/compact`, `/handoff`.

## Credit

The ideas behind grill, spec, research, retro and handoff come from Matt Pocock's skills,
<https://github.com/mattpocock/skills>, MIT License, Copyright (c) Matt Pocock. The text here was
written for ALIAS (a local model with a small context), not copied.
