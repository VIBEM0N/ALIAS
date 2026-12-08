"""Paths and user settings.

All user data lives under ``data/`` in the ALIAS folder unless ``ALIAS_DATA_DIR``
is set. Settings are a small JSON file; anything durable about work goes in
SQLite (see ``alias.db``).
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

APP_DIR = Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    path = Path(os.environ.get("ALIAS_DATA_DIR") or APP_DIR / "data")
    path.mkdir(parents=True, exist_ok=True)
    return path


def logs_dir() -> Path:
    path = APP_DIR / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def console_python(executable: str | None = None) -> str:
    """The console Python next to ours. The app runs windowless under pythonw.exe, but programs
    ALIAS runs for you (Python Runner, builds) need real stdin/stdout, so they use python.exe."""
    exe = Path(executable or __import__("sys").executable)
    if exe.name.lower() == "pythonw.exe":
        console = exe.with_name("python.exe")
        if console.exists():
            return str(console)
    return str(exe)


class Theme(BaseModel):
    accent: str = "#3fb6ff"
    background: str = "#0b0f14"
    panel: str = "#121821"
    text: str = "#e6edf3"
    text_scale: float = Field(default=1.0, ge=0.7, le=1.6)
    corner_radius: int = Field(default=4, ge=0, le=16)
    content_width: int = Field(default=980, ge=600, le=2000)
    ui_scale: float = Field(default=1.0, ge=0.6, le=2.0)          # zooms the whole UI (Ctrl + / Ctrl - / Ctrl 0)
    density: float = Field(default=1.0, ge=0.5, le=1.6)           # spacing inside panels, buttons and lists
    page_margin: int = Field(default=18, ge=0, le=320)            # space left and right of chat and pages (px)
    sidebar_width: int = Field(default=260, ge=170, le=520)       # also set by dragging the sidebar's edge

    @field_validator("accent", "background", "panel", "text")
    @classmethod
    def _hex_color(cls, value: str) -> str:
        v = value.strip()
        if len(v) not in (4, 7) or not v.startswith("#") or any(c not in "0123456789abcdefABCDEF" for c in v[1:]):
            raise ValueError("colors must be #rgb or #rrggbb")
        return v


class VoiceConfig(BaseModel):
    """Read aloud and dictation (alias.voice): Windows' own offline voices and speech recognizer."""
    voice: str = Field(default="", max_length=120)        # a SAPI voice name; "" = Windows' default
    rate: int = Field(default=0, ge=-10, le=10)
    auto_read: bool = False                                # read each new reply aloud
    culture: str = Field(default="en-US", pattern=r"^[a-z]{2,3}-[A-Z]{2}$")   # dictation language


class ModuleConfig(BaseModel):
    enabled: bool | None = None          # None = use the module's default
    settings: dict[str, Any] = Field(default_factory=dict)


class RoleConfig(BaseModel):
    """Which model does one kind of work, and how it is placed in memory (SPEC §6e.10)."""
    model: str = ""                    # "" = the chat model (embedding: embedding_model)
    engine: str = "lmstudio"           # or the id of an entry in Settings.engines
    context_length: int = Field(default=0, ge=0, le=2_000_000)   # 0 = LM Studio's default for the model
    gpu: str = Field(default="", pattern=r"^(|off|max|0(\.\d+)?|1(\.0+)?)$")   # "" = LM Studio decides
    ttl_s: int = Field(default=0, ge=0, le=7 * 86400)            # unload after idle seconds; 0 = never
    parallel: int = Field(default=0, ge=0, le=64)
    reasoning: str = Field(default="", pattern=r"^(|none|low|medium|high)$")   # "" = model default
    keep_loaded: bool = True           # counts toward the memory budget of models that stay loaded together

    def custom_placement(self) -> bool:
        return bool(self.context_length or self.gpu or self.ttl_s or self.parallel)


class EngineConfig(BaseModel):
    """Another OpenAI-compatible local server (llama-server, Strata, ...) a role can use."""
    label: str = ""
    base_url: str = Field(pattern=r"^https?://")
    # ALIAS starts it when a role needs it (scripts\start_llama_server.ps1, llama.cpp) and stops it on Quit
    # if ALIAS started it. start_args: that script's options, e.g. "-CpuMoe 27 -Context 65536".
    autostart: bool = False
    start_args: str = Field(default="", max_length=500, pattern=r"^[\w\s.:=,\\/'\"+-]*$")
    # Router mode (alias/llama_models.py): one llama-server that loads and unloads the models in
    # Settings.llama_models on request, at most ``models_max`` at a time. start_args are then unused.
    router: bool = False
    models_max: int = Field(default=1, ge=1, le=8)


# Options ALIAS writes itself or that the router controls; not allowed in LlamaModel.extra.
LLAMA_RESERVED = {"model", "m", "host", "port", "alias", "a", "api-key", "api-key-file", "c", "ctx-size",
                  "mmproj", "no-mmproj", "n-cpu-moe", "spec-type", "reasoning-budget", "models-dir",
                  "models-preset", "models-max", "models-memory-margin", "models-autoload", "no-models-autoload"}


