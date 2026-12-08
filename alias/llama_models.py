"""Model management on llama.cpp (SPEC §6e.10): one llama-server in router mode, many models.

A router engine (``EngineConfig.router``) is one ``llama-server`` started without a model. It knows
the models in ``Settings.llama_models`` through a presets file ALIAS writes
(``data\\engines\\<engine>_models.ini``) and loads one when a request names it. With
``models_max = 1`` (the default) loading another model unloads the current one first, so a 33 GB
model and a 19 GB model never sit in RAM together. Each loaded model runs as a child llama-server.

Seen on build 13065 (2026-12-08):
* a chat request for an unloaded model waits until it has loaded; an unknown name is HTTP 400;
* ``POST /models/load`` returns at once, then ``GET /models`` shows loading -> loaded, or
  unloaded with ``failed`` and ``exit_code`` when the load failed;
* ``GET /models?reload=1`` re-reads the presets file; a loaded model whose settings changed is unloaded;
* the router itself answers /health as soon as it listens and uses no GPU memory;
* Qwen4 under the router ran as fast as the same options started directly.

The files themselves usually live in LM Studio's download folder; ``scan`` lists them so a model
can be added without typing a path. LM Studio keeps working on the same files.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from alias.config import LlamaModel, Settings, data_dir
from alias.llm import ModelError

GIB = 1024 ** 3
ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)
THINK_ENOUGH = "I have thought about this enough, so I will answer now."
LOAD_TIMEOUT_S = 900.0
WRITING_S = 60.0               # a file changed this recently is probably still being downloaded


# ------------------------------------------------------------------ the model files
def lmstudio_folder() -> Path | None:
    """LM Studio's download folder (its settings.json), or its default; None if neither exists."""
    home = Path(os.path.expanduser("~")) / ".lmstudio"
    try:
        folder = json.loads((home / "settings.json").read_text(encoding="utf-8")).get("downloadsFolder")
        if folder and Path(folder).is_dir():
            return Path(folder)
    except (OSError, ValueError):
        pass
    return home / "models" if (home / "models").is_dir() else None


def suggest_id(path: str | Path) -> str:
    stem = SHARD_RE.sub("", Path(path).name)
    stem = re.sub(r"\.gguf$", "", stem, flags=re.IGNORECASE)
    slug = re.sub(r"[^a-z0-9._-]+", "-", stem.lower()).strip("-._")
    return (slug or "model")[:64]


def find_vision(model_path: str | Path) -> Path | None:
    """The image reader (mmproj*.gguf) next to a model file, if there is one."""
    folder = Path(model_path).parent
    try:
        found = sorted(p for p in folder.iterdir() if p.is_file() and p.name.lower().startswith("mmproj")
                       and p.suffix.lower() == ".gguf")
    except OSError:
        return None
    return found[0] if found else None


def scan(folder: Path | None, max_files: int = 500) -> list[dict[str, Any]]:
    """The models in a folder tree: one entry per model (image readers and later shards left out)."""
    if not folder or not folder.is_dir():
        return []
    out = []
    for p in sorted(folder.rglob("*.gguf")):
        name = p.name.lower()
        if name.startswith("mmproj"):
            continue
        shard = SHARD_RE.search(p.name)
        if shard and shard.group(1) != "00001":
            continue
        try:
            st = p.stat()
            size = st.st_size
            if shard:                          # the whole model, not just its first part
                size = sum(q.stat().st_size for q in p.parent.glob(SHARD_RE.sub("", p.name) + "-*-of-*.gguf"))
        except OSError:
            continue
        rel = p.relative_to(folder)
        vision = find_vision(p)
        out.append({"path": str(p), "folder": str(rel.parent).replace("\\", "/"), "file": p.name,
                    "size_gib": round(size / GIB, 2), "vision": str(vision) if vision else "",
                    "suggested_id": suggest_id(p),
                    "writing": time.time() - st.st_mtime < WRITING_S})      # still downloading, most likely
        if len(out) >= max_files:
            break
    return out


def defaults_for(path: str | Path, vram_gib: float = 0.0) -> LlamaModel:
    """Starting settings for a model just added: llama.cpp fits it to the GPU itself."""
    return LlamaModel(path=str(path), context=32768 if (vram_gib or 0) >= 10 else 16384)


def qwen4_preset(path: str | Path) -> LlamaModel:
    """The options scripts\\start_llama_server.ps1 uses for Qwen4-35B-A3B on a 12 GB GPU."""
    return LlamaModel(path=str(path), label="Qwen4 35B A3B", context=32768, cpu_moe=27, mtp=True,
                      engram_ssd=True, reasoning_budget=4096)


# ------------------------------------------------------------------ the presets file
def preset_lines(model_id: str, m: LlamaModel) -> list[str]:
    lines = [f"[{model_id}]", f"model = {m.path}", f"c = {m.context}"]
    if m.cpu_moe >= 0:
        lines += ["n-gpu-layers = 999", f"n-cpu-moe = {m.cpu_moe}", "fit = off"]
    if m.engram_ssd:
        lines += ["override-tensor = per_layer_token_embd=CPU", "load-mode = mmap", "lazy-mode = on"]
    if m.mtp:
        lines.append("spec-type = draft-mtp")
    vision = None if m.vision == "off" else (Path(m.vision) if m.vision else find_vision(m.path))
    if vision:
        lines += [f"mmproj = {vision}", "no-mmproj-offload = true"]     # image reader on the CPU: no VRAM
    else:
        lines.append("no-mmproj = true")
    if m.reasoning_budget >= 0:
        lines += [f"reasoning-budget = {m.reasoning_budget}", f"reasoning-budget-message = {THINK_ENOUGH}"]
    lines += [f"{k} = {v}" for k, v in sorted(m.extra.items())]
    return lines


