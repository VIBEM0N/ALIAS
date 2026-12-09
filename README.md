# ALIAS

Local-first AI workstation for Windows: one Chat window that turns requests into verified work, running on LM Studio on this PC.

## Start

**Install once** (no admin rights; ALIAS stays in this folder):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
```

Then start **ALIAS** from the Start menu. It opens in its own window with no console; add `-Desktop` to the install command for a desktop shortcut too.

- On first run `ALIAS.exe` sets up its environment in a console: a hash-verified `uv` and a private Python 3.12 in this folder (`tools\`, `runtime\`, `.venv\`). It never touches your system Python, PATH or registry, apart from the Start menu entry and the Settings › Apps entry the installer adds.
- The window is Qt WebEngine (PySide6), bundled in `.venv`. ALIAS needs neither Edge nor WebView2.
- A startup screen checks the server, the worker, LM Studio, `lms` and your GPU. If LM Studio isn't running, it says what to do, and it continues by itself once LM Studio answers.
- Only one copy runs. Launching again brings the window to the front. Closing the window quits ALIAS, unless a project is running: then ALIAS asks whether to keep working in the tray.
- **Logs** in the sidebar shows the log files, which replace the old console.
- Update: `scripts\update.ps1`. Uninstall: Settings › Apps › ALIAS, or `scripts\uninstall.ps1`; your `data\` is kept unless you type DELETE.
- `ALIAS.exe` isn't signed, so Windows SmartScreen may warn the first time.
- `ALIAS.bat` still works for development (server and console, `browser` / `window`).

LM Studio: start its local server (Developer tab, port 1234). The top-bar dot is green when the model is loaded, amber when LM Studio is up but the model isn't loaded yet, and red when LM Studio is unreachable. Hover the dot for details.

## Where things are

| Folder | Contents |
|---|---|
| `alias/` | the app (FastAPI server, LM Studio client, agent loop, SQLite store, web UI in `alias/web`) |
| `alias/modules/<id>/` | one folder per module: `module.json` (manifest) + `__init__.py` (operations) |
| `data/` | your chats and projects (`alias.sqlite3`), `settings.json`, chat workspaces (`workspaces/`), project folders (`projects/<id>/`), never committed |
| `data/vault/` | your second brain: Markdown notes (PARA folders), git-versioned, open it in Obsidian if you like |
| `logs/` | `bootstrap_*.log` (setup), `alias_latest.log` (app) and `worker_latest.log` (background worker), also shown on the **Logs** page |
| `scripts/` | `bootstrap.ps1` (environment), `install.ps1` / `uninstall.ps1` / `update.ps1`, `build_launcher.ps1` (`ALIAS.exe` from `launcher/`) |

## Develop

```powershell
.\tools\uv\uv.exe pip install --python .venv\Scripts\python.exe -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m alias check
```

Dependencies are pinned in `requirements.txt` (compiled from `requirements.in`). Changing that file makes the next launch re-sync packages automatically.

## Status

**M0 done:** installer, launcher, Chat with streaming, saved conversations, settings and typed model errors.

**M1 done:** ALIAS uses tools. The model calls operations from enabled modules (Files, Second Brain, and Python Runner, which is off until you turn it on in **Modules** because it runs AI-written code with your permissions). Every file a tool writes is hashed, checked for its type and shown as a download card. The **Library** page shows your vault: notes, saved memories and captured conversations, with search and editing.

**M2 done:** background work and a smarter memory.
- **Projects:** describe a goal, ALIAS drafts a plan, you edit and approve it, and a background worker runs the steps. Each step's files are checked before the next one starts. The worker keeps going if you close the browser, and resumes where it stopped if it crashes. Each project has its own chat and its own folder.
- **Search by meaning:** the second brain uses LM Studio's nomic embedding model next to keyword search, and prefers your curated notes over saved chat transcripts.
- **Map:** shows what ALIAS actually recorded: which notes a chat recalled or wrote, which files it produced, and which project they belong to. Double-click a node to open it.
- **Files:** every file ALIAS produced, searchable, with its project and checks.

ALIAS loads the chat model in LM Studio itself when it isn't loaded, so the embedding model can't push it out of memory.

**M3 done (harness):** safer, leaner, and measurable.
- **Safety:** ALIAS only answers requests from this PC. Tool results are treated as data: secrets are redacted and injection attempts flagged, and long results are cut with a pointer to the full text. Running code or using the internet asks you first in Chat; project steps may only use what you allowed when you approved the plan.
- **Models page:** your GPU and RAM, what is loaded, and which model does which job (chat, planner, coder, vision, embedding), with a memory check before anything loads.
- **Long chats:** a context meter, automatic compaction of older turns, and **Hand off** to continue in a fresh chat with a brief.
- **Skills:** procedures in Markdown, run with `/name` in Chat (`/grill`, `/spec`, `/research`, `/retro`, `/handoff`, `/compact`). Your own go in the vault under `_skills/`. ALIAS can propose new ones; they wait for your approval on the Modules page.
- **Projects v2:** the planner can ask you questions first (answer in the project chat). Steps have kinds (research, prototype, decision, build, or a step **for you**) and can wait for earlier steps. Steps for you wait until you press **Mark done**. Every step sees the *decisions so far*, and the Map shows which step waits for which.
- **Memory hygiene:** the profile note has a size cap, and a reply that claims it saved something without actually saving it gets a warning.
- **Evals:** `.\.venv\Scripts\python.exe -m alias eval evals\core.json` runs test prompts against your model in a throwaway sandbox and reports pass rates and speed. Results are kept in `data\evals\`.

**M4 done (standalone Windows app, 0.4.0):** a Start menu entry, `ALIAS.exe`, its own window (Qt WebEngine, no Edge/WebView2), a tray icon, one copy at a time, a startup screen, a Logs view, and install/uninstall/update scripts.

**M5 built (REA lane, 0.5.0):** reverse engineering of programs **you own or are authorized to inspect**, with REA 7.0.0.
- Set up once: `powershell -ExecutionPolicy Bypass -File scripts\install_rea_engines.ps1 -Rea -Ghidra -Jadx`. This installs `rea-agents@7.0.0` into `runtime\rea`, and Ghidra 12.2 and the JADX MCP JAR into `runtime\engines`, each download hash-checked. It needs Node.js and Java 21+.
- **Reverse engineering** in the sidebar shows whether REA and its engines are ready (with the fix when they aren't), your targets and your investigations.
- **+ Target:** a file or folder by path, Browse, or a running program (ALIAS takes its file on disk and never attaches to the process). You confirm that you own it or are authorized to inspect it. REA can read nothing else.
- **Investigate:** ask a question, optionally with one of REA's workflows. It becomes a project in its own worker lane, so it runs alongside your other projects. It starts with REA's inventory of the target, and ends in `REPORT.md`, where every finding cites saved Evidence (`ev_…`), or the report says BLOCKED and gives the fix.
- Static analysis only: nothing is launched, attached to or debugged.
- **Game ROMs and firmware.** `-Rea` also applies ALIAS's raw-ARM patch, so REA's Ghidra lane on Windows can open headerless ARM images such as GBA ROMs. For an REA already installed, run `install_rea_engines.ps1 -RawArm`. REA itself never verified this lane. ALIAS recognizes a GBA ROM and tells the model how to load it.
- **One analysis per investigation.** ALIAS keeps a live REA session, so Ghidra analyzes a target once and later commands reuse it. A 16 MB ROM takes about 10 minutes the first time, and the next questions answer in seconds. The session closes after 30 minutes unused, or when ALIAS quits.

A full model-driven investigation has run live (a 16 MB GBA ROM, Qwen4 on llama.cpp): 7 of 7 steps, and the report passed the evidence check.

**Rebuild something like it:** choose *Rebuild something like it* when you start an investigation and name the parts (for example "maps and wild encounters"). The investigation also writes `SPEC.md`: cited data layouts, the logic in plain words and real examples, never decompiled code. When it's done, **Build from this...** starts a project that sees only that spec. It writes the examples as tests, then the app (a Python desktop app or a web page), and it is done only when the tests pass and the app starts. Python runs only if you tick it for that project.

**Spec questions (0.6.0):** when a build needs something its spec doesn't say, it asks instead of guessing, and its step waits. The question shows on the project and in its chat. **Ask REA** answers it with a small investigation on the original program, which reuses the open analysis. The answer is added to the spec only when it passes the same evidence check, and then the build carries on. **Dismiss** lets the build go on with a marked placeholder. A build may ask at most 5 questions.

**Rebuild campaigns (0.6.0):** for a whole program, choose *Rebuild campaign* when you start an investigation.
- A survey maps the program's systems. You edit and approve the list (at most 12, each after what it needs) and choose whether to review each spec or run unattended.
- ALIAS then investigates and builds one system at a time into one engine of your own, written only from specs. Every test so far must keep passing after each system, so a system that breaks an earlier one stops the campaign there.
- The next system is investigated while the current one builds.
- A final step assembles a runnable app with made-up sample content (nothing from the original).
- A campaign carries on after a restart. You can pause it or skip a system on its page.

**Share a clean copy:** `powershell -ExecutionPolicy Bypass -File scripts\export_clean.ps1` makes `dist\ALIAS-<version>\` and a zip from the last commit: the code only, without your chats, notes, settings, logs or git history. The script checks the copy for your email and local paths before zipping. Add `-Repo <folder>` to also update a separate public git repo (its own history and identity) to match the copy.

**Any model can use tools.** Models that weren't trained for tool calling (LM Studio shows this) get ALIAS's tools in **JSON mode**. ALIAS describes the tools, and LM Studio forces each reply to be either a valid tool call or an answer. Switch it per model under **Models › Tool calls** (Auto, Native or JSON). Replies made this way say "JSON tool calls" in Chat.

**Big MoE models with llama.cpp (Qwen4-35B-A3B).** LM Studio stays the default. A model that needs finer placement than LM Studio offers can run on llama.cpp's `llama-server` next to it. For example, Qwen4's 14 GB n-gram table can stay on the SSD while the experts are split between GPU and RAM.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_llama_cpp.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_llama_server.ps1
```

- The first command is run once: it installs a pinned, hash-checked llama.cpp CUDA build into `runtime\llama.cpp`.
- The second starts the server. It uses the Qwen4 file LM Studio already downloaded. The script's header lists its options, and `-Stop` stops it.
- Or tick **Start it with ALIAS** for the engine under **Models › Other engines**. ALIAS then starts the server when it opens, or when a message needs it, and stops it when you quit ALIAS. A server you started yourself keeps running.
- On an RTX 5070 12 GB with 32 GB of RAM: about 46 tok/s, using about 11 GB of VRAM.
- In ALIAS, roles that don't name a model of their own follow the chat role's engine.
- The model's thinking is capped at 4096 tokens (`-ReasoningBudget`, or `-ReasoningBudget -1` for no cap), so a thinking loop can't use up the whole reply. On this engine ALIAS's temperature setting isn't used: the server applies the model's own recommended sampling.

## License

MIT. See [LICENSE](LICENSE). Third-party credits are in [alias/skills/README.md](alias/skills/README.md).