class LlamaModel(BaseModel):
    """A model the llama.cpp router can load (alias/llama_models.py); the key in Settings.llama_models
    is the name requests use."""
    path: str = Field(min_length=1, max_length=1000, pattern=r"^[^\r\n;]+$")   # the .gguf file
    label: str = Field(default="", max_length=120)
    context: int = Field(default=32768, ge=512, le=2_000_000)
    # Mixture-of-experts: keep the experts of the first N layers in RAM, the rest on the GPU.
    # -1 = let llama.cpp fit the model to the GPU by itself (--fit).
    cpu_moe: int = Field(default=-1, ge=-1, le=999)
    vision: str = Field(default="", max_length=1000, pattern=r"^[^\r\n;]*$")   # "" = mmproj*.gguf next to it, "off", or a path
    mtp: bool = False                 # the model's own draft layer speeds up generation (Qwen4)
    engram_ssd: bool = False          # Qwen4's 14 GB per-layer token table read from the SSD, not RAM
    reasoning_budget: int = Field(default=-1, ge=-1, le=200_000)   # thinking tokens before it must answer; -1 = no limit
    extra: dict[str, str] = Field(default_factory=dict)            # more llama-server options (preset keys)

    @field_validator("extra")
    @classmethod
    def _extra_options(cls, value: dict[str, str]) -> dict[str, str]:
        import re
        for k, v in value.items():
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", k):
                raise ValueError(f"'{k}' is not a llama-server option name (e.g. cache-type-k)")
            if k in LLAMA_RESERVED:
                raise ValueError(f"'{k}' is set by ALIAS; use the model's own field for it")
            if any(c in v for c in "\r\n;"):
                raise ValueError(f"the value of '{k}' can't contain line breaks or ';'")
        return value


class Settings(BaseModel):
    lm_url: str = "http://127.0.0.1:1234/v1"
    model: str = "google/gemma-4-12b-qat"
    temperature: float = Field(default=0.4, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=64, le=65536)
    agent_max_steps: int = Field(default=12, ge=1, le=50)
    embedding_model: str = "text-embedding-nomic-embed-text-v1.5"   # "" turns meaning-based search off
    step_max_attempts: int = Field(default=3, ge=1, le=10)
    step_max_rounds: int = Field(default=30, ge=1, le=100)   # tool rounds for one project step (runs unattended)
    # Context discipline (local models have small windows; see SPEC §6e).
    tool_output_chars: int = Field(default=8000, ge=1000, le=200_000)   # longer tool results are cut to head + tail
    context_tokens: int = Field(default=0, ge=0, le=2_000_000)          # 0 = ask LM Studio for the loaded context
    skill_index_chars: int = Field(default=1500, ge=0, le=20_000)       # skill names/descriptions in the prompt
    profile_max_chars: int = Field(default=3000, ge=500, le=50_000)
    # Approval gate: operations you chose "Always allow" for, and how long Chat waits for an answer.
    always_allow: list[str] = Field(default_factory=list)
    approval_timeout_s: int = Field(default=300, ge=10, le=3600)
    # Model roles and placement (alias/runtime.py). Unset roles behave like "chat".
    roles: dict[str, RoleConfig] = Field(default_factory=dict)
    engines: dict[str, EngineConfig] = Field(default_factory=dict)
    llama_models: dict[str, LlamaModel] = Field(default_factory=dict)   # for router engines (alias/llama_models.py)
    # How each model calls tools (alias/toolproto.py), by model key: "native" (OpenAI tools field),
    # "json" (schema-constrained JSON replies, for models not trained for tool use), or "auto"
    # (missing = auto: JSON when LM Studio says the model isn't trained for tool use).
    tool_calls: dict[str, Literal["auto", "native", "json"]] = Field(default_factory=dict)
    lms_path: str = ""                 # "" = find LM Studio's lms.exe; "none" = never use the CLI
    modules: dict[str, ModuleConfig] = Field(default_factory=dict)
    # REA lane (SPEC §6g). Engine paths: "" = use runtime\engines, "none" = treat as not installed.
    rea_ghidra_dir: str = ""
    rea_jadx_jar: str = ""
    rea_timeout_s: int = Field(default=900, ge=30, le=6 * 3600)
    # One live REA session per investigation (alias/rea_session.py): Ghidra analyzes a target once
    # (a 16 MB GBA ROM: about 9 minutes), and later commands reuse it instead of re-analyzing.
    rea_sessions: bool = True
    rea_open_timeout_s: int = Field(default=3600, ge=60, le=6 * 3600)    # the first analysis of a target
    rea_session_idle_s: int = Field(default=1800, ge=60, le=24 * 3600)   # close an unused session after this
    launch_mode: str = Field(default="browser", pattern="^(browser|window)$")
    enter_to_send: bool = True
    theme: Theme = Theme()
    voice: VoiceConfig = VoiceConfig()


_lock = threading.Lock()


def settings_path() -> Path:
    return data_dir() / "settings.json"


def load_settings() -> Settings:
    path = settings_path()
    if not path.exists():
        return Settings()
    try:
        return Settings.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        # A corrupt settings file must not stop the app; keep a copy and use defaults.
        path.replace(path.with_suffix(".corrupt.json"))
        return Settings()


def save_settings(settings: Settings) -> Settings:
    with _lock:
        path = settings_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(path)
    return settings
