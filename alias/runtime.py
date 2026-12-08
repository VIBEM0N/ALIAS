"""Model runtime: which model does which job, and where it sits in memory (SPEC §6e.10).

* **Roles** (chat, planner, coder, vision, embedding, rea) each name a model and a
  placement: context length, GPU offload (off / max / ratio), TTL, parallel slots,
  reasoning effort. A role with nothing set behaves exactly like chat and shares
  its loaded instance.
* **LM Studio** stays the default engine. ALIAS loads models itself through the
  ``lms`` CLI (it has the GPU-offload ratio and instance identifiers, which the
  REST API lacks), one load at a time across processes. Without the CLI it falls
  back to the REST load from M2.
* **Memory budget:** ``lms load --estimate-only`` predicts GPU/total memory. A role
  setup whose always-loaded models can't fit in VRAM is refused with the numbers
  and a suggestion, and a load that won't fit right now fails with a clear error
  instead of crashing the engine.
* **Other engines:** a role may use another OpenAI-compatible server (llama.cpp
  ``llama-server`` with ``--tensor-split``/``--n-cpu-moe``, Strata...). ALIAS only
  sends requests there; that server manages its own memory. A llama.cpp engine in
  router mode is the exception: ALIAS loads its models there (alias/llama_models.py).

LM Studio keeps multi-GPU split/priority and "MoE experts on CPU" as per-model GUI
settings that ``lms load`` honors, so ALIAS shows the GPUs and points there.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from alias.config import RoleConfig, Settings
from alias.engines import Engines
from alias.hardware import GIB, Hardware
from alias.llama_models import find_vision
from alias.llm import ModelClient, ModelError, _interprocess_lock

log = logging.getLogger("alias.runtime")

ROLES: dict[str, str] = {
    "chat": "Chat and anything without its own role",
    "planner": "Drafts project plans and asks clarifying questions",
    "coder": "Runs project steps (writing and fixing files)",
    "vision": "Looks at images",
    "embedding": "Meaning-based search in the second brain",
    "rea": "Reverse engineering (M5): needs a long context",
}
LOAD_LOCK = "alias_lmstudio_load.lock"
HEADROOM_GIB = 0.4          # keep a little VRAM free for the driver and other apps

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass
class Target:
    role: str
    engine: str
    base_url: str
    model_key: str               # the model as LM Studio / the engine knows it
    request_model: str           # what to put in the "model" field of requests
    config: RoleConfig
    managed: bool                # ALIAS loads/unloads it (LM Studio only)
    extra: dict[str, Any] = field(default_factory=dict)   # added to chat requests (reasoning_effort)
    router: bool = False         # a llama.cpp router engine: ALIAS loads the model there (alias/llama_models.py)

    def temperature(self, wanted: float) -> float | None:
        """What to send as temperature: None (the server's own sampling) for other engines.

        llama-server takes its defaults from the model file (Qwen4: temperature 1.0, top_k 20, top_p 0.95).
        A lower temperature from ALIAS made Qwen4's thinking loop until the reply ran out of tokens.
        """
        return wanted if self.engine == "lmstudio" else None

    def as_dict(self) -> dict[str, Any]:
        return {"role": self.role, "engine": self.engine, "base_url": self.base_url, "model": self.model_key,
                "instance": self.request_model, "managed": self.managed, "config": self.config.model_dump(),
                "extra": self.extra, "router": self.router}


REASONING_LEVELS = ("none", "low", "medium", "high")
# llama-server takes a per-request cap on thinking tokens (checked on b13065 with Qwen4); LM Studio
# only gets reasoning_effort.
THINKING_BUDGET = {"low": 1024, "medium": 4096, "high": 16384}


def with_reasoning(target: Target, level: str = "") -> dict[str, Any]:
    """Request extras for a thinking level picked under the chat box ("" or "auto": the role's setting)."""
    if level not in REASONING_LEVELS:
        return dict(target.extra)
    extra = {k: v for k, v in target.extra.items() if k != "reasoning_effort"}
    extra["reasoning_effort"] = level
    if target.engine != "lmstudio":
        if level == "none":
            extra["chat_template_kwargs"] = {"enable_thinking": False}
        else:
            extra["thinking_budget_tokens"] = THINKING_BUDGET[level]
    return extra


def parse_estimate(text: str) -> dict[str, Any]:
    def grab(label: str) -> float | None:
        m = re.search(label + r":\s*([\d.,]+)\s*(GiB|GB|MiB|MB)", text)
        if not m:
            return None
        value = float(m.group(1).replace(",", ""))
        return round(value / 1024, 2) if m.group(2) in ("MiB", "MB") else value
    verdict = re.search(r"Estimate:\s*(.+)", text)
    return {"gpu_gib": grab("Estimated GPU Memory"), "total_gib": grab("Estimated Total Memory"),
            "note": verdict.group(1).strip() if verdict else ""}


class Runtime:
    def __init__(self, get_settings: Callable[[], Settings], hardware: Hardware | None = None,
                 runner: Runner = subprocess.run, client_factory: Callable[[str], ModelClient] = ModelClient):
        self.get_settings = get_settings
        self.hardware = hardware or Hardware()
        self.runner = runner
        self.client_factory = client_factory
        self._contexts: dict[str, tuple[float, int]] = {}     # identifier -> (seen at, loaded context length)
        self._available: tuple[float, list[dict[str, Any]]] | None = None
        self.engines = Engines(get_settings)              # auto-start for other engines (alias/engines.py)
        self._llama_lock = threading.Lock()
        self._llama_loads: dict[str, Any] = {}            # model id -> background load thread (Models page)
        self._llama_errors: dict[str, str] = {}

    # ------------------------------------------------------------ roles
    def resolve(self, role: str, settings: Settings | None = None) -> Target:
        s = settings or self.get_settings()
        chat = s.roles.get("chat") or RoleConfig()
        cfg = s.roles.get(role) or RoleConfig()
        if role == "embedding":
            key = cfg.model or s.embedding_model
        elif role == "chat":
            key = chat.model or s.model
        else:
            key = cfg.model or chat.model or s.model
        chat_key = chat.model or s.model
        if role not in ("chat", "embedding") and not cfg.model and cfg.engine == "lmstudio":
            cfg = cfg.model_copy(update={"engine": chat.engine})     # chat's model, so chat's engine too
        # A role with no placement of its own that uses the chat model shares chat's instance.
        if role not in ("chat", "embedding") and key == chat_key and not cfg.custom_placement():
            cfg = cfg.model_copy(update={k: getattr(chat, k) for k in ("context_length", "gpu", "ttl_s", "parallel")})
            instance = key
        elif role in ("chat", "embedding") or not cfg.custom_placement():
            instance = key
        else:
            instance = f"{key}#{role}"            # its own instance with its own placement
        extra = {"reasoning_effort": cfg.reasoning} if cfg.reasoning else {}
        if cfg.engine != "lmstudio":
            engine = s.engines.get(cfg.engine)
            if not engine:
                raise ModelError("runtime.no_engine", f"Role '{role}' uses engine '{cfg.engine}', which isn't configured.",
                                 "Add it on the Models page or switch the role back to LM Studio.")
            preset = s.llama_models.get(key) if engine.router else None
            if preset:                                  # the router loads it with the model's own context
                cfg = cfg.model_copy(update={"context_length": preset.context})
            return Target(role, cfg.engine, engine.base_url.rstrip("/"), key, key, cfg, False, extra, engine.router)
        return Target(role, "lmstudio", s.lm_url, key, instance, cfg, True, extra)

    def roles(self) -> list[dict[str, Any]]:
        out = []
        for role, purpose in ROLES.items():
            try:
                out.append({**self.resolve(role).as_dict(), "purpose": purpose,
                            "configured": role in self.get_settings().roles})
            except ModelError as exc:
                out.append({"role": role, "purpose": purpose, "error": exc.as_dict()})
        return out

    # ------------------------------------------------------------ lms CLI
    def lms_exe(self) -> str | None:
        path = os.environ.get("ALIAS_LMS_PATH") or self.get_settings().lms_path
        if path == "none":
            return None
        if path:
            return path if os.path.exists(path) else None
        home = os.path.join(os.path.expanduser("~"), ".lmstudio", "bin", "lms.exe" if os.name == "nt" else "lms")
        return home if os.path.exists(home) else shutil.which("lms")

    def _lms(self, args: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess:
        exe = self.lms_exe()
        if not exe:
            raise ModelError("runtime.no_cli", "LM Studio's lms command was not found.",
                             "Run LM Studio once (it installs lms), or set its path in Settings.")
        try:
            return self.runner([exe, *args], capture_output=True, text=True, timeout=timeout,
                               encoding="utf-8", errors="replace",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise ModelError("runtime.cli_timeout", f"lms {args[0]} took longer than {int(timeout)} s.") from exc
        except OSError as exc:
            raise ModelError("runtime.no_cli", f"Could not run lms: {exc}") from exc

    def instances(self) -> list[dict[str, Any]]:
        """Models LM Studio has in memory: identifier, model key, context, size, ttl."""
        found = None
        if self.lms_exe():
            try:
                out = self._lms(["ps", "--json"], timeout=20)
                if out.returncode == 0:
                    found = [{"identifier": m.get("identifier"), "model": m.get("modelKey"), "type": m.get("type"),
                              "context_length": m.get("contextLength"), "max_context_length": m.get("maxContextLength"),
                              "size_gib": round((m.get("sizeBytes") or 0) / GIB, 2), "parallel": m.get("parallel"),
                              "ttl_s": (m.get("ttlMs") or 0) // 1000 or None, "status": m.get("status")}
                             for m in json.loads(out.stdout or "[]")]
            except (ModelError, ValueError):
                pass
        if found is None:
            found = [{"identifier": i["id"], "model": m["key"], "type": m.get("type"),
                      "context_length": (i.get("config") or {}).get("context_length"),
                      "max_context_length": m.get("max_context_length"),
                      "size_gib": round((m.get("size_bytes") or 0) / GIB, 2),
                      "parallel": (i.get("config") or {}).get("parallel"), "ttl_s": None, "status": None}
                     for m in self.available() for i in (m.get("loaded_instances") or [])]
        now = time.time()
        for inst in found:
            if inst.get("identifier") and inst.get("context_length"):
                self._contexts[inst["identifier"]] = (now, int(inst["context_length"]))
        return found

    def engine_context(self, base_url: str, max_age_s: float = 60.0) -> int | None:
        """The per-slot context window another engine reports (llama-server: GET /props), or None."""
        key = "engine:" + base_url
        hit = self._contexts.get(key)
        if hit and time.time() - hit[0] < max_age_s:
            return hit[1] or None
        root = base_url.rstrip("/").removesuffix("/v1")
        try:
            import httpx
            props = httpx.get(root + "/props", timeout=3.0).json()
            n = int((props.get("default_generation_settings") or {}).get("n_ctx") or props.get("n_ctx") or 0)
        except Exception:                    # not llama-server, not up, or another shape: fall back
            n = 0
        self._contexts[key] = (time.time(), n)        # a miss is remembered too, so no retry each round
        return n or None

    def loaded_context(self, identifier: str, max_age_s: float = 60.0) -> int | None:
        """The context length ``identifier`` is loaded with (cached briefly), or None if not loaded/unknown."""
        hit = self._contexts.get(identifier)
        if hit and time.time() - hit[0] < max_age_s:
            return hit[1]
        self._contexts.pop(identifier, None)
        self.instances()
        hit = self._contexts.get(identifier)
        return hit[1] if hit else None

    def available(self) -> list[dict[str, Any]]:
        """Models downloaded in LM Studio (REST /api/v1/models)."""
        s = self.get_settings()
        root = s.lm_url[:-3] if s.lm_url.rstrip("/").endswith("/v1") else s.lm_url
        client = self.client_factory(s.lm_url)
        try:
            resp = client._client.get(f"{root.rstrip('/')}/api/v1/models", timeout=5.0)
            return resp.json().get("models", []) if resp.status_code == 200 else []
        except Exception:
            return []
        finally:
            client.close()

    def capabilities(self, model_key: str, max_age_s: float = 60.0) -> dict[str, Any] | None:
        """LM Studio's capability flags for a downloaded model (vision, trained_for_tool_use), or None."""
        now = time.time()
        if self._available is None or now - self._available[0] > max_age_s:
            self._available = (now, self.available())
        key = model_key.split("#", 1)[0]
        for m in self._available[1]:
            if m.get("key") == key:
                return m.get("capabilities") or {}
        return None

    def tool_mode(self, target: Target, settings: Settings | None = None) -> tuple[str, str]:
        """('native' | 'json', why): how this model calls tools (alias/toolproto.py)."""
        s = settings or self.get_settings()
        chosen = s.tool_calls.get(target.model_key, "auto")
        if chosen != "auto":
            return chosen, "set on the Models page"
        if target.engine != "lmstudio":
            return "native", "another engine (set JSON on the Models page if its model can't call tools)"
        caps = self.capabilities(target.model_key)
        if caps is None or "trained_for_tool_use" not in caps:
            return "native", "LM Studio doesn't say whether the model was trained for tool use"
        if caps["trained_for_tool_use"]:
            return "native", "LM Studio says the model was trained for tool use"
        return "json", "LM Studio says the model wasn't trained for tool use"

    def effective(self, target: Target, instances: list[dict[str, Any]] | None = None) -> RoleConfig:
        """The role's placement, with the context it is actually loaded with when the role doesn't set one.

        LM Studio estimates an unset context at its small default, which undercounts a model the
        user loaded with a long context (Gemma at 30K: ~11 GiB, not 6.7).
        """
        if target.config.context_length:
            return target.config
        for inst in instances if instances is not None else self.instances():
            if inst["identifier"] == target.request_model and inst.get("context_length"):
                return target.config.model_copy(update={"context_length": int(inst["context_length"])})
        return target.config

    def estimate(self, model_key: str, cfg: RoleConfig) -> dict[str, Any]:
        args = ["load", model_key, "--estimate-only", "-y"]
        if cfg.context_length:
            args += ["--context-length", str(cfg.context_length)]
        if cfg.gpu:
            args += ["--gpu", cfg.gpu]
        out = self._lms(args, timeout=120)
        est = parse_estimate((out.stdout or "") + "\n" + (out.stderr or ""))
        if est["gpu_gib"] is None and est["total_gib"] is None:
            raise ModelError("runtime.estimate_failed", f"LM Studio gave no estimate for '{model_key}'.",
                             ((out.stderr or out.stdout or "").strip()[-300:]))
        return est

    # ------------------------------------------------------------ loading
    def ensure(self, target: Target, client: ModelClient | None = None) -> str:
        """Make sure the role's model is loaded as configured; returns the model id for requests."""
        if not target.managed:
            self.engines.ensure_running(target.engine)    # an auto-start engine that isn't up: start it, wait
            if target.router:                             # load it (unloading another) and wait, with clear errors
                router = self.engines.router(target.engine)
                try:
                    router.load(target.request_model)
                finally:
                    router.close()
            return target.request_model
        if not self.lms_exe():                        # no CLI: M2 behaviour (REST explicit load)
            c = client or self.client_factory(target.base_url)
            try:
                c.ensure_loaded(target.model_key)
            finally:
                if client is None:
                    c.close()
            return target.model_key
        if self._ready(target):
            return target.request_model
        with _interprocess_lock(LOAD_LOCK):
            if self._ready(target):                   # another ALIAS process loaded it meanwhile
                return target.request_model
            current = next((i for i in self.instances() if i["identifier"] == target.request_model), None)
            freed = current["size_gib"] if current else 0.0
            self._check_room(target, freed)
            if current:                                # loaded with another context: reload it
                self._lms(["unload", target.request_model], timeout=120)
            self._load(target)
        return target.request_model

    def _ready(self, target: Target) -> bool:
        for inst in self.instances():
            if inst["identifier"] == target.request_model:
                want = target.config.context_length
                return not want or inst.get("context_length") in (None, want)
        return False

    def _check_room(self, target: Target, freed_gib: float) -> None:
        hw = self.hardware.profile(fresh=True)
        if not hw["gpus"] or target.config.gpu == "off":
            return
        try:
            est = self.estimate(target.model_key, target.config)
        except ModelError as exc:
            log.warning("no estimate for %s: %s", target.model_key, exc.message)
            return
        need = est["gpu_gib"] or 0.0
        free = hw["vram_free_gib"] + freed_gib - HEADROOM_GIB
        if need > free:
            raise ModelError(
                "runtime.no_room",
                f"Loading '{target.request_model}' for {target.role} needs about {need:.1f} GiB of GPU memory, "
                f"but only {max(free, 0):.1f} GiB is free.",
                suggestion(target.config, need, free) + " Or unload another model on the Models page.")

    def _load(self, target: Target) -> None:
        cfg = target.config
        args = ["load", target.model_key, "--identifier", target.request_model, "-y"]
        if cfg.context_length:
            args += ["--context-length", str(cfg.context_length)]
        if cfg.gpu:
            args += ["--gpu", cfg.gpu]
        if cfg.ttl_s:
            args += ["--ttl", str(cfg.ttl_s)]
        if cfg.parallel:
            args += ["--parallel", str(cfg.parallel)]
        log.info("loading %s", " ".join(args))
        out = self._lms(args, timeout=900)
        if out.returncode != 0:
            detail = ((out.stderr or "") + (out.stdout or "")).strip()[-500:]
            raise ModelError("model.load_failed", f"LM Studio could not load '{target.model_key}' for {target.role}: {detail}",
                             "Try a smaller context or a lower GPU share on the Models page, or load it in LM Studio "
                             "to see the full error.")

    def unload(self, identifier: str) -> None:
        out = self._lms(["unload", identifier], timeout=120)
        if out.returncode != 0:
            raise ModelError("runtime.unload_failed", f"Could not unload '{identifier}': {(out.stderr or out.stdout).strip()[-300:]}")

    # ------------------------------------------------------------ llama.cpp router models
    def llama_load_background(self, engine_id: str, model_id: str) -> None:
        """Load a model for the Models page without blocking: waits for a busy model, records errors."""
        with self._llama_lock:
            t = self._llama_loads.get(model_id)
            if t and t.is_alive():
                return
            self._llama_errors.pop(model_id, None)

            def run() -> None:
                router = self.engines.router(engine_id)
                try:
                    router.load(model_id)
                except ModelError as exc:
                    self._llama_errors[model_id] = exc.message
                    log.warning("loading %s failed: %s", model_id, exc.message)
                finally:
                    router.close()
            t = threading.Thread(target=run, name=f"llama-load-{model_id}", daemon=True)
            self._llama_loads[model_id] = t
            t.start()

    def llama_state(self) -> dict[str, Any]:
        """The llama.cpp models (Settings.llama_models) with what each router says about them."""
        s = self.get_settings()
        routers = {k: e for k, e in s.engines.items() if e.router}
        live: dict[str, dict[str, Any]] = {}
        engines = {}
        for engine_id, cfg in routers.items():
            up = self.engines.healthy(cfg)
            engines[engine_id] = {"label": cfg.label or engine_id, "up": up, "models_max": cfg.models_max,
                                  "state": self.engines.state(engine_id), "error": None}
            if not up:
                continue
            r = self.engines.router(engine_id)
            try:
                for model_id, st in r.models().items():
                    live.setdefault(model_id, st)
            except ModelError as exc:
                engines[engine_id]["error"] = exc.message
            finally:
                r.close()
        used: dict[str, list[str]] = {}
        for role in ROLES:
            try:
                t = self.resolve(role, s)
            except ModelError:
                continue
            if t.router:
                used.setdefault(t.request_model, []).append(role)
        models = {}
        for model_id, m in s.llama_models.items():
            path = Path(m.path)
            try:
                size = round(path.stat().st_size / GIB, 2)
            except OSError:
                size = None
            vision = None if m.vision == "off" else (m.vision or str(find_vision(path) or "") or None)
            st = live.get(model_id) or {}
            pending = self._llama_loads.get(model_id)
            models[model_id] = {**m.model_dump(), "exists": size is not None, "size_gib": size, "vision_file": vision,
                                "status": st.get("status") or ("stopped" if routers else "no engine"),
                                "failed": st.get("failed", False), "exit_code": st.get("exit_code"),
                                "pending": bool(pending and pending.is_alive()), "error": self._llama_errors.get(model_id),
                                "roles": used.get(model_id, [])}
        return {"engines": engines, "models": models}

    # ------------------------------------------------------------ budget
    def budget(self, settings: Settings) -> dict[str, Any]:
        """Will the models that stay loaded together fit in VRAM? (used when saving roles)"""
        hw = self.hardware.profile(fresh=True)
        loaded = self.instances() if self.lms_exe() else []
        needed: dict[str, dict[str, Any]] = {}
        for role in ROLES:
            if role == "embedding":
                continue                      # small; loaded on demand by LM Studio
            try:
                t = self.resolve(role, settings)
            except ModelError as exc:
                return {"ok": False, "reason": exc.message, "instances": [], "hardware": hw}
            if not t.managed or not t.config.keep_loaded or t.config.gpu == "off":
                continue
            entry = needed.setdefault(t.request_model, {"instance": t.request_model, "model": t.model_key,
                                                        "roles": [], "config": self.effective(t, loaded).model_dump()})
            entry["roles"].append(role)
        if not hw["gpus"] or not self.lms_exe():
            return {"ok": True, "checked": False, "instances": list(needed.values()), "hardware": hw,
                    "reason": "No NVIDIA GPU or lms CLI found, so ALIAS can't check memory up front."}
        total = 0.0
        for entry in needed.values():
            est = self.estimate(entry["model"], RoleConfig(**entry["config"]))
            entry["estimate"] = est
            total += est["gpu_gib"] or 0.0
        capacity = hw["vram_total_gib"] - HEADROOM_GIB
        ok = total <= capacity
        report = {"ok": ok, "checked": True, "instances": list(needed.values()), "hardware": hw,
                  "gpu_needed_gib": round(total, 2), "gpu_capacity_gib": round(capacity, 2)}
        if not ok:
            biggest = max(needed.values(), key=lambda e: e["estimate"]["gpu_gib"] or 0)
            parts = " + ".join(f"{e['instance']} {e['estimate']['gpu_gib']:.1f}" for e in needed.values())
            report["reason"] = (f"These models stay loaded together and need about {total:.1f} GiB of GPU memory "
                                f"({parts}), but the GPU{'s have' if len(hw['gpus']) > 1 else ' has'} "
                                f"{hw['vram_total_gib']:.1f} GiB.")
            report["suggestion"] = (
                "Let roles share the chat model's instance (leave their placement empty), "
                "untick 'keep loaded' for roles you use rarely, or "
                + suggestion(RoleConfig(**biggest["config"]), biggest["estimate"]["gpu_gib"] or 0,
                             capacity - (total - (biggest["estimate"]["gpu_gib"] or 0))).lower())
        return report


def suggestion(cfg: RoleConfig, need: float, free: float) -> str:
    if cfg.context_length and cfg.context_length > 8192:
        return f"Lower the context length (now {cfg.context_length:,} tokens) or set GPU offload to a ratio like 0.5 (slower, uses RAM)."
    if not cfg.gpu or cfg.gpu == "max":
        share = max(0.1, min(0.9, round(max(free, 0) / need, 1))) if need else 0.5
        return f"Set GPU offload to about {share} so the rest runs from system RAM (slower), or pick a smaller model."
    return "Pick a smaller model or quantization."
