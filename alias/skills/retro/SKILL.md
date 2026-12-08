---
name: retro
description: Review recent ALIAS runs from the job journal and suggest concrete improvements (skills, instructions, settings). Suggests only; the user decides.
argument-hint: <optional focus, e.g. "failed project steps">
disable-model-invocation: true
requires-modules: [journal]
---

Look back at what actually happened, not at what should have happened.

1. Call recent_jobs (filter by the user's focus if given). Pick the runs that failed, retried, hit the step limit, were slow, or needed the user to correct ALIAS.
2. For each, call read_job and find the *first* point where things went wrong: a wrong tool, a missing fact, a misunderstood request, a tool error repeated, output that was too long, a model that claimed something no tool did.
3. Group the problems into patterns. Ignore one-offs.
4. Present at most 5 candidates, most valuable first. For each:
   - **What happened** (with job ids as evidence)
   - **Suggested fix**: one of: a new or edited skill (give the text), a sentence for the user's profile note, a setting change (which and why), a module to turn on/off, or "nothing to change".
   - **Risk**: what could get worse.
5. Don't apply anything. Ask which candidates the user wants. For skills, use propose_skill only after the user says yes.

Be skeptical of your own suggestions: a fix that would only have helped once is noise.

_Adapted for ALIAS from the retro skill in mattpocock/skills (MIT)._
