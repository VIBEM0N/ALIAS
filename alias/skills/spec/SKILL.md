---
name: spec
description: Turn what was discussed into a written spec file (goal, requirements, non-goals, acceptance checks, open questions) in the workspace. Use when the user wants something written down before building.
argument-hint: <file name, default spec.md>
requires-modules: [files]
---

Write the *destination*, not the route: what must be true when the work is done.

1. Gather what is known: this conversation (including any shared-understanding summary), and relevant notes (recall) or files (list_files, read_file). Don't invent requirements; mark guesses as assumptions.
2. Write the spec with write_file (default name `spec.md`, or the name the user gave) using exactly these sections:
   - **Goal**: one paragraph, why this exists.
   - **Users and situations**: who uses it and when.
   - **Requirements**: numbered, each testable ("The app saves the log as CSV with one row per CAN frame").
   - **Non-goals**: what this deliberately does not do.
   - **Constraints**: platform, versions, performance, privacy, budget.
   - **Acceptance checks**: concrete steps that prove each requirement (inputs → expected result).
   - **Open questions**: what still needs a decision, each with a recommended answer.
   - **Assumptions**: things you assumed that the user should confirm.
3. Reply with a 3-5 line summary and the open questions. Offer to turn the spec into a Project plan.

_Adapted for ALIAS from the to-spec skill in mattpocock/skills (MIT)._
