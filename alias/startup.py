"""Startup checks shown on the app's startup screen (SPEC §6f.6).

Each check is {id, label, status: ok|warn|fail, detail, fix}. Only a *fail* stops the
startup screen (with Retry / Continue anyway); warnings are shown and ALIAS goes on.
"""

from __future__ import annotations

from typing import Any, Callable

from alias.config import Settings
from alias.llm import ModelClient


def check(cid: str, label: str, status: str, detail: str, fix: str = "") -> dict[str, str]:
    return {"id": cid, "label": label, "status": status, "detail": detail, "fix": fix}


def run_checks(settings: Settings, client_factory: Callable[[str], ModelClient] = ModelClient,
               lms_exe: Callable[[], str | None] | None = None,
               hardware: Callable[[], dict[str, Any]] | None = None, engines: Any = None) -> list[dict[str, str]]:
    out = []
    if engines is not None:                      # auto-start engines (alias/engines.py): never blocking
        for engine_id in engines.autostart_ids(settings):
            cfg = settings.engines[engine_id]
            label = cfg.label or engine_id
            s = engines.state(engine_id) or {}
            if s.get("state") == "failed":
                out.append(check(f"engine-{engine_id}", label, "warn", f"Could not start: {s.get('detail', '')}",
                                 "See logs\\llama_server.log.err. ALIAS tries again with your first message."))
            elif s.get("state") == "ready" or engines.healthy(cfg):
                out.append(check(f"engine-{engine_id}", label, "ok", f"Running at {cfg.base_url}."))
            else:
                out.append(check(f"engine-{engine_id}", label, "ok",
                                 "Starting in the background (a few seconds, about a minute after a reboot). "
                                 "Chat waits for it."))
    client = client_factory(settings.lm_url)
    try:
        health = client.health()
    except Exception as exc:                     # never let a check crash the startup screen
        health = {"ok": False, "models": [], "error": {"message": str(exc)}}
    finally:
        client.close()

    chat = settings.roles.get("chat")
    chat_elsewhere = bool(chat and chat.engine != "lmstudio")     # LM Studio then only does embeddings
    if health.get("ok"):
        out.append(check("lmstudio", "LM Studio", "ok", f"Server answers at {settings.lm_url}."))
        models = health.get("models") or []
        loaded = health.get("loaded")
        if chat_elsewhere:
            pass                                 # the chat model's own engine is checked above
        elif settings.model not in models:
            out.append(check("model", "Chat model", "warn", f"'{settings.model}' is not in LM Studio's model list.",
                             "Download it in LM Studio, or pick another model in ALIAS's Settings."))
        elif loaded is not None and settings.model not in loaded:
            out.append(check("model", "Chat model", "ok", f"{settings.model} (loads with your first message)."))
        else:
            out.append(check("model", "Chat model", "ok", f"{settings.model} is loaded."))
    elif chat_elsewhere:
        message = ((health.get("error") or {}).get("message") or "no answer").rstrip(". ")
        out.append(check("lmstudio", "LM Studio", "warn", f"No answer from {settings.lm_url} ({message}).",
                         "Chat doesn't need it, but search by meaning does: start LM Studio's local server "
                         "(or 'lms server start'). Until then notes are found by keywords."))
    else:
        message = ((health.get("error") or {}).get("message") or "no answer").rstrip(". ")
        out.append(check("lmstudio", "LM Studio", "fail", f"No answer from {settings.lm_url} ({message}).",
                         "Open LM Studio and start its local server (Developer tab → Start Server, or run "
                         "'lms server start'), then press Retry. You can also continue without it: notes, "
                         "files and projects open, but ALIAS can't answer until LM Studio runs."))

    if lms_exe is not None:
        if lms_exe():
            out.append(check("lms", "lms command", "ok", "Found; ALIAS can place models (Models page)."))
        else:
            out.append(check("lms", "lms command", "warn", "Not found; ALIAS can chat but can't control how models load.",
                             "Open LM Studio once (it installs lms), or set its path in Settings."))

    if hardware is not None:
        try:
            hw = hardware()
        except Exception:
            hw = {"gpus": []}
        gpus = hw.get("gpus") or []
        if gpus:
            g = gpus[0]
            more = f" (+{len(gpus) - 1} more)" if len(gpus) > 1 else ""
            out.append(check("gpu", "GPU", "ok", f"{g.get('name', 'GPU')}{more}: {hw.get('vram_free_gib', '?')} of "
                                                 f"{hw.get('vram_total_gib', '?')} GiB free."))
        else:
            out.append(check("gpu", "GPU", "warn", "No NVIDIA GPU found; models will run slowly on the CPU.",
                             "If you have an NVIDIA card, update its driver (nvidia-smi must work)."))
    return out


def blocking(checks: list[dict[str, str]]) -> bool:
    return any(c["status"] == "fail" for c in checks)
