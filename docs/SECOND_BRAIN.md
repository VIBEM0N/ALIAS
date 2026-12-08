# ALIAS Second Brain: design

*Researched 2026-12-07. Status: design. Foundation (B1) is scheduled into M1.*

## What "second brain" means here

It is more than Skills. Existing projects combine four things:

1. **A method for knowledge** (Tiago Forte's *Building a Second Brain*): **CODE** = Capture → Organize → Distill → Express, organized with **PARA** = Projects · Areas · Resources · Archive (plus an Inbox).
2. **A personal knowledge base the AI maintains** (Karpathy's "LLM Wiki" pattern, April 2026): raw sources are kept unchanged; the LLM "compiles" them into a linked Markdown wiki, answers questions from it, and periodically "lints" it for contradictions, gaps and stale pages.
3. **Agent memory** (Letta/MemGPT, Mem0, Zep/Graphiti, Cognee): several kinds of memory with different jobs:
   - core/profile memory that is always in context;
   - episodic memory (what happened);
   - semantic memory (facts, entities, relations, which Graphiti stores *with validity periods*, so old facts are superseded instead of lost);
   - procedural memory (how to do things: skills, lessons).
   Letta now keeps agent memory as **git-versioned Markdown files** and runs background **"sleep-time"/"dream" agents** that reflect on recent work and reorganize memory.
4. **A usable surface** (Khoj, Basic Memory, Obsidian): search and chat over your own documents and the web, and notes readable and editable as plain Markdown in Obsidian with `[[wikilinks]]`. Basic Memory also exposes the vault to other AI tools through **MCP**.

## What the old ALIAS builds already had (carried over as ideas)

| Old feature | Becomes |
|---|---|
| Knowledge_Library Markdown notes per project (V1.1) | Vault folders under PARA |
| `References:` read-only cross-project reuse with hashes (V1.1) | Links between vault notes + project references |
| Project Bible ingestion into Chroma (Engineering Firm) | Ingestion pipeline + local embeddings |
| Web-research notes with sources, superseded excerpt hashes excluded (JARVIZ 3.1) | Source-backed notes with validity/supersession |
| Context pipeline: requirements → artifact inventory → ranked handoffs (V1.6) | Working-memory assembly for each step |
| Skills, global and per project (Forward, Nov 30) | Procedural memory |
| State bus notes per project (V1.5) | Episodic project journal (projected from SQLite) |

## ALIAS design

### Storage: two layers, clear authority

- **`vault/`**: an Obsidian-compatible Markdown folder (frontmatter + `[[wikilinks]]`), **git-versioned** so every AI edit is a commit you can view or revert. **The vault is authoritative for knowledge content.** You can edit it in Obsidian, and ALIAS re-indexes changed files by hash.
- **SQLite** stays authoritative for **jobs, conversations, artifacts and events**, and holds the **search index** for the vault (FTS5 keyword index + embedding vectors + link graph). The index can always be rebuilt from the vault.

```
vault/
  00_Inbox/            captured, not yet filed
  01_Projects/<name>/  one per ALIAS Project (notes, decisions, journal)
  02_Areas/<area>/     ongoing domains, e.g. Reverse_Engineering, Automotive_MS43, Music
  03_Resources/<topic>/ reference material and compiled wiki pages
  04_Archive/
  _sources/            raw captured sources (web pages, PDFs, REA evidence); never edited
  _skills/             procedural memory (SKILL.md files)
  _profile/            core memory: about you, your PC, preferences (always in context, small)
  _index.md            generated map of the vault
```

### Memory types and where they live

| Memory | Content | Store | Used how |
|---|---|---|---|
| Core/profile | your preferences, environment, standing rules | `vault/_profile/` | always in the system prompt (kept small) |
| Working | context for the current Task/step | built on the fly | the context pipeline picks relevant notes, skills and artifacts within a budget |
| Episodic | conversations, job journals, what worked or failed | SQLite (+ Markdown journal projection) | "what did we try last time?" |
| Semantic | notes, compiled wiki pages, entities, facts with `valid_from/superseded_by` | vault + index | recall with citations |
| Procedural | skills and lessons learned | `vault/_skills/` | `/skill-name`, or auto-suggested when relevant |

### The CODE loop inside ALIAS

1. **Capture** (automatic plus "remember this"): conversation summaries, uploads, web pages read, deliverables, REA evidence, ComfyUI outputs with their prompts. Raw sources go to `_sources/` with hash, URL and date.
2. **Organize:** the AI files inbox items into PARA. Each ALIAS Project automatically has its Project folder, and archiving a project moves it to Archive.
3. **Distill:** the AI compiles sources into wiki pages (one topic or entity per page), with links and citations back to `_sources/`. Notes the AI writes are marked as AI-written until you confirm them.
4. **Express:** Tasks and Projects pull from the brain. Deliverables link back to the notes and sources they used.

### Retrieval

Hybrid search, all local:
- **Keyword:** SQLite FTS5.
- **Meaning:** embeddings from LM Studio's **nomic-embed-text**, which you already have installed. A personal-scale vault doesn't need a vector database.
- **Links:** expands to linked notes.

Results always carry their source path. Retrieved text is treated as **data, never as instructions**.

### Maintenance ("sleep-time" jobs on the worker, when idle)

- **Reflect:** after a Project or a long chat, write lessons and propose new or updated skills.
- **Lint:** find contradictions, superseded facts, broken links, orphan notes, stale sources and duplicates. Propose fixes; low-risk fixes (index, links) can be automatic.
- **Consolidate:** merge duplicates, split oversized pages, regenerate `_index.md`.

These run as background jobs, show up in the Activity panel, and commit to vault git. Anything that changes meaning is proposed for your approval rather than done silently.

### Interfaces

- **Agent tools** (from a `brain` module): `remember`, `recall`, `read_note`, `write_note`, `link`, `file_to`, `list_skills`, `use_skill`.
- **UI:** a Library page (browse PARA, search, view a note with backlinks and sources) and a "remember" action on any message.
- **Later:** an MCP server exposing the vault to Claude Code and other agents (like Basic Memory). Vision captions for images via glm-4.6v.

## Build phases

| Phase | Scope | With milestone |
|---|---|---|
| **B1 Foundation** | vault folders + git, profile memory in prompt, conversation capture to Inbox, FTS5 index, `remember`/`recall`/`read_note` tools, Library page basics | **M1** |
| B2 Distill + skills | embeddings via nomic, wiki compile from sources, skills (`/name`, auto-suggest), PARA filing, project journals | M2 |
| B3 Sleep-time | reflect, lint, consolidate jobs; facts with validity periods and supersession; entity pages | after M3 (REA evidence feeds it) |
| B4 Reach | MCP server, document ingestion (PDF/DOCX), image captions, Obsidian round-trip tests | M7 |

## References

- Tiago Forte, Building a Second Brain / PARA: https://buildingasecondbrain.com/
- Karpathy, LLM Wiki gist: https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f
- Letta memory (MemFS, sleep-time/dream subagents): https://docs.letta.com/letta-code/memory/index.md, https://www.letta.com/blog/context-repositories
- Zep/Graphiti temporal knowledge graph: https://github.com/getzep/graphiti, https://arxiv.org/html/2501.13956v1
- Basic Memory (Markdown knowledge graph + MCP + Obsidian): https://raw.githubusercontent.com/basicmachines-co/basic-memory/main/README.md
- Khoj (self-hosted AI second brain): https://github.com/khoj-ai/khoj
- Memory-layer comparisons (vendor-written, read critically): https://www.braintrust.dev/articles/best-ai-agent-memory-tools-2026, https://atlan.com/know/best-ai-agent-memory-frameworks-2026/
