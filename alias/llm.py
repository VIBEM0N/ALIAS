"""OpenAI-compatible model client (LM Studio by default).

Streams chat completions and reports failures as typed ``ModelError`` codes so
the UI can show a precise fix instead of a generic failure.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import urlparse

import httpx


class ModelError(Exception):
    """A model call failed. ``code`` is stable and shown to the user with ``hint``."""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "hint": self.hint}


@dataclass
class StreamEvent:
    kind: str                      # "content" | "reasoning" | "done"
    text: str = ""
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, str]] = field(default_factory=list)   # on "done": [{id, name, arguments}]


def server_name(base_url: str) -> str:
    """How errors name the server: LM Studio on its port, otherwise the address (llama-server, ...)."""
    netloc = urlparse(base_url).netloc or base_url
    return "LM Studio" if netloc.endswith(":1234") else f"The model server at {netloc}"


CUT_OFF_HINT = ("Raise 'Max response tokens' in Settings, or ask for a shorter piece at a time "
                "(for example one section per file).")


class ModelClient:
    def __init__(self, base_url: str, timeout: float = 600.0, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.server = server_name(self.base_url)
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=5.0),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    # -- discovery ------------------------------------------------------
    def list_models(self) -> list[str]:
        try:
            resp = self._client.get(f"{self.base_url}/models", timeout=5.0)
        except httpx.TransportError as exc:
            raise _unreachable(self.base_url, exc) from exc
        if resp.status_code != 200:
            raise ModelError("model.http_error", f"{self.server} returned HTTP {resp.status_code} for /models.")
        return [m.get("id", "") for m in resp.json().get("data", []) if m.get("id")]

    def health(self) -> dict[str, Any]:
        try:
            models = self.list_models()
        except ModelError as exc:
            return {"ok": False, "error": exc.as_dict(), "models": []}
        chat_models = [m for m in models if "embed" not in m.lower()]
        return {"ok": True, "models": chat_models, "loaded": self.loaded_models(), "error": None}

    def loaded_models(self) -> list[str] | None:
        """Models LM Studio currently has in memory (native API). None if the server doesn't say."""
        root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        try:
            resp = self._client.get(f"{root}/api/v0/models", timeout=3.0)
            if resp.status_code != 200:
                return None
            return [m["id"] for m in resp.json().get("data", []) if m.get("state") == "loaded"]
        except (httpx.TransportError, ValueError, KeyError):
            return None

    def ensure_loaded(self, model: str) -> None:
        """Load ``model`` explicitly if LM Studio doesn't have it in memory.

        LM Studio's default "only keep the last JIT-loaded model" means the chat
        model and the embedding model evict each other when both load on demand.
        Explicitly loaded models are exempt, so ALIAS loads the chat model itself.
        One load at a time across processes: two concurrent loads crash the engine.
        """
        loaded = self.loaded_models()
        if loaded is None or model in loaded:
            return
        with _interprocess_lock("alias_lmstudio_load.lock"):
            loaded = self.loaded_models()
            if loaded is not None and model in loaded:
                return
            root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
            try:
                resp = self._client.post(f"{root}/api/v1/models/load", json={"model": model}, timeout=600.0)
            except httpx.TransportError as exc:
                raise _unreachable(self.base_url, exc) from exc
            if resp.status_code in (404, 405):
                return                    # older LM Studio without the load API: fall back to JIT loading
            if resp.status_code != 200:
                err = _http_error(resp.status_code, resp.text, model)
                if err.code not in ("model.load_failed", "model.not_loaded"):
                    err = ModelError("model.load_failed", f"LM Studio could not load '{model}': {err.message}",
                                     "Load the model manually in LM Studio to see the full error.")
                raise err

    # -- chat -----------------------------------------------------------
    def stream_chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float | None = 0.4,             # None: the server's own sampling settings
        max_tokens: int = 4096,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,          # e.g. {"reasoning_effort": "none"} from the model role
    ) -> Iterator[StreamEvent]:
        payload: dict[str, Any] = {**(extra or {}),
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if response_format:
            payload["response_format"] = response_format
        finish_reason: str | None = None
        usage: dict[str, Any] = {}
        produced_content = False
        produced_reasoning = False
        calls: dict[int, dict[str, str]] = {}
        try:
            with self._client.stream("POST", f"{self.base_url}/chat/completions", json=payload) as resp:
                if resp.status_code != 200:
                    body = resp.read().decode("utf-8", "replace")
                    raise _http_error(resp.status_code, body, model, self.server)
                for line in resp.iter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("error"):
                        err = chunk["error"]
                        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                        if "failed to parse tool call arguments" in msg.lower():
                            raise _http_error(500, msg, model, self.server)
                        raise ModelError("model.stream_error", msg)
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    for choice in chunk.get("choices", []):
                        delta = choice.get("delta") or {}
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if reasoning:
                            produced_reasoning = True
                            yield StreamEvent("reasoning", reasoning)
                        if delta.get("content"):
                            produced_content = True
                            yield StreamEvent("content", delta["content"])
                        for tc in delta.get("tool_calls") or []:
                            slot = calls.setdefault(tc.get("index", len(calls)), {"id": "", "name": "", "arguments": ""})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["arguments"] += fn["arguments"]
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]
        except httpx.TransportError as exc:
            raise _unreachable(self.base_url, exc) from exc

        tool_calls = []
        for i in sorted(calls):
            c = calls[i]
            if c["name"]:
                tool_calls.append({"id": c["id"] or f"call_{i}", "name": c["name"], "arguments": c["arguments"]})

        used = int(usage.get("completion_tokens") or 0)
        if (finish_reason == "length" and 0 < used < max_tokens * 0.9 and not produced_content
                and not tool_calls and produced_reasoning):
            # Stopped by length well before max_tokens: the context window, not the reply limit, ran out
            # (llama-server: "n_tokens = 32767, truncated = 1").
            raise ModelError(
                "model.context_full",
                f"The context window filled up: the prompt used {usage.get('prompt_tokens', '?')} tokens and the "
                f"reply stopped after {used}, well short of the {max_tokens}-token reply limit.",
                "Start a new chat, or give the model a larger context window (the engine's context size, "
                "and 'Context tokens' in Settings).",
            )
        if not produced_content and not tool_calls and finish_reason == "length" and produced_reasoning:
            # Reasoning models (e.g. Gemma 4) can spend the whole budget thinking, or loop (Qwen4).
            where = ("lower the reasoning effort in LM Studio" if self.server == "LM Studio" else
                     "give the engine a thinking limit (start_args -ReasoningBudget 4096 on the Models page)")
            raise ModelError(
                "model.reasoning_exhausted",
                "The model used its entire token budget on reasoning and gave no answer.",
                f"Raise 'Max response tokens' in Settings, or {where}.",
            )
        if finish_reason == "length" and any(not _is_json(c["arguments"]) for c in tool_calls):
            raise ModelError("model.reply_cut_off",
                             "The reply hit the response token limit while the model was still writing a tool call "
                             "(for example a whole file), so the call was incomplete.", CUT_OFF_HINT)
        yield StreamEvent("done", finish_reason=finish_reason, usage=usage, tool_calls=tool_calls)

    def complete(self, model: str, messages: list[dict[str, Any]], temperature: float | None = 0.2,
                 max_tokens: int = 4096, response_format: dict[str, Any] | None = None,
                 extra: dict[str, Any] | None = None) -> str:
        """Whole reply as one string (reasoning dropped). For planners and other internal calls."""
        parts = [e.text for e in self.stream_chat(model, messages, temperature, max_tokens,
                                                  response_format=response_format, extra=extra) if e.kind == "content"]
        return "".join(parts)

    # -- embeddings -------------------------------------------------------
    def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        try:
            resp = self._client.post(f"{self.base_url}/embeddings", json={"model": model, "input": texts},
                                     timeout=120.0)
        except httpx.TransportError as exc:
            raise _unreachable(self.base_url, exc) from exc
        if resp.status_code != 200:
            raise _http_error(resp.status_code, resp.text, model)
        data = sorted(resp.json().get("data", []), key=lambda d: d.get("index", 0))
        if len(data) != len(texts):
            raise ModelError("model.embed_mismatch", f"Asked for {len(texts)} embeddings, got {len(data)}.")
        return [d["embedding"] for d in data]


