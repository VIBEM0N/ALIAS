"""HTTP API and web UI host (FastAPI).

The UI is static files in ``alias/web``. Chat replies stream over Server-Sent
Events from the agent. Project work happens in the worker process; the server
only changes project state and reports progress. Downloads are served only for
registered artifacts.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Iterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from alias import __version__, attachments
from alias.artifacts import PathError
from alias.cleanup import Cleanup, CleanupError
from alias.config import (EngineConfig, LlamaModel, ModuleConfig, RoleConfig, Settings, load_settings, logs_dir,
                          save_settings)
from alias.llama_models import check_models, defaults_for, lmstudio_folder, qwen4_preset, scan
from alias.core import build_core
from alias.db import Store
from alias.graph import MapBuilder
from alias.llm import ModelClient, ModelError
from alias.monitor import Monitor
from alias.campaigns import CampaignError
from alias.projects import ProjectError
from alias.rea import Rea, ReaError, running_programs
from alias.runtime import ROLES, Runtime
from alias.skills import BUILTIN_COMMANDS
from alias.voice import MAX_WAV_BYTES, Voice, VoiceError
from alias.worker import status as worker_status

log = logging.getLogger("alias.server")
WEB_DIR = Path(__file__).parent / "web"
PREVIEW_TEXT_LIMIT = 400_000
LOG_NAME = re.compile(r"[\w.\-]{1,120}\.log")


class NewMessage(BaseModel):
    text: str = Field(min_length=1, max_length=200_000)
    reasoning: str = Field(default="", pattern="^(|auto|none|low|medium|high)$")   # the picker under the chat box
    attachments: list[str] = Field(default_factory=list, max_length=200)          # paths from /attachments uploads


class ApproveBody(BaseModel):
    allowed_tools: list[str] | None = None


class ApprovalDecision(BaseModel):
    decision: str = Field(pattern="^(once|always|deny)$")


class NewConversation(BaseModel):
    title: str | None = None


class RenameBody(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class SpeakBody(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)
    voice: str | None = Field(default=None, max_length=120)      # None: Settings > Voice
    rate: int | None = Field(default=None, ge=-10, le=10)


class ModuleUpdate(BaseModel):
    enabled: bool | None = None
    settings: dict[str, Any] | None = None


class NoteWrite(BaseModel):
    path: str
    content: str = Field(max_length=2_000_000)


class RememberBody(BaseModel):
    text: str = Field(min_length=1)
    title: str | None = None
    folder: str = "00_Inbox"


class NewProject(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    goal: str = Field(min_length=1, max_length=20_000)


class NewTarget(BaseModel):
    path: str = Field(min_length=3, max_length=2000)
    statement: str = Field(min_length=1, max_length=500)        # "I own this program or am authorized to inspect it."
    source: str = Field(default="path", pattern="^(path|browse|process)$")


class NewInvestigation(BaseModel):
    target_id: str = Field(min_length=3, max_length=60)
    question: str = Field(min_length=3, max_length=10_000)
    name: str = Field(default="", max_length=120)
    workflow: str = Field(default="", max_length=80)            # an REA guided workflow id, or "" for none
    purpose: str = Field(default="understand", pattern="^(understand|rebuild)$")
    systems: str = Field(default="", max_length=500)             # the parts to rebuild (purpose 'rebuild')


class BuildBody(BaseModel):
    what: str = Field(min_length=3, max_length=2000)
    app_type: str = Field(default="python_tk", pattern="^(python_tk|html)$")
    systems: str = Field(default="", max_length=500)


class NewCampaign(BaseModel):
    target_id: str
    goal: str = Field(min_length=5, max_length=1000)
    name: str = Field(default="", max_length=100)
    leave_out: str = Field(default="", max_length=500)


class CampaignSystem(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    scope: str = Field(default="", max_length=300)
    depends_on: list[str] = Field(default_factory=list, max_length=12)
    size: str = Field(default="medium", pattern="^(small|medium|large)$")


class CampaignSystemsBody(BaseModel):
    systems: list[CampaignSystem] = Field(max_length=40)


class CampaignApprove(BaseModel):
    mode: str = Field(default="review", pattern="^(review|unattended)$")
    allowed_tools: list[str] = Field(default_factory=lambda: ["rea_run"], max_length=4)


class SkipBody(BaseModel):
    cascade: bool = False


class PlanStep(BaseModel):
    title: str
    instructions: str
    outputs: list[str] = Field(default_factory=list)
    kind: str = "build"
    blocked_by: list[int] = Field(default_factory=list)      # step numbers (1-based) in the resulting plan


class AnswerBody(BaseModel):
    text: str = Field(default="", max_length=20_000)     # empty: plan without answers


class TaskDoneBody(BaseModel):
    note: str = Field(default="", max_length=20_000)


class PlanBody(BaseModel):
    steps: list[PlanStep] = Field(min_length=1, max_length=16)


class RolesBody(BaseModel):
    roles: dict[str, RoleConfig]
    force: bool = False                 # save even if the memory check says it won't fit


class EnginesBody(BaseModel):
    engines: dict[str, EngineConfig]


class LlamaModelsBody(BaseModel):
    models: dict[str, LlamaModel]


class LlamaAddBody(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    label: str = Field(default="", max_length=120)


class ToolCallsBody(BaseModel):
    model: str = Field(min_length=1, max_length=300)
    mode: str = Field(pattern="^(auto|native|json)$")


class RoleRef(BaseModel):
    role: str


class InstanceRef(BaseModel):
    identifier: str = Field(min_length=1, max_length=300)


def create_app(
    store: Store,
    data_root: Path,
    get_settings: Callable[[], Settings] = load_settings,
    put_settings: Callable[[Settings], Settings] = save_settings,
    client_factory: Callable[[str], ModelClient] = ModelClient,
    git_exe: str | None = "auto",
    extra_hosts: tuple[str, ...] = (),
    runtime: Runtime | None = None,
    app_controller: Any = None,
    logs_root: Path | None = None,
    rea: Rea | None = None,
    trash: Callable[[Path], bool] | None = None,      # tests: don't fill the real Recycle Bin
    voice: Voice | None = None,                       # tests: a Voice with a fake PowerShell runner
) -> FastAPI:
    app = FastAPI(title="ALIAS", version=__version__)
    allowed_hosts = LOOPBACK_HOSTS | set(extra_hosts)
    core = build_core(store, data_root, get_settings, client_factory, git_exe, runtime, rea)
    rea = core.rea
    artifacts, brain, registry, agent, projects = core.artifacts, core.brain, core.registry, core.agent, core.projects
    runtime = core.runtime
    app.state.core = core
    cleanup = Cleanup(store, data_root, brain, trash=trash) if trash else Cleanup(store, data_root, brain)
    app.state.cleanup = cleanup
    voice = voice or Voice(tmp_dir=Path(data_root) / "tmp")
    app.state.voice = voice

    def project_call(fn, *args):
        try:
            return fn(*args)
        except KeyError as exc:
            raise HTTPException(404, "project not found") from exc
        except CleanupError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ProjectError, PathError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    campaigns = core.campaigns

    def campaign_call(fn, *args):
        try:
            return fn(*args)
        except KeyError as exc:
            raise HTTPException(404, "campaign not found") from exc
        except (CampaignError, ProjectError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    # ------------------------------------------------------------ rebuild campaigns (SPEC §6i)
    @app.get("/api/campaigns")
    def list_campaigns() -> list[dict[str, Any]]:
        return campaigns.list()

    @app.post("/api/campaigns")
    def new_campaign(body: NewCampaign) -> dict[str, Any]:
        return campaign_call(campaigns.create, body.name, body.goal, body.target_id, body.leave_out)

    @app.get("/api/campaigns/{cid}")
    def get_campaign(cid: str) -> dict[str, Any]:
        c = campaigns.get(cid)
        if not c:
            raise HTTPException(404, "campaign not found")
        c["worker"] = worker_status(store)
        return c

    @app.put("/api/campaigns/{cid}/systems")
    def set_campaign_systems(cid: str, body: CampaignSystemsBody) -> dict[str, Any]:
        return campaign_call(campaigns.set_systems, cid, [s.model_dump() for s in body.systems])

    @app.post("/api/campaigns/{cid}/approve")
    def approve_campaign(cid: str, body: CampaignApprove) -> dict[str, Any]:
        return campaign_call(campaigns.approve, cid, body.mode, body.allowed_tools)

    @app.post("/api/campaigns/{cid}/{action}")
    def campaign_action(cid: str, action: str) -> dict[str, Any]:
        fn = {"pause": campaigns.pause, "resume": campaigns.resume, "cancel": campaigns.cancel}.get(action)
        if not fn:
            raise HTTPException(404, "unknown action")
        return campaign_call(fn, cid)

    @app.post("/api/campaigns/{cid}/systems/{idx}/approve-spec")
    def approve_campaign_spec(cid: str, idx: int) -> dict[str, Any]:
        return campaign_call(campaigns.approve_spec, cid, idx)

    @app.post("/api/campaigns/{cid}/systems/{idx}/skip")
    def skip_campaign_system(cid: str, idx: int, body: SkipBody) -> dict[str, Any]:
        return campaign_call(campaigns.skip, cid, idx, body.cascade)

    def conversation_call(fn, *args):
        try:
            return fn(*args)
        except KeyError as exc:
            raise HTTPException(404, "conversation not found") from exc
        except CleanupError as exc:
            raise HTTPException(409, str(exc)) from exc

    # -- health & status --------------------------------------------------
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "app": "alias", "version": __version__, "schema": store.schema_version}

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        settings = get_settings()
        # The chat role's model and server: LM Studio, or another engine the chat role points at.
        router = False
        try:
            target = runtime.resolve("chat", settings)
            model, url, engine, router = target.model_key, target.base_url, target.engine, target.router
        except ModelError:
            model, url, engine = settings.model, settings.lm_url, "lmstudio"
        client = client_factory(url)
        try:
            model_health = client.health()
        finally:
            client.close()
        loaded = model_health.get("loaded") if engine == "lmstudio" else None   # other engines: up = loaded
        model_state = None
        if router and model_health.get("ok"):          # the router knows every model; is this one in memory?
            r = runtime.engines.router(engine)
            try:
                model_state = (r.models().get(model) or {}).get("status")
            except ModelError:
                pass
            finally:
                r.close()
            loaded = [model] if model_state == "loaded" else []
        cfg = settings.engines.get(engine)
        return {
            "version": __version__,
            "lm_url": settings.lm_url,
            "model": model,
            "engine": engine,
            "engine_label": (cfg.label or engine) if cfg else "LM Studio",
            "engine_autostart": bool(cfg and cfg.autostart),
            "engine_state": runtime.engines.state(engine) if cfg else None,   # starting | ready | failed
            "model_available": model in model_health["models"],
            "model_loaded": (model in loaded) if loaded is not None else None,
            "model_state": model_state,                 # llama.cpp router: loaded | loading | unloaded
            "engine_router": router,
            "router_models": sorted(settings.llama_models) if router else [],   # the top bar's choices
            "lmstudio": model_health,
            "active_modules": registry.active_modules(),
            "worker": worker_status(store),
            "search": brain.embedding_status(),
        }

    # -- the app window and logs (alias.app, SPEC §6f) ---------------------------
    logs_folder = logs_root or logs_dir()

    @app.get("/api/app")
    def app_info() -> dict[str, Any]:
        return {"mode": getattr(app_controller, "mode", "server"), "version": __version__, "pid": os.getpid(),
                "logs_dir": str(logs_folder)}

    @app.post("/api/app/{action}")
    def app_action(action: str) -> dict[str, Any]:
        if action not in ("focus", "hide", "quit"):
            raise HTTPException(404, "unknown action")
        if app_controller is None or not hasattr(app_controller, action):
            raise HTTPException(409, "ALIAS isn't running as an app here")
        getattr(app_controller, action)()
        return {"ok": True, "action": action}

    @app.get("/api/logs")
    def list_logs() -> list[dict[str, Any]]:
        files = [p for p in logs_folder.glob("*.log") if p.is_file()]
        first = {"alias_latest.log": 0, "worker_latest.log": 1}
        files.sort(key=lambda p: (first.get(p.name, 2), -p.stat().st_mtime))
        return [{"name": p.name, "size": p.stat().st_size, "modified": p.stat().st_mtime} for p in files[:60]]

    @app.get("/api/logs/{name}")
    def read_log(name: str, lines: int = 400) -> dict[str, Any]:
        if not LOG_NAME.fullmatch(name) or not (logs_folder / name).is_file():
            raise HTTPException(404, "no such log")
        path = logs_folder / name
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - 512_000))
            text = f.read().decode("utf-8", errors="replace")
        tail = text.splitlines()[-max(1, min(lines, 5000)):]
        return {"name": name, "size": size, "lines": tail}

    @app.post("/api/logs/open")
    def open_logs_folder() -> dict[str, Any]:
        if os.name != "nt":
            raise HTTPException(409, "only on Windows")
        os.startfile(str(logs_folder))          # noqa: S606 - a local folder of ALIAS's own
        return {"ok": True}

    # -- settings ---------------------------------------------------------
    @app.get("/api/settings")
    def read_settings() -> dict[str, Any]:
        return get_settings().model_dump()

    @app.put("/api/settings")
    def write_settings(body: Settings) -> dict[str, Any]:
        current = get_settings()
        body.modules = current.modules          # modules are changed via /api/modules only
        body.roles, body.engines = current.roles, current.engines   # ... and roles via /api/runtime (memory check)
        body.llama_models = current.llama_models                      # ... and llama.cpp models via /api/runtime/llama
        body.tool_calls = current.tool_calls                          # ... and tool-call modes via /api/runtime/tool-calls
        return put_settings(body).model_dump()

    # -- voice: read aloud and dictation (alias.voice) -------------------------
    @app.get("/api/voice")
    def voice_info(refresh: bool = False) -> dict[str, Any]:
        return {**voice.info(refresh), "settings": get_settings().voice.model_dump()}

    @app.post("/api/voice/speak")
    def voice_speak(body: SpeakBody) -> Response:
        cfg = get_settings().voice
        try:
            wav = voice.speak(body.text, body.voice if body.voice is not None else cfg.voice,
                              body.rate if body.rate is not None else cfg.rate)
        except VoiceError as exc:
            raise HTTPException(422, str(exc)) from exc
        return Response(wav, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @app.post("/api/voice/transcribe")
    async def voice_transcribe(request: Request) -> dict[str, Any]:
        """The page's recording as a WAV body; returns the words."""
        wav = bytearray()
        async for chunk in request.stream():
            wav += chunk
            if len(wav) > MAX_WAV_BYTES:
                raise HTTPException(413, "That recording is too long.")
        try:
            text = await run_in_threadpool(voice.transcribe, bytes(wav), get_settings().voice.culture)
        except VoiceError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"text": text}

    # -- hardware & model roles (alias.runtime) -------------------------------
    def runtime_call(fn, *args):
        try:
            return fn(*args)
        except ModelError as exc:
            raise HTTPException(422, exc.as_dict()) from exc

    @app.get("/api/hardware")
    def hardware(fresh: bool = False) -> dict[str, Any]:
        return runtime.hardware.profile(fresh=fresh)

    monitor = Monitor(get_settings, runtime.hardware, is_local=is_local_url)

    @app.get("/api/monitor")
    def live_monitor() -> dict[str, Any]:
        """The monitor widget: CPU, RAM and GPU, the model's live tokens (llama.cpp), and what is running."""
        snap = dict(monitor.snapshot())
        lanes = worker_status(store).get("lanes", {})
        running = store.rows("SELECT id, name, status, lane, conversation_id FROM projects WHERE status IN ('planning','running') "
                             "AND archived_at IS NULL ORDER BY updated_at DESC")
        for p in running:
            step = store.rows("SELECT idx, title, started_at FROM project_steps WHERE project_id=? AND status='running' "
                              "ORDER BY idx LIMIT 1", (p["id"],))
            p["step"] = step[0] if step else None
        snap["lanes"] = {k: {"state": v.get("state"), "alive": v.get("alive")} for k, v in lanes.items()}
        snap["running"] = running
        return snap

    @app.get("/api/runtime")
    def runtime_state() -> dict[str, Any]:
        settings = get_settings()
        available = [{"key": m.get("key"), "type": m.get("type"), "name": m.get("display_name") or m.get("key"),
                      "size_gib": round((m.get("size_bytes") or 0) / 1024 ** 3, 2),
                      "max_context_length": m.get("max_context_length"),
                      "vision": bool((m.get("capabilities") or {}).get("vision")),
                      "tools": bool((m.get("capabilities") or {}).get("trained_for_tool_use")),
                      "tool_calls": settings.tool_calls.get(m.get("key"), "auto")}
                     for m in runtime.available()]
        for m in available:
            if m["type"] != "embedding":       # what "auto" means for this model right now
                probe = runtime.resolve("chat", settings.model_copy(update={"model": m["key"], "roles": {}}))
                m["tool_mode"], m["tool_mode_why"] = runtime.tool_mode(probe, settings)
        return {"roles": runtime.roles(), "instances": runtime.instances(), "available": available,
                "engines": {k: {**v.model_dump(), "local": is_local_url(v.base_url), "state": runtime.engines.state(k)}
                            for k, v in settings.engines.items()},
                "lms": runtime.lms_exe() is not None, "hardware": runtime.hardware.profile()}

    @app.put("/api/runtime/roles")
    def put_roles(body: RolesBody) -> dict[str, Any]:
        unknown = sorted(set(body.roles) - set(ROLES))
        if unknown:
            raise HTTPException(422, f"unknown roles: {', '.join(unknown)}")
        settings = get_settings()
        candidate = settings.model_copy(update={"roles": body.roles})
        # The memory check runs lms and nvidia-smi (seconds); "save anyway" (and the top-bar model picker) skips it.
        report = ({"ok": True, "checked": False, "reason": "Saved without a memory check."} if body.force
                  else runtime_call(runtime.budget, candidate))
        if not report["ok"] and not body.force:
            raise HTTPException(422, {"code": "runtime.over_budget", "message": report.get("reason", ""),
                                      "hint": report.get("suggestion", ""), "budget": report})
        settings.roles = body.roles
        put_settings(settings)
        return {"roles": runtime.roles(), "budget": report}

    @app.put("/api/runtime/tool-calls")
    def put_tool_calls(body: ToolCallsBody) -> dict[str, Any]:
        """How one model calls tools: auto, native (OpenAI tools) or json (alias/toolproto.py)."""
        settings = get_settings()
        modes = dict(settings.tool_calls)
        if body.mode == "auto":
            modes.pop(body.model, None)
        else:
            modes[body.model] = body.mode
        settings.tool_calls = modes
        put_settings(settings)
        return {"model": body.model, "mode": body.mode}

    @app.put("/api/runtime/engines")
    def put_engines(body: EnginesBody) -> dict[str, Any]:
        settings = get_settings()
        orphans = sorted(r for r, cfg in settings.roles.items()
                         if cfg.engine != "lmstudio" and cfg.engine not in body.engines)
        if orphans:
            raise HTTPException(422, f"roles still use a removed engine: {', '.join(orphans)}")
        if "lmstudio" in body.engines:
            raise HTTPException(422, "'lmstudio' is the built-in engine; pick another id")
        bad = [k for k in body.engines if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", k)]
        if bad:
            raise HTTPException(422, f"engine ids use lowercase letters, digits, - and _: {', '.join(bad)}")
        before = settings.engines
        settings.engines = body.engines
        put_settings(settings)
        runtime.engines.sync_presets(settings)
        # A running server keeps how it was started: say which ones need a restart (Models page button).
        changed = {k for k, v in body.engines.items() if k in before
                   and (v.router, v.models_max, v.start_args, v.base_url) !=
                       (before[k].router, before[k].models_max, before[k].start_args, before[k].base_url)}
        return {k: {**v.model_dump(), "local": is_local_url(v.base_url),
                    "restart_needed": k in changed and runtime.engines.healthy(before[k])}
                for k, v in settings.engines.items()}

    @app.get("/api/runtime/budget")
    def budget() -> dict[str, Any]:
        return runtime_call(runtime.budget, get_settings())

    @app.post("/api/runtime/estimate")
    def estimate(body: RoleRef) -> dict[str, Any]:
        if body.role not in ROLES:
            raise HTTPException(404, "unknown role")
        target = runtime_call(runtime.resolve, body.role)
        if not target.managed:
            raise HTTPException(422, "that role uses another engine, which manages its own memory")
        cfg = runtime.effective(target)
        return {"role": body.role, "instance": target.request_model, "context_length": cfg.context_length or None,
                **runtime_call(runtime.estimate, target.model_key, cfg)}

    @app.post("/api/runtime/load")
    def load_role(body: RoleRef) -> dict[str, Any]:
        if body.role not in ROLES:
            raise HTTPException(404, "unknown role")
        target = runtime_call(runtime.resolve, body.role)
        return {"role": body.role, "model": runtime_call(runtime.ensure, target), "instances": runtime.instances()}

    @app.post("/api/runtime/unload")
    def unload_instance(body: InstanceRef) -> dict[str, Any]:
        runtime_call(runtime.unload, body.identifier)
        return {"instances": runtime.instances()}

    # -- llama.cpp models: one router engine loads and unloads them (alias/llama_models.py) ---------
    def router_engine(settings: Settings) -> str:
        routers = [k for k, e in settings.engines.items() if e.router]
        if not routers:
            raise HTTPException(422, "No llama.cpp engine runs in model-switching (router) mode. Turn it on under Other engines.")
        chat = settings.roles.get("chat")
        return chat.engine if chat and chat.engine in routers else routers[0]

    def save_llama_models(models: dict[str, LlamaModel]) -> dict[str, Any]:
        settings = get_settings()
        problems = check_models(models, settings)
        if problems:
            raise HTTPException(422, "Not saved: " + "; ".join(problems))
        settings.llama_models = models
        put_settings(settings)
        runtime.engines.sync_presets(settings)          # a running router re-reads them; no restart
        return runtime.llama_state()

    @app.get("/api/runtime/llama")
    def llama_state() -> dict[str, Any]:
        return runtime.llama_state()

    @app.post("/api/runtime/llama/enable/{engine_id}")
    def enable_router(engine_id: str) -> dict[str, Any]:
        """Switch a llama.cpp engine to router mode. The model its roles use now (Qwen4 from the start
        script's defaults) becomes the first llama.cpp model, with the same options."""
        settings = get_settings()
        cfg = settings.engines.get(engine_id)
        if cfg is None:
            raise HTTPException(404, "unknown engine")
        models = dict(settings.llama_models)
        for role_cfg in settings.roles.values():
            if role_cfg.engine != engine_id or not role_cfg.model or role_cfg.model in models:
                continue
            folder = lmstudio_folder()
            qwen4 = folder / "lmstudio-community" / "Qwen4-35B-A3B-GGUF" / "Qwen4-35B-A3B-Q4_K_M.gguf" if folder else None
            if not cfg.start_args and qwen4 and qwen4.is_file() and role_cfg.model == "qwen4-35b-a3b":
                models[role_cfg.model] = qwen4_preset(qwen4)
            else:
                raise HTTPException(422, f"Add the model '{role_cfg.model}' (used by the {role_cfg.engine} roles) to the "
                                         "llama.cpp models first, or point those roles at another model.")
        was_up = runtime.engines.healthy(cfg)
        settings.llama_models = models
        settings.engines = {**settings.engines, engine_id: cfg.model_copy(update={"router": True})}
        put_settings(settings)
        runtime.engines.sync_presets(settings)
        return {**runtime.llama_state(), "restart_needed": was_up and not cfg.router}

    @app.get("/api/runtime/llama/library")
    def llama_library() -> dict[str, Any]:
        folder = lmstudio_folder()
        added = {os.path.normcase(m.path): k for k, m in get_settings().llama_models.items()}
        files = [{**f, "added_as": added.get(os.path.normcase(f["path"]))} for f in scan(folder)]
        return {"folder": str(folder) if folder else None, "files": files}

    @app.put("/api/runtime/llama/models")
    def put_llama_models(body: LlamaModelsBody) -> dict[str, Any]:
        return save_llama_models(body.models)

    @app.post("/api/runtime/llama/add")
    def add_llama_model(body: LlamaAddBody) -> dict[str, Any]:
        path = Path(body.path)
        if path.suffix.lower() != ".gguf" or not path.is_file():
            raise HTTPException(422, f"Not a .gguf model file: {body.path}")
        models = dict(get_settings().llama_models)
        if any(os.path.normcase(m.path) == os.path.normcase(str(path)) for m in models.values()):
            raise HTTPException(422, "That file is already one of the llama.cpp models.")
        model_id = body.id
        if model_id in models:
            raise HTTPException(422, f"There already is a model named '{model_id}'.")
        hw = runtime.hardware.profile()
        models[model_id] = defaults_for(path, hw.get("vram_total_gib") or 0).model_copy(update={"label": body.label})
        return save_llama_models(models)

    @app.post("/api/runtime/llama/{model_id}/{action}")
    def llama_action(model_id: str, action: str) -> dict[str, Any]:
        if action not in ("load", "unload"):
            raise HTTPException(404, "unknown action")
        settings = get_settings()
        if model_id not in settings.llama_models:
            raise HTTPException(404, f"'{model_id}' isn't one of the llama.cpp models")
        engine_id = router_engine(settings)
        if action == "load":
            runtime_call(runtime.engines.ensure_running, engine_id)   # start the router if it is down
            runtime.llama_load_background(engine_id, model_id)        # waits out a busy model; errors show per model
            return runtime.llama_state()
        if not runtime.engines.healthy(settings.engines[engine_id]):
            return runtime.llama_state()                              # not running: nothing is loaded
        router = runtime.engines.router(engine_id)
        try:
            runtime_call(router.unload, model_id)
        finally:
            router.close()
        return runtime.llama_state()

    @app.post("/api/runtime/engines/{engine_id}/{action}")
    def engine_action(engine_id: str, action: str) -> dict[str, Any]:
        """Stop, start or restart another engine without restarting ALIAS."""
        if action not in ("stop", "start", "restart"):
            raise HTTPException(404, "unknown action")
        settings = get_settings()
        cfg = settings.engines.get(engine_id)
        if cfg is None:
            raise HTTPException(404, "unknown engine")
        if action in ("stop", "restart"):
            ok, detail = runtime_call(runtime.engines.stop, engine_id)
            if not ok:
                raise HTTPException(422, f"Could not stop {cfg.label or engine_id}: {detail}")
        if action in ("start", "restart"):
            if not cfg.autostart:
                raise HTTPException(422, f"{cfg.label or engine_id} isn't set to start with ALIAS; start it yourself.")
            runtime.engines.start_background(engine_id)
        return {"engine": engine_id, "state": runtime.engines.state(engine_id)}

    # -- modules ------------------------------------------------------------
    @app.get("/api/modules")
    def modules() -> list[dict[str, Any]]:
        return registry.describe()

    @app.put("/api/modules/{mid}")
    def update_module(mid: str, body: ModuleUpdate) -> dict[str, Any]:
        if mid not in registry.manifests:
            raise HTTPException(404, "unknown module")
        settings = get_settings()
        cfg = settings.modules.get(mid) or ModuleConfig()
        if body.enabled is not None:
            cfg.enabled = body.enabled
        if body.settings is not None:
            allowed = registry.manifests[mid].settings
            unknown = set(body.settings) - set(allowed)
            if unknown:
                raise HTTPException(422, f"unknown settings: {', '.join(sorted(unknown))}")
            cfg.settings.update(body.settings)
        settings.modules[mid] = cfg
        put_settings(settings)
        return next(m for m in registry.describe() if m["id"] == mid)

    # -- conversations ------------------------------------------------------
    @app.get("/api/conversations")
    def conversations(archived: bool = False) -> list[dict[str, Any]]:
        return store.list_conversations(limit=500 if archived else 100, archived=archived)

    # -- attachments: the + button under the chat box (alias.attachments) ----------
    def _chat_workspace(cid: str) -> Path:
        conv = store.get_conversation(cid)
        if not conv:
            raise HTTPException(404, "conversation not found")
        return artifacts.workspace(cid, conv.get("project_id"))

    @app.post("/api/conversations/{cid}/attachments/folder")
    def attach_folder(cid: str, name: str) -> dict[str, Any]:
        """Reserve a folder for an uploaded folder's files (a free name: 'src', 'src (2)', ...)."""
        try:
            return {"path": attachments.new_folder(_chat_workspace(cid), name)}
        except PathError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/conversations/{cid}/attachments")
    async def attach_file(cid: str, request: Request, name: str, folder: str = "") -> dict[str, Any]:
        """One file's bytes as the request body. ``folder``: a path from /attachments/folder, ``name`` may
        then hold subfolders (the file's path inside the uploaded folder)."""
        workspace = _chat_workspace(cid)
        try:
            target = attachments.target(workspace, name, folder)
        except PathError as exc:
            raise HTTPException(422, str(exc)) from exc
        size = 0
        try:
            with open(target, "wb") as fh:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > attachments.MAX_FILE:
                        raise HTTPException(413, f"'{name}' is larger than {attachments.MAX_FILE // 1048576} MB.")
                    fh.write(chunk)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return attachments.describe(workspace, [target.relative_to(workspace).as_posix()])[0]

    @app.delete("/api/conversations/{cid}/attachments")
    def remove_attachment(cid: str, path: str) -> dict[str, Any]:
        """Take back an attachment that wasn't sent yet."""
        try:
            removed = attachments.remove(_chat_workspace(cid), path)
        except PathError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"path": path, "removed": removed}

    @app.get("/api/conversations/{cid}/info")
    def conversation_info(cid: str) -> dict[str, Any]:
        """What deleting this chat would remove (for the confirmation dialog)."""
        return conversation_call(cleanup.conversation_info, cid)

    @app.post("/api/conversations/{cid}/rename")
    def rename_conversation(cid: str, body: RenameBody) -> dict[str, Any]:
        if not store.get_conversation(cid):
            raise HTTPException(404, "conversation not found")
        store.rename_conversation(cid, body.title.strip())
        return store.get_conversation(cid)

    @app.post("/api/conversations/{cid}/archive")
    def archive_conversation(cid: str) -> dict[str, Any]:
        return conversation_call(cleanup.archive_conversation, cid, True)

    @app.post("/api/conversations/{cid}/unarchive")
    def unarchive_conversation(cid: str) -> dict[str, Any]:
        return conversation_call(cleanup.archive_conversation, cid, False)

    @app.delete("/api/conversations/{cid}")
    def delete_conversation(cid: str) -> dict[str, Any]:
        return conversation_call(cleanup.delete_conversation, cid)

    @app.post("/api/conversations")
    def new_conversation(body: NewConversation | None = None) -> dict[str, Any]:
        return store.create_conversation(title=(body.title if body and body.title else "New chat"))

    @app.get("/api/conversations/{cid}")
    def conversation(cid: str) -> dict[str, Any]:
        conv = store.get_conversation(cid)
        if not conv:
            raise HTTPException(404, "conversation not found")
        return {"conversation": conv, "messages": store.list_messages(cid)}

    @app.get("/api/conversations/{cid}/artifacts")
    def conversation_artifacts(cid: str) -> list[dict[str, Any]]:
        if not store.get_conversation(cid):
            raise HTTPException(404, "conversation not found")
        return artifacts.list_for(cid)

    @app.post("/api/conversations/{cid}/messages")
    def send_message(cid: str, body: NewMessage) -> StreamingResponse:
        conv = store.get_conversation(cid)
        if not conv:
            raise HTTPException(404, "conversation not found")
        if conv["title"] == "New chat":
            store.rename_conversation(cid, _title_from(body.text))
        if conv.get("archived_at"):                     # writing in an archived chat brings it back
            cleanup.archive_conversation(cid, False)
        workspace = artifacts.workspace(cid, conv.get("project_id"))
        try:
            files = attachments.describe(workspace, body.attachments)
        except (PathError, FileNotFoundError) as exc:
            raise HTTPException(422, str(exc)) from exc
        events = agent.run(cid, body.text, reasoning=body.reasoning, attachments=files)
        if conv.get("project_id"):
            p = projects.get(conv["project_id"])
            if p and p["status"] == "clarifying":         # the planner asked questions: this is the answer
                events = projects.answer_in_chat(p["id"], body.text)
        return StreamingResponse(_sse_stream(events), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # -- context meter, compaction, hand-off (alias.context) -----------------
    @app.get("/api/conversations/{cid}/context")
    def conversation_context(cid: str) -> dict[str, Any]:
        if not store.get_conversation(cid):
            raise HTTPException(404, "conversation not found")
        return agent.context_meter(cid)

    @app.post("/api/conversations/{cid}/compact")
    def compact_conversation(cid: str) -> dict[str, Any]:
        if not store.get_conversation(cid):
            raise HTTPException(404, "conversation not found")
        _, fixed = agent.fixed_tokens(cid)
        try:
            done = agent.context.compact(cid, get_settings(), fixed, force=True)
        except ModelError as exc:
            raise HTTPException(422, exc.as_dict()) from exc
        return {"compacted": done, "context": agent.context_meter(cid)}

    @app.post("/api/conversations/{cid}/handoff")
    def handoff_conversation(cid: str) -> dict[str, Any]:
        try:
            return agent.handoff(cid)
        except KeyError as exc:
            raise HTTPException(404, "conversation not found") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ModelError as exc:
            raise HTTPException(422, exc.as_dict()) from exc

    # -- skills (alias.skills) ------------------------------------------------
    skills = core.registry.services.skills

    @app.get("/api/skills")
    def list_skills() -> dict[str, Any]:
        return {"skills": skills.describe(), "commands": BUILTIN_COMMANDS, "errors": skills.errors,
                "enabled": registry.is_enabled("skills")}

    @app.post("/api/skills/{name}/{action}")
    def skill_action(name: str, action: str) -> dict[str, Any]:
        try:
            if action == "approve":
                return skills.approve(name).as_dict()
            if action == "reject":
                skills.reject(name)
                return {"name": name, "rejected": True}
        except KeyError as exc:
            raise HTTPException(404, "no proposed skill with that name") from exc
        raise HTTPException(404, "unknown action")

    # -- approvals (risky operations in Chat; see alias.approvals) -----------
    @app.get("/api/approvals")
    def pending_approvals(conversation_id: str | None = None) -> list[dict[str, Any]]:
        return agent.broker.pending(conversation_id)

    @app.post("/api/approvals/{rid}")
    def decide_approval(rid: str, body: ApprovalDecision) -> dict[str, Any]:
        try:
            item = agent.broker.resolve(rid, body.decision)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not item:
            raise HTTPException(404, "no pending approval with that id (it may have timed out)")
        if body.decision == "always":
            settings = get_settings()
            if item["name"] not in settings.always_allow:
                settings.always_allow.append(item["name"])
                put_settings(settings)
        return {"id": rid, "decision": body.decision, "name": item["name"]}

    @app.get("/api/jobs/{jid}")
    def job(jid: str) -> dict[str, Any]:
        j = store.get_job(jid)
        if not j:
            raise HTTPException(404, "job not found")
        j["events"] = store.list_events(jid)
        return j

    # -- projects -----------------------------------------------------------
    @app.get("/api/projects")
    def list_projects(archived: bool = False) -> list[dict[str, Any]]:
        return projects.list(archived=archived)

    @app.delete("/api/projects/{pid}")
    def delete_project(pid: str) -> dict[str, Any]:
        return project_call(cleanup.delete_project, pid)

    @app.post("/api/projects")
    def create_project(body: NewProject) -> dict[str, Any]:
        return projects.create(body.name.strip(), body.goal.strip())

    @app.get("/api/projects/{pid}")
    def get_project(pid: str) -> dict[str, Any]:
        p = projects.get(pid)
        if not p:
            raise HTTPException(404, "project not found")
        current = next((s for s in p["steps"] if s["status"] == "running"), None)
        p["live_events"] = store.list_events(current["job_id"], tail=12) if current and current["job_id"] else []
        p["files"] = artifacts.list_for(p["conversation_id"]) if p["conversation_id"] else []
        p["worker"] = worker_status(store)
        p["spec"] = projects.spec_status(p)                       # rebuild hand-off (SPEC §6h)
        p["gaps"] = projects.gaps(pid)                            # spec questions (SPEC §6h.4)
        p["builds"] = store.rows("SELECT id, name, status FROM projects WHERE source_project_id=? AND purpose='build' "
                                 "AND archived_at IS NULL "
                                 "ORDER BY created_at", (pid,))
        source = projects.get(p["source_project_id"]) if p.get("source_project_id") else None
        p["source"] = {"id": source["id"], "name": source["name"]} if source else None
        return p

    @app.post("/api/projects/{pid}/build")
    def build_from(pid: str, body: BuildBody) -> dict[str, Any]:
        return project_call(projects.build_from, pid, body.what, body.app_type, body.systems)

    @app.post("/api/projects/{pid}/gaps/{n}/ask")
    def ask_gap(pid: str, n: int) -> dict[str, Any]:
        """'Ask REA' about a build's spec question: a small investigation on the original target (SPEC §6h.4)."""
        project_call(projects.ask_gap, pid, n)
        return get_project(pid)

    @app.post("/api/projects/{pid}/gaps/{n}/dismiss")
    def dismiss_gap(pid: str, n: int) -> dict[str, Any]:
        project_call(projects.dismiss_gap, pid, n)
        return get_project(pid)

    @app.get("/api/projects/{pid}/risky-operations")
    def project_risky_operations(pid: str) -> list[dict[str, str]]:
        """The approval checklist for one project (a build project offers run_python for itself only)."""
        return project_call(projects.approval_operations, pid)

    @app.put("/api/projects/{pid}/plan")
    def put_plan(pid: str, body: PlanBody) -> dict[str, Any]:
        return project_call(projects.set_plan, pid, [s.model_dump() for s in body.steps])

    @app.get("/api/risky-operations")
    def risky_operations() -> list[dict[str, str]]:
        """Operations that need approval (for the plan-approval checklist)."""
        return registry.risky_operations()

    @app.post("/api/projects/{pid}/answer")
    def answer_questions(pid: str, body: AnswerBody) -> dict[str, Any]:
        return project_call(projects.answer, pid, body.text)

    @app.post("/api/projects/{pid}/steps/{sid}/done")
    def task_done(pid: str, sid: str, body: TaskDoneBody | None = None) -> dict[str, Any]:
        return project_call(projects.complete_task, pid, sid, body.note if body else "")

    @app.post("/api/projects/{pid}/{action}")
    def project_action(pid: str, action: str, body: ApproveBody | None = None) -> dict[str, Any]:
        if action in ("approve", "resume"):
            return project_call(projects.approve, pid, body.allowed_tools if body else None)
        if action in ("archive", "unarchive"):
            project_call(cleanup.archive_project, pid, action == "archive")
            return project_call(projects.get, pid)
        actions = {"pause": projects.pause, "cancel": projects.cancel, "replan": projects.replan}
        if action not in actions:
            raise HTTPException(404, "unknown action")
        return project_call(actions[action], pid)

    @app.post("/api/projects/{pid}/steps/{sid}/retry")
    def retry_step(pid: str, sid: str) -> dict[str, Any]:
        return project_call(projects.retry_step, pid, sid)

    # -- reverse engineering (REA lane, SPEC §6g) ---------------------------
    workflows_cache: dict[str, Any] = {}

    def rea_workflows() -> list[dict[str, Any]]:
        if "list" not in workflows_cache:
            call = rea.call("guided-workflows", options={"action": "list"}, timeout_s=60)
            items = (call.data or {}).get("workflows", []) if call.ok and isinstance(call.data, dict) else []
            workflows_cache["list"] = [{"id": w.get("workflow_id"), "description": w.get("description", ""),
                                        "arguments": [a.get("name") for a in w.get("arguments") or []]} for w in items]
        return workflows_cache["list"]

    @app.get("/api/rea")
    def rea_status(refresh: bool = False) -> dict[str, Any]:
        return {"doctor": rea.doctor(refresh=refresh), "targets": rea.targets(),
                "investigations": [p for p in projects.list() if p.get("lane") == "rea"],
                "lane": worker_status(store).get("lanes", {}).get("rea", {})}

    @app.get("/api/rea/workflows")
    def rea_workflow_list() -> list[dict[str, Any]]:
        return rea_workflows()

    @app.post("/api/rea/targets")
    def add_rea_target(body: NewTarget) -> dict[str, Any]:
        try:
            return rea.add_target(body.path, body.statement, body.source)
        except ReaError as exc:
            raise HTTPException(422, exc.message) from exc

    @app.delete("/api/rea/targets/{tid}")
    def remove_rea_target(tid: str) -> dict[str, Any]:
        if not rea.remove_target(tid):
            raise HTTPException(404, "target not found")
        return {"ok": True}

    @app.get("/api/rea/processes")
    def rea_processes() -> list[dict[str, Any]]:
        """Running programs with their executable on disk (to pick a target; nothing is attached)."""
        return running_programs()

    @app.post("/api/rea/investigations")
    def new_investigation(body: NewInvestigation) -> dict[str, Any]:
        target = rea.target(body.target_id)
        if not target:
            raise HTTPException(404, "target not found")
        method = ""
        if body.workflow:
            known = {w["id"]: w for w in rea_workflows()}
            if body.workflow not in known:
                raise HTTPException(422, f"unknown REA workflow '{body.workflow}'")
            wanted = set(known[body.workflow]["arguments"])
            values = {"feature": body.question, "target_path": target["path"], "question": body.question,
                      "crash": body.question, "left_target_path": target["path"]}
            call = rea.call("guided-workflows", options={"action": "render", "workflow-id": body.workflow,
                                                         "arguments-json": {k: v for k, v in values.items() if k in wanted}},
                            timeout_s=60)
            if call.ok and isinstance(call.data, dict):
                # REA's workflows name MCP tools (snake_case); ALIAS's rea_run takes CLI commands (kebab-case).
                method = re.sub(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`", lambda m: "`" + m.group(1).replace("_", "-") + "`",
                                str(call.data.get("rendered_prompt", "")))
        name = body.name.strip() or f"{target['name']}: {body.question.strip()[:60]}"
        return project_call(projects.create, name, body.question.strip(), "rea", target["id"], method,
                            body.purpose, body.systems)

    # -- artifacts ------------------------------------------------------------
    @app.get("/api/artifacts")
    def all_artifacts(q: str = "", kind: str = "", limit: int = 200) -> list[dict[str, Any]]:
        return artifacts.search(q, kind, limit)

    @app.get("/api/artifacts/{aid}")
    def one_artifact(aid: str) -> dict[str, Any]:
        a = artifacts.get(aid)
        if not a:
            raise HTTPException(404, "file not found")
        return a

    @app.get("/api/artifacts/{aid}/download")
    def download(aid: str) -> FileResponse:
        found = artifacts.file_for_download(aid)
        if not found:
            raise HTTPException(404, "file not found (it may have been deleted from the workspace)")
        path, meta = found
        return FileResponse(path, filename=meta["name"], media_type="application/octet-stream",
                            headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/api/artifacts/{aid}/preview")
    def preview(aid: str):
        found = artifacts.file_for_download(aid)
        if not found:
            raise HTTPException(404, "file not found")
        path, meta = found
        headers = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"}
        if meta["mime"].startswith(("image/", "audio/", "video/")) and meta["status"] == "verified":
            return FileResponse(path, media_type=meta["mime"], headers=headers)
        if path.stat().st_size <= PREVIEW_TEXT_LIMIT:
            try:  # always plain text: never render workspace HTML inside ALIAS's origin
                return PlainTextResponse(path.read_text(encoding="utf-8"), headers=headers)
            except UnicodeDecodeError:
                pass
        raise HTTPException(415, "no preview for this file type; use download")

    # -- map ----------------------------------------------------------------
    @app.get("/api/map")
    def graph(node: str | None = None, depth: int = 1) -> dict[str, Any]:
        if node and ":" not in node:
            raise HTTPException(422, "node must look like 'type:id'")
        return MapBuilder(store).build(node, depth=max(1, min(depth, 3)))

    # -- second brain -------------------------------------------------------
    @app.get("/api/brain/notes")
    def brain_notes(folder: str | None = None) -> list[dict[str, Any]]:
        return brain.list_notes(folder)

    @app.get("/api/brain/search")
    def brain_search(q: str, limit: int = 20) -> list[dict[str, Any]]:
        return brain.search(q, limit=min(max(limit, 1), 50))

    @app.get("/api/brain/note")
    def brain_note(path: str) -> dict[str, Any]:
        try:
            return {"path": path, "content": brain.read(path)}
        except PathError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.put("/api/brain/note")
    def brain_write(body: NoteWrite) -> dict[str, Any]:
        try:
            rel = brain.write(body.path, body.content, f"Edited by you: {body.path}", ai_written=False, source="user")
        except PathError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"path": rel}

    @app.post("/api/brain/remember")
    def brain_remember(body: RememberBody) -> dict[str, Any]:
        return {"path": brain.remember(body.text, body.title, body.folder, source="user")}

    @app.post("/api/brain/reindex")
    def brain_reindex() -> dict[str, Any]:
        return brain.reindex()

    @app.get("/api/brain/history")
    def brain_history() -> list[dict[str, str]]:
        return brain.history()

    # -- static UI --------------------------------------------------------
    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.middleware("http")
    async def revalidate_static(request, call_next):  # UI updates show up without a hard refresh
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.middleware("http")
    async def local_only(request, call_next):
        """Serve only ALIAS's own page on this PC.

        A loopback Host header defeats DNS rebinding (a site pointing its own name at
        127.0.0.1). For writes, a foreign Origin or a cross-site fetch is refused, so
        a web page can't drive ALIAS. Scripts without an Origin header still work.
        """
        why = request_refusal(request.headers, request.method, allowed_hosts)
        if why:
            log.warning("refused %s %s: %s", request.method, request.url.path, why)
            return PlainTextResponse(f"ALIAS only accepts requests from its own page ({why}).", status_code=403)
        return await call_next(request)

    return app


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _hostname(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("["):                       # [::1]:8627
        return value.split("]")[0] + "]"
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def is_local_url(url: str) -> bool:
    """True if a model engine URL points at this PC (prompts and files must not leave it unnoticed)."""
    from urllib.parse import urlsplit
    return _hostname(urlsplit(url).netloc) in LOOPBACK_HOSTS


def request_refusal(headers, method: str, allowed_hosts: set[str]) -> str:
    """Why a request must be refused, or '' if it's fine."""
    host = _hostname(headers.get("host", ""))
    if host not in allowed_hosts:
        return f"host '{host or '?'}' is not this PC"
    if method.upper() in UNSAFE_METHODS:
        origin = headers.get("origin")
        if origin and origin != "null":
            from urllib.parse import urlsplit
            if _hostname(urlsplit(origin).netloc) not in allowed_hosts:
                return "request came from another site"
        elif origin == "null":
            return "request came from a sandboxed page"
        if headers.get("sec-fetch-site", "") == "cross-site":
            return "request came from another site"
    return ""


def _sse_stream(events: Iterator[tuple[str, dict[str, Any]]]) -> Iterator[str]:
    for event, data in events:
        yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _title_from(text: str) -> str:
    first = " ".join(text.strip().split())
    return (first[:57] + "...") if len(first) > 60 else first or "New chat"
