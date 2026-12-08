# Research: Matt Pocock's skills, and the Hermes / OpenClaw / Turnstone harnesses (2026-12-07)

What was looked at, what ALIAS should borrow, and what it should skip. Decisions are not made here; see SPEC.md §8 once the user picks.

## Sources

- Videos (Matt Pocock): `/wayfinder` (F3lL98Pj90o), `/handoff` (dtAJ2dOd3ko), skills v1.3 `/implement-spec`, `/pr`, `/retro` (BsJGo1wFTvQ), full workflow tutorial (M6mYodf0dJM).
- github.com/mattpocock/skills (MIT): README plus the SKILL.md of wayfinder, handoff, retro, implement-spec, implement, grill-me, grill-with-docs, to-spec, to-tickets, code-review, prototype, research, setup. aihero.dev/skills (the "main flow" page returned 404).
- Hermes Agent (Nous Research, MIT): docs for the agent loop, prompt assembly, memory, skills, curator, compression, delegation, cron, security, local models.
- OpenClaw (MIT): docs.openclaw.ai architecture, skills, memory, sandboxing; two third-party write-ups (marked as such).
- Turnstone (turnstonelabs, Apache-2.0, v1.9.4): README, architecture, judge, tools, memory, eval docs.

## Facts about ALIAS that frame everything below

- Gemma 4 12B is loaded in LM Studio with a **29,952-token** context.
- ALIAS's fixed per-call cost is **~1,240 tokens** (system prompt ~557 + tool schemas ~683, brain + files active). OpenClaw reportedly reaches 40-50K fixed overhead and Hermes asks for a 64K window. Staying lean is ALIAS's advantage on local models, and every borrowed feature must keep it.
- Chat history is currently cut at 24,000 characters, dropping the oldest turns, with no summary.

## The big ideas, by source

**Matt Pocock's skills (the "process" layer)**
- A skill is a folder with `SKILL.md` (frontmatter `name`, `description`, optional `disable-model-invocation`, `argument-hint`) plus sibling reference files. **User-invoked** skills (`/grill-me`) orchestrate and are tiny; **model-invoked** skills hold the reusable discipline. A user-invoked skill may call model-invoked ones, never another user-invoked one. Only descriptions sit in context (his whole set costs ~660 tokens).
- **Smart zone:** quality drops well before the context limit, so work is cut into pieces that each fit one fresh context. On a 30K local model this applies with more force.
- **Main flow:** grill (interview until shared understanding) → optional prototype → `/to-spec` (the destination) → `/to-tickets` (vertical slices, each sized for one fresh context, with blocking edges) → implement per ticket → code review in a separate fresh agent against the spec and the standards.
- **Wayfinder:** for work too foggy for one plan. A map (parent issue) has tickets of four types: research (AFK, subagent), prototype, grilling (human), task (real-world chores). Tickets have blocking edges; the **frontier** = open, unblocked, unclaimed tickets; **fog** = questions you can't state precisely yet. One ticket per session; each resolution is written back to the map's "Decisions so far" with a pointer to the primary source. "Plan, don't do."
- **Handoff:** compress the current conversation into a Markdown brief for a fresh session: dated, "state may have moved on, check before acting", pointers instead of copies, secrets redacted, a "suggested skills" section, tailored to the next session's stated focus. Saved to the OS temp dir: disposable.
- **Retro:** read real session logs and suggest improvements (navigation, missing automated checks, coding standards, global instructions, tool economy, no-op instructions, missing information). It only **presents** candidates; the human picks. He warns that automating it loops on false positives.
- **implement-spec:** tickets are a task graph; fresh implementer subagent per ticket in its own worktree; merge to an integration branch; final code review in subagents.