@contextlib.contextmanager
def _interprocess_lock(name: str, timeout: float = 900.0):
    """A lock file shared by every ALIAS process on this PC (server and worker)."""
    path = os.path.join(tempfile.gettempdir(), name)
    with open(path, "a+b") as f:
        deadline = time.time() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > deadline:
                    raise ModelError("model.load_busy", "Timed out waiting for another model load to finish.")
                time.sleep(0.2)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _is_json(text: str) -> bool:
    if not text.strip():
        return True                       # a call without arguments
    try:
        json.loads(text)
        return True
    except json.JSONDecodeError:
        return False


def _unreachable(base_url: str, exc: Exception) -> ModelError:
    hint = ("Start LM Studio, open the Developer tab and start the local server (port 1234)."
            if server_name(base_url) == "LM Studio" else
            "Start that engine (for llama.cpp: scripts\\start_llama_server.ps1), or tick 'Start it with ALIAS' "
            "for it under Models > Other engines.")
    return ModelError(
        "model.unreachable",
        f"Could not reach the model server at {base_url} ({type(exc).__name__}).",
        hint,
    )


def _http_error(status: int, body: str, model: str, server: str = "LM Studio") -> ModelError:
    text = body
    try:
        parsed = json.loads(body)
        err = parsed.get("error", parsed)
        text = err.get("message", body) if isinstance(err, dict) else str(err)
    except (json.JSONDecodeError, AttributeError):
        pass
    low = text.lower()
    if "failed to parse tool call arguments" in low:
        # llama-server rejects a tool call whose JSON was cut off at max_tokens (e.g. a whole HTML file).
        return ModelError("model.reply_cut_off",
                          "The reply hit the response token limit while the model was still writing a tool call "
                          "(for example a whole file), so the call was incomplete.", CUT_OFF_HINT)
    if "failed to load model" in low:
        engine_hint = ""
        if "engine" in low or "backend" in low or "llama-server" in low:
            engine_hint = (" LM Studio's selected engine looks broken: open LM Studio > Settings > Runtime "
                           "(or run `lms runtime ls`) and select another llama.cpp CUDA version, then retry.")
        return ModelError(
            "model.load_failed",
            f"LM Studio could not load '{model}': {text}",
            ("Load the model manually in LM Studio to see the full error." + engine_hint).strip(),
        )
    if "no models loaded" in low or "not loaded" in low or "model_not_found" in low or "not found" in low:
        return ModelError(
            "model.not_loaded",
            f"LM Studio could not use model '{model}': {text}",
            "Load the model in LM Studio, or pick a loaded model in the top bar.",
        )
    if "context" in low and ("length" in low or "overflow" in low or "exceed" in low):
        return ModelError(
            "model.context_overflow",
            f"The conversation is too long for the model's context window: {text}",
            "Start a new chat, or load the model with a larger context length in LM Studio.",
        )
    return ModelError("model.http_error", f"{server} returned HTTP {status}: {text[:600]}")
