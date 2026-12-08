---
name: handoff
description: Instructions for the hand-off brief ALIAS writes when you type /handoff or press Hand off. Edit your copy in _skills/handoff to change the brief.
user-invocable: false
disable-model-invocation: true
---

Write a hand-off brief so a fresh chat can continue this work without the old conversation.

Start with one line: "Brief written {today}. Things may have changed since; check before acting."
Then write exactly these headings, each with short bullet points ("- none" if empty):
## Goal
## Where we are
## Decisions
## Files
## Open questions
## Next step
## Useful skills

Rules:
- Point to things instead of copying them: give file paths, note paths and names, not their contents.
- Keep names, numbers, paths and versions exactly. Never invent anything.
- Leave out passwords, keys and tokens, even if they appeared in the chat.
- Under "Useful skills", name skills (like /grill, /spec, /research) that fit the next step, if any.
- At most 400 words.

_Adapted for ALIAS from the handoff skill in mattpocock/skills (MIT)._