**Hermes Agent (the "learning loop" harness)**
- Memory files with **hard character caps** (MEMORY.md 2,200 chars, USER.md 1,375). A write that would overflow is refused, and the agent must consolidate. A frozen snapshot is injected at session start. There's a skip-list (trivial, re-discoverable, raw dumps) and a scan for injection and exfiltration patterns. Its docs warn that models under ~30B may *claim* they saved a memory without calling the tool.
- Skills as procedural memory: an index in the prompt, the full body loaded on demand (`skill_view`), and reference files loaded on demand. Agent-created skills (after hard problems or user corrections), with an optional **write approval** that stages changes. A curator marks unused skills stale after 14 days and archives them after 30, never deletes, and keeps an audit ledger.
- Compaction at 50% of context. The summary uses a fixed template (Goal, Constraints, Progress done/in-progress/blocked, Key Decisions, Relevant Files, Next Steps, Critical Context), keeps every user message verbatim, and archives raw tool results byte-exact before stubbing them. Memory is flushed before compaction. If the summary call fails, there's a cooldown, then a deterministic fallback summary.
- Approvals: smart/manual/off. A **hardline blocklist** that nothing can override, including Windows `format`, `Clear-Disk`, `rd /s /q C:\` and `Stop-Computer`. Unattended runs (cron, API) are **default-deny**.
- Subagents get a fresh context with only goal + context; only their summary returns; leaf children can't use memory or spawn more.

**OpenClaw (the "gateway" harness)**
- Runs are serialized per session. A run gets a runId and an idempotency key.
- Memory: a curated MEMORY.md plus dated daily notes. Detail goes to daily notes, indexed in SQLite with hybrid search; LM Studio is a supported embedding provider. "Dreaming" consolidates in the background and writes promotions to DREAMS.md **for human review**.
- Skills: gated by `requires.bins`, `requires.env` and `os`. Only names and descriptions go into the prompt, under a character budget; when over budget, descriptions are shortened first, then dropped. `skills_search` and `skills_read` load bodies.
- Lessons: its public skill hub was used to spread malware ("treat third-party skills as untrusted code"). One reported CVE: the local Control UI sent its token to an attacker-supplied URL, and the WebSocket server didn't check Origin.

**Turnstone (the "governed loop" harness)**
- Tool pipeline: prepare → approve → execute → guard → atomic fold.
- **Two-tier judge** for risky calls: an instant heuristic (36 priority-ordered rules: tool glob + argument regex → risk, confidence, recommendation), then an optional LLM judge whose verdict streams in later. Auto-approve only when every call in the batch gets a confident "approve". `cancel_on_approval` saves inference when the judge shares one local GPU.
- **Output guard** on tool *results*: flags prompt injection, credentials and encoded payloads, and redacts secrets. It annotates, never blocks.
- Memory index is body-free: each memory has a required one-line `description` that serves as the retrieval hook; bodies are read on demand.
- Tool-output **head/tail projection**: each result is capped to a share of the remaining budget.
- **Eval harness:** JSON test cases (prompt, setup files, expected and forbidden tool calls, expected content regexes, n_runs, holdout cases) with match modes. It flags "json_dump" runs, where the model writes tool-call JSON as text instead of calling the tool. Its prompt optimizer uses cloud models (skip that part).

## What ALIAS should borrow (ranked by value for this build)

1. **Local-port hardening (do first, small).** Found while checking ALIAS against the OpenClaw CVE: the server checks neither Host nor Origin. A DNS-rebinding page could read chats and notes, or turn on Python Runner and run code through Chat. Fix: allow only `127.0.0.1:<port>` and `localhost:<port>` as Host, and require a same-origin Origin on POST/PUT/DELETE.
2. **Context discipline for a 30K model.**
   - Head/tail projection of tool results; the full output goes to an artifact and the model gets a pointer.
   - Compaction with Hermes's template and verbatim user messages, after a memory flush.
   - A **Hand off** action: write a brief and continue in a fresh chat or a project step.
   - A context meter in the UI.
   - REA will produce huge outputs (disassembly, string tables), so this is a prerequisite for M3.
3. **Skills core (procedures as Markdown).**
   - `SKILL.md` in agentskills format under the vault (`_skills/`).
   - Index (name + description) in the prompt under a character budget; a `use_skill` tool loads the body.
   - `/name` slash commands in Chat for user-invoked skills.
   - Gating by `os` and `requires.bins` (e.g. `requires.bins: [ghidra]`).
   - Agent-proposed skills are staged for the user's approval and stored as `ai_written`.
   - Starter set adapted from Matt Pocock's MIT skills, with attribution: grill, handoff, to-spec, research, retro.
   - REA methods (triage an EXE, find the save routine in a GBA ROM) become skills too.
4. **Approval gate + output guard.**
   - Heuristic risk rules first, including Windows commands, with a hardline blocklist; an LLM judge is optional and off by default on one GPU.
   - Project steps in the worker are unattended, so risky tools need approval in the plan or they are denied.
   - The output guard treats tool results as untrusted. Binaries contain arbitrary strings, so REA is a direct prompt-injection channel.
5. **Projects v2 = Wayfinder.**
   - A grill phase before the plan; typed steps (research, prototype, decision, task, build); blocking edges and a frontier instead of a flat list.
   - Decisions are written back to the project with links to their source; the project graph is drawn on the Map.
   - Reverse engineering is pure "fog of war", so this fits REA investigations well: the unknown functions are the frontier, and the findings are the decisions.
6. **Memory hygiene from Hermes and OpenClaw.**
   - A character cap on the profile note, with consolidation on overflow.
   - A check that flags a reply claiming "saved/remembered" when no `remember` call ran (small-model failure mode).
   - Optional background consolidation that proposes changes for review, never writes them silently.
7. **Eval harness (Turnstone-style, local only).**
   - JSON cases with expected and forbidden tool calls, run n times against LM Studio models.
   - Picks the model per role (Gemma vs qwen-coder vs glm), catches prompt regressions, and detects tool-call-JSON-in-text.
8. **Retro over the job journal.** ALIAS already logs every tool call. A Retro skill reads past jobs and *suggests* fixes; the user approves.

## What ALIAS should skip

- Adopting Hermes or OpenClaw wholesale. They need 64K+ contexts or carry tens of thousands of tokens of fixed overhead. Their channel gateways (Telegram, Discord) don't serve this build, and none of ALIAS's distinctive pieces (verified artifacts, REA, ComfyUI, the Map) exist there.
- A public skill marketplace, or auto-installing third-party skills.
- Turnstone's multi-node cluster, PostgreSQL and cloud-model prompt optimizer.
- Docker sandboxes (no Docker on this PC; Windows Home has no Windows Sandbox).
- Fully automatic self-improvement. Retro and skill creation stay human-approved, as Pocock and Hermes's own guards both suggest.

## Addendum: local REA on one GPU, and multi-GPU model placement (2026-12-07)

**Video:** NetworkCoder, "This Local AI Setup Reverse Engineered 4 Apps (125B on 16GB GPU)" (VwUz8rx8kJo).
- **Stack:** RTX 5060 Ti 16 GB → Strata engine → Qwen 3.8 Flash Next 125B (3-bit MoE) → OpenCode agent → REA (morluto/rea, npm `rea-agents`) + Ghidra 12.1.4, connected over MCP. Fully offline.
- **How 125B fits in 16 GB:** it's a mixture-of-experts model. ~47 GB of experts sit in system RAM, and the most-used experts (~8.8 GB) are cached in VRAM. Strata tuned its CPU worker count by measuring: 47 workers gave 39 tok/s; 24 workers gave 73.5; after tuning expert swapping, 77.7 tok/s.
- **First run failed twice, both on memory:**
  1. REA ships 170 tools whose descriptions total ~150K tokens, in a 64K window, so the agent got stuck in a compaction loop. Fix: expose only the 19 tools the job needs.
  2. Long "thinking" (3.5 minutes) filled the context; compaction then discarded the work, and the agent started over. Fix: 128K context and thinking capped at 8K tokens per turn.
  - The video's lesson: "Local AI doesn't fail because the model is dumb. It fails because memory is tight."
- **Method that worked:** overview → list functions → batch decompile → strings → *probe the original binary* with test inputs → rebuild → a differential test rig (same inputs or keystrokes to both versions, compare output byte for byte) → an independent check outside the agent.
- **Results:** calculator, stripped notes app (XOR-scrambled file format), stripped game (hidden XOR-encoded cheat code found without being told), and a real editor (Kilo, ~85 min, cursor polish left). Context use per level: 52%, 62%, 81%.
- **Legal:** only on apps you own or are authorized to inspect.

**What this means for ALIAS:**
- REA in M4 must go through M3's discipline:
  - a per-task tool subset (skills declare their tools; there is no "all 170 tools in the prompt");
  - a reasoning cap for local models;
  - compaction that keeps progress (findings written to files before compacting);
  - the differential test rig as REA's *verifier* (the same "verified output" contract as artifacts).
- Gemma at ~30K context is too small for REA. The REA role needs ≥64K, better 128K, which means a different model, context or placement for that role.

**LM Studio's placement controls (docs + this PC's `lms` CLI):**
- **REST `POST /api/v1/models/load`:** `context_length`, `flash_attention`, `offload_kv_cache_to_gpu`, `eval_batch_size`, `num_experts`, `echo_load_config`.
- **REST `GET /api/v1/models`:** per model, `max_context_length`, `params_string`, `quantization`, `size_bytes`, and `loaded_instances[].config`, which includes the loaded context.
- **`lms load` on this PC also offers** `--gpu off|max|0..1` (offload ratio), `--context-length`, `--parallel`, `--ttl`, `--identifier`, `--estimate-only` (predicts GPU and total memory without loading), `--auto` (pick context and placement from available resources) and an undocumented `--engine-config-file`. The last is unverified; it may expose raw llama.cpp options such as tensor split and expert placement.
- **GUI-only (saved as LM Studio per-model defaults, which `lms load` honors):** enabling or disabling individual GPUs, the split strategy (evenly / priority order), limiting weights to dedicated VRAM, and "MoE expert weights onto CPU" (number of layers, equivalent to llama.cpp `--n-cpu-moe`).
- **This PC:** one RTX 5070 with 12 GB (11.5 GB in use with Gemma + nomic loaded) and 31 GB RAM.

**Proposed design (not built):**
- **Hardware profile:** detect GPUs (count, VRAM total and free) and RAM, re-checked at startup.
- **Model roles,** each with its own placement: chat, planner, coder, vision, embedding, REA. Each role sets the model, context, GPU ratio, KV-cache placement, flash attention, parallel and TTL, and is loaded by ALIAS through `lms load` (the CLI has `--gpu`, which REST lacks).
- **Memory budget:** `--estimate-only` before loading, summed across roles that must coexist, with a warning or a suggested lower context or GPU ratio when it won't fit. This also covers the "evict each other" problem from M2.
- **Multi-GPU:**
  - ALIAS shows each GPU and what's on it.
  - The split itself is set once in LM Studio's GPU settings, since LM Studio has no API for it, and ALIAS checks the result.
  - If `--engine-config-file` proves to accept llama.cpp options, ALIAS could set the split and expert placement per role itself.
- **Optional extra engines per role:** keep LM Studio as the default. Any OpenAI-compatible local server (llama.cpp `llama-server` with `--tensor-split` / `--n-cpu-moe`, or Strata for very large MoE models) can be attached to a single role, e.g. REA, without replacing LM Studio.

_(Built in M3 part 2 as `alias/hardware.py`, `alias/runtime.py` and the Models page.)_

## Addendum 2: two more videos (2026-12-07, evening)

### "llama.cpp 1.0 Just Made Your GPU Bigger" (Locally, IdMh59ezUL8)
Measured on a 12 GB RTX 3060 with Llama 3.1 8B Q4_K_M:
- **KV-cache type sets how long a chat fits.**
  - Default f16 fits 43,776 tokens; q8_0 fits 79,616 (1.82x, available before 1.0); the new FP8 fits 84,224 (1.92x).
  - Empty-chat speed is about the same for all three.
  - At a 32K chat, f16 writes 31.5 tok/s, q8_0 24.9 and FP8 18.2 (the 3060 has no FP8 hardware).
  - The video's advice: on RTX 30 cards use q8_0. On RTX 40/50 cards (FP8 hardware, which includes this PC's 5070) try FP8 first, but measure speed at a long chat.
- **Windows trap:** a card that runs out of VRAM quietly borrows system RAM, so a model can "fit" and then crawl. Sizes should come from free *dedicated* VRAM. ALIAS's budget already uses nvidia-smi's dedicated memory.
- **MoE expert cache** (llama.cpp ≥0.9, `llama-server`):
  - Keep the experts in RAM and give the expert cache the GPU's spare VRAM (~7 GB). The cache had the needed expert 98.8% of the time.
  - Gemma 4 26B-A4B (a 17 GB file) ran on the 12 GB card at **31.1 tok/s**, against 13.2 tok/s with experts plainly in RAM.
  - The new "CPU share" setting was slower on a 6-core Ryzen; leave it at 0 unless the tuning script says otherwise.
- **Version:** 1.0 is not faster on dense models (−2.5%). It adds a stable API, a new web UI, an OpenAI-style `/v1/audio/speech` endpoint, and server security fixes (CORS, DNS rebinding, a proxy that could be pointed at other machines).
- **Packaging:** LM Studio ships llama.cpp inside runtime packs and doesn't say which upstream build each uses. Strata holds its speed as the chat grows (one report: Qwen 3.8 Flash Next at ~42 tok/s at 32K on a 3060).

**Checked on this PC:**
- `lms load` has **no KV-cache flag**. The cache type, like the GPU split, is a per-model setting in LM Studio (K/V cache quantization needs flash attention), and `lms load` honors it.
- The selected runtime is `llama.cpp-win-x86_64-nvidia-cuda12-avx2@2.83.0`; an update to 2.84.0 is available.

**For ALIAS:**
1. **Biggest cheap win:** set Gemma's K/V cache to q8_0 (or FP8 if the runtime offers it) in LM Studio. The same VRAM should then hold roughly twice the context (≈30K → ≈55-60K). That directly relaxes the context budget that compaction works against, and is a step toward REA's ≥64K. This is the user's LM Studio setting; ALIAS only explains it and measures the result (the estimate and `lms ps` show the new context).
2. **A stronger model on the same card:** Gemma 4 26B-A4B through `llama-server` with the expert cache, attached as an engine for one role (planner, coder or REA). Roles and engines already support this; it needs llama.cpp ≥0.9 installed separately.
3. **Engines must stay local:** an engine URL that isn't loopback is warned about, and `llama-server` should be ≥1.0 for the DNS-rebinding fixes.
4. **Measure speed, not just fit:** record tokens/second per reply (usage ÷ time) so a quantized cache or spilled model that crawls at long context shows up. This feeds the eval harness.

### "MCP vs API Explained" (KodeKloud, kn6dxL53NkM)
- The model never executes anything. An *execution layer* outside it holds credentials, makes calls, handles failures and returns text. MCP is a public standard for that layer: discovery ("what actions do you offer?") plus a short menu of AI-shaped actions. It sits in front of APIs and doesn't replace them.
- An MCP server wraps chains of low-level calls (channel name → ID, date formats, pagination, user IDs → names) into one clearly named action. Raw API docs are written for developers; MCP menus are written for models.
- **Two warnings:**
  - **Context cost:** loading every action from every server fills the context. Newer apps *search* for the right actions and load only those.
  - **Keys:** the model must never see API keys. The execution layer keeps them, and approval before risky actions still has to be set up.
- Use a direct integration for one app or a one-off. MCP pays off when many apps share the same systems.

**For ALIAS:**
- ALIAS's modules are already its execution layer: the model only names operations; manifests, risk levels and the approval gate run them. This confirms the design.
- **M4 (REA over MCP) and B4 (connectors) need deferred tool loading.** The prompt gets one `find_tools(query)` operation and a short catalogue (server and action names). Only the tools found are added to the next model call, capped by a token budget, the same progressive disclosure as skills. This is the same lesson as the REA video (170 tools → 19).
- MCP tools default to risk `exec`/`net` through the existing approval gate. Credentials live in ALIAS's config, never in prompts. The output guard already redacts keys that leak into results.
