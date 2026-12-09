import json
import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["ALIAS_LMS_PATH"] = "none"      # tests must never drive the real LM Studio CLI on this PC
os.environ["ALIAS_REA"] = "none"           # ...nor the real REA install (tests use a fake REA explicitly)
os.environ["ALIAS_ENGINE_AUTOSTART"] = "none"   # ...nor start llama-server (tests use a fake launcher)

from alias.config import Settings  # noqa: E402
from alias.db import Store  # noqa: E402
from alias.llm import ModelClient  # noqa: E402


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "test.sqlite3")
    yield s
    s.close()


def sse_body(chunks: list[dict]) -> bytes:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks] + ["data: [DONE]\n\n"]
    return "".join(lines).encode()


def text_chunks(reply: str) -> list[dict]:
    return ([{"choices": [{"delta": {"content": w}}]} for w in reply.split(" ")]
            + [{"choices": [{"delta": {}, "finish_reason": "stop"}]},
               {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}])


def content_chunks(text: str) -> list[dict]:
    """The whole reply as one content chunk (keeps spaces, e.g. for JSON plans)."""
    return [{"choices": [{"delta": {"content": text}}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]}]


# A toy "meaning" space: words map to concepts, so paraphrases land on the same vector.
CONCEPTS = {
    "car": 0, "vehicle": 0, "automobile": 0, "bmw": 0, "e46": 0,
    "ecu": 1, "controller": 1, "ms43": 1, "engine": 1, "computer": 1,
    "cable": 2, "adapter": 2, "dcan": 2, "interface": 2,
    "synth": 3, "synthesizer": 3, "juno": 3, "keyboard": 3,
    "garden": 4, "tomato": 4, "plants": 4,
}


def concept_vector(text: str, dims: int = 8) -> list[float]:
    import re as _re
    vec = [0.0] * dims
    for w in _re.findall(r"[a-z0-9]+", text.lower().replace("search_query:", "").replace("search_document:", "")):
        if w in CONCEPTS:
            vec[CONCEPTS[w]] += 1.0
    vec[dims - 1] += 0.05                     # tiny shared component so no vector is all zeros
    return vec


class FakeEmbedder:
    """Stands in for alias.embeddings.Embedder without LM Studio."""

    def __init__(self, model_name="fake-embed", fail=False):
        self.name, self.fail, self.calls, self.last_error = model_name, fail, 0, None

    def model(self):
        return self.name

    def available(self):
        return True

    def embed(self, texts):
        from alias.embeddings import normalize
        from alias.llm import ModelError
        import numpy as np
        self.calls += 1
        if self.fail:
            raise ModelError("model.unreachable", "embedding server down")
        return normalize(np.asarray([concept_vector(t) for t in texts], dtype=np.float32))


def tool_call_chunks(name: str, args: dict | str, call_id: str = "call_1") -> list[dict]:
    """A streamed tool call, split across chunks the way LM Studio sends it."""
    raw = args if isinstance(args, str) else json.dumps(args)
    half = len(raw) // 2
    return [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": call_id, "type": "function",
                                                "function": {"name": name, "arguments": raw[:half]}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": raw[half:]}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]


def fake_lmstudio(models=("google/gemma-4-12b-qat",), reply="Hello there.", status=200, error_body=None,
                  chunks=None, script=None, embeddings=False, tool_trained=None):
    """An httpx transport that imitates LM Studio's OpenAI-compatible API.

    ``script`` is a list of chunk lists, one per chat request, used in order;
    after it runs out, the plain ``reply`` is streamed. A script item that is an
    ``httpx.Response`` is returned as-is (e.g. an HTTP error for one request).
    ``tool_trained``: True/False makes /api/v1/models report the models'
    ``trained_for_tool_use`` capability (None: that endpoint lists nothing).
    """
    seen: list[dict] = []
    queue = list(script or [])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/v1/models"):
            if tool_trained is None:
                return httpx.Response(200, json={"models": []})
            return httpx.Response(200, json={"models": [{"key": m, "type": "llm", "display_name": m, "size_bytes": 0,
                                                         "capabilities": {"trained_for_tool_use": tool_trained}}
                                                        for m in models]})
        if request.url.path.endswith("/api/v0/models"):
            return httpx.Response(200, json={"data": [{"id": m, "state": "not-loaded"} for m in models]})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m} for m in models]})
        if request.url.path.endswith("/embeddings"):
            if not embeddings:
                return httpx.Response(404, json={"error": {"message": "model_not_found"}})
            texts = json.loads(request.content)["input"]
            return httpx.Response(200, json={"data": [{"index": i, "embedding": concept_vector(t)}
                                                      for i, t in enumerate(texts)]})
        if request.url.path.endswith("/chat/completions"):
            seen.append(json.loads(request.content))
            if status != 200:
                return httpx.Response(status, json=error_body or {"error": {"message": "boom"}})
            if queue:
                body = queue.pop(0)
                if isinstance(body, httpx.Response):
                    return body
            else:
                body = chunks if chunks is not None else text_chunks(reply)
            return httpx.Response(200, content=sse_body(body), headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    return transport, seen


@pytest.fixture
def settings_box():
    box = {"settings": Settings()}
    return box


def make_app(store, settings_box, transport, data_root, git_exe=None, rea=None):
    from alias.server import create_app

    def get_settings():
        return settings_box["settings"]

    def put_settings(s):
        settings_box["settings"] = s
        return s

    def fake_trash(path):                     # never the real Recycle Bin in tests
        import shutil
        shutil.rmtree(path) if Path(path).is_dir() else Path(path).unlink()
        return True

    return create_app(store, Path(data_root), get_settings, put_settings,
                      lambda url: ModelClient(url, transport=transport), git_exe=git_exe,
                      extra_hosts=("testserver",), rea=rea, trash=fake_trash)


FAKE_REA = Path(__file__).with_name("fake_rea.py")


@pytest.fixture
def fake_rea(store, tmp_path, settings_box, monkeypatch):
    """An alias.rea.Rea that runs tests/fake_rea.py instead of REA. No engines unless a test adds one
    under ``rea.engines_dir``. Every REA call is logged; ``rea.calls()`` reads the log."""
    from alias.rea import Rea
    log = tmp_path / "fake_rea.log"
    monkeypatch.setenv("FAKE_REA_LOG", str(log))
    rea = Rea(store, tmp_path, lambda: settings_box["settings"], command=[sys.executable, "-I", str(FAKE_REA)],
              engines_dir=tmp_path / "engines", session_log=tmp_path / "rea_session.log")
    rea.java_roots = [rea.engines_dir]         # never this PC's real JDKs
    rea.calls = lambda: [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    yield rea
    rea.sessions.close()                       # the fake MCP session process, if a test started one


def add_fake_ghidra(rea) -> Path:
    """A folder that looks like a Ghidra install (enough for Rea.ghidra_dir)."""
    root = rea.engines_dir / "ghidra_12.2_PUBLIC"
    (root / "support").mkdir(parents=True, exist_ok=True)
    (root / "support" / "analyzeHeadless.bat").write_text("@echo off\n", encoding="utf-8")
    return root


def parse_sse(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.strip().split("\n\n"):
        event, data = "message", ""
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        out.append((event, json.loads(data)))
    return out
