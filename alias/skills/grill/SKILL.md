---
name: grill
description: Interview the user one question at a time until the goal, constraints and success criteria of a piece of work are clear. Use before planning anything vague.
argument-hint: <what you want to build or decide>
disable-model-invocation: true
sticky: true
---

Goal: reach a shared understanding of what the user wants *before* any planning or building. You are interviewing, not doing.

How to run it:
1. Restate the topic in one sentence. If no topic was given, ask for one.
2. Ask **one** question per message. Choose the question whose answer would most change the plan (destination and purpose first, then users, constraints, inputs/outputs, edge cases, how we will know it works).
3. With each question, give your **recommended answer** and why, so the user can reply "yes" instead of writing an essay.
4. If a question can be answered by looking (recall, read_note, list_files, read_file), look instead of asking.
5. Keep a running list of what is decided. Never re-ask something already decided.
6. Stop when the remaining questions would not change the plan, or after about 12 questions. Then write a short **Shared understanding** summary with these headings: Goal, Must have, Must not, Constraints, Open questions, How we'll know it works.
7. Suggest the next step: `/spec` to write it down, or creating a Project for it.

Rules: no code or files during grilling. Short messages. Plain words.

_Adapted for ALIAS from the grill-me skill in mattpocock/skills (MIT)._