def presets_text(models: dict[str, LlamaModel]) -> str:
    out = ["; Written by ALIAS from Settings.llama_models (Models page). Edits here are overwritten.",
           "version = 1", "", "[*]", "jinja = true", "flash-attn = on", "parallel = 1", ""]
    for model_id in sorted(models):
        out += preset_lines(model_id, models[model_id]) + [""]
    return "\n".join(out)


def presets_path(engine_id: str) -> Path:
    return data_dir() / "engines" / f"{engine_id}_models.ini"


def write_presets(engine_id: str, models: dict[str, LlamaModel], path: Path | None = None) -> bool:
    """Write the presets file; True if it changed."""
    path = path or presets_path(engine_id)
    text = presets_text(models)
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return True


def check_models(models: dict[str, LlamaModel], settings: Settings) -> list[str]:
    """Problems that stop saving: bad names, and roles left pointing at a removed model."""
    problems = [f"'{k}': names use lowercase letters, digits, '.', '-' and '_'" for k in models if not ID_RE.fullmatch(k)]
    routers = {k for k, e in settings.engines.items() if e.router}
    for role, cfg in settings.roles.items():
        if cfg.engine in routers and cfg.model and cfg.model not in models:
            problems.append(f"the {role} role still uses '{cfg.model}'")
    return problems


# ------------------------------------------------------------------ talking to the router
def _root(base_url: str) -> str:
    url = base_url.rstrip("/")
    return url[:-3] if url.endswith("/v1") else url


class Router:
    """GET /models, POST /models/load and /models/unload on a llama-server router."""

    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.root = _root(base_url)
        self.client = httpx.Client(transport=transport, timeout=10.0)
        self.sleep = sleep

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "Router":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def models(self, reload: bool = False) -> dict[str, dict[str, Any]]:
        """{name: {status: loaded | loading | unloaded | sleeping, failed, exit_code}}."""
        try:
            r = self.client.get(self.root + "/models", params={"reload": 1} if reload else None)
        except httpx.HTTPError as exc:
            raise ModelError("engine.unreachable", f"The llama.cpp router at {self.root} isn't answering: {exc}") from exc
        if r.status_code != 200:
            raise ModelError("engine.http_error", f"The llama.cpp router returned HTTP {r.status_code} for /models.")
        out = {}
        for m in r.json().get("data") or []:
            st = m.get("status") or {}
            out[m.get("id", "")] = {"status": st.get("value", "unknown"), "failed": bool(st.get("failed")),
                                    "exit_code": st.get("exit_code")}
        return out

    def _post(self, what: str, model_id: str) -> None:
        try:
            r = self.client.post(f"{self.root}/models/{what}", json={"model": model_id})
        except httpx.HTTPError as exc:
            raise ModelError("engine.unreachable", f"The llama.cpp router at {self.root} isn't answering: {exc}") from exc
        if r.status_code != 200:
            detail = ""
            try:
                detail = (r.json().get("error") or {}).get("message", "")
            except ValueError:
                detail = r.text[:200]
            if what == "load" and "already running" in detail:
                return                               # another request (the top bar, a second chat) is loading it
            if what == "unload" and "not running" in detail:
                return                               # already out of memory: nothing to do
            if "limit reached" in detail:            # the model in memory is still answering; it can't be unloaded yet
                raise ModelError("model.busy", f"llama.cpp can't load '{model_id}' yet: the model in memory is still busy.",
                                 "It loads when the current reply finishes.")
            raise ModelError(f"model.{what}_failed", f"llama.cpp could not {what} '{model_id}': {detail or 'HTTP ' + str(r.status_code)}")

    def unload(self, model_id: str) -> None:
        self._post("unload", model_id)

    def start_load(self, model_id: str) -> None:
        self._post("load", model_id)

    def load(self, model_id: str, timeout: float = LOAD_TIMEOUT_S, poll: float = 1.0) -> None:
        """Load ``model_id`` (unloading others past models_max) and wait until it is ready."""
        state = self.models().get(model_id)
        if state is None:
            raise ModelError("model.not_found", f"'{model_id}' isn't one of the llama.cpp models.",
                             "Add it on the Models page (llama.cpp models), or pick another model for this role.")
        if state["status"] == "loaded":
            return
        deadline = time.time() + timeout
        if state["status"] != "loading":
            # Seen live: with models_max 1 the router refuses ("model limit reached, try again later")
            # while the loaded model is still answering another request. Try again until it is free.
            while True:
                try:
                    self.start_load(model_id)
                    break
                except ModelError as exc:
                    if exc.code != "model.busy" or time.time() >= deadline:
                        raise
                    self.sleep(poll * 2)
        seen_loading = False
        while time.time() < deadline:
            self.sleep(poll)
            state = self.models().get(model_id) or {}
            if state.get("status") == "loaded":
                return
            if state.get("status") == "loading":
                seen_loading = True
            elif state.get("failed") or (seen_loading and state.get("status") == "unloaded"):
                code = state.get("exit_code")
                raise ModelError("model.load_failed",
                                 f"llama.cpp could not load '{model_id}'" + (f" (exit code {code})." if code is not None else "."),
                                 "See logs\\llama_server.log.err. Too little memory is the usual cause: lower the "
                                 "context or keep more experts in RAM on the Models page.")
        raise ModelError("model.load_timeout", f"'{model_id}' was still loading after {int(timeout)} s.",
                         "See logs\\llama_server.log.err.")
