"""Model management on llama.cpp (alias/llama_models.py): router presets, load/unload/swap, the API.

A fake router (httpx MockTransport) stands in for llama-server in router mode; nothing here starts a
real server or touches the real data folder (each test points the engines at tmp_path).
"""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from alias.config import EngineConfig, LlamaModel, RoleConfig, Settings
from alias.engines import Engines
from alias.llama_models import (Router, check_models, presets_text, qwen4_preset, scan, suggest_id,
                                write_presets)
from alias.llm import ModelError
from alias.runtime import Runtime
from tests.conftest import content_chunks, fake_lmstudio, make_app, parse_sse

URL = "http://127.0.0.1:8080/v1"


class FakeRouter:
    """llama-server in router mode: GET /models, POST /models/load|unload, models_max 1.

    A load shows 'loading' for ``load_polls`` reads of /models, then 'loaded' (or, for names in
    ``broken``, 'unloaded' with failed/exit_code). Loading one model unloads the others first.
    """

    def __init__(self, ids=("qwen4-35b-a3b", "gemma-12b"), load_polls=2, broken=(), busy=0):
        self.busy = busy                       # refuse this many loads: the loaded model is still answering
        self.status = {i: "unloaded" for i in ids}
        self.failed: dict[str, int] = {}
        self.pending: dict[str, int] = {}
        self.load_polls, self.broken = load_polls, set(broken)
        self.posts: list[tuple[str, str]] = []
        self.reloads = 0
        self.up = True

    def _advance(self):
        for model_id, left in list(self.pending.items()):
            if left > 0:
                self.pending[model_id] = left - 1
                continue
            del self.pending[model_id]
            if model_id in self.broken:
                self.status[model_id] = "unloaded"
                self.failed[model_id] = 1
            else:
                self.status[model_id] = "loaded"

    def handler(self, request: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("refused")
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/models" and request.method == "GET":
            if request.url.params.get("reload"):
                self.reloads += 1
            self._advance()
            return httpx.Response(200, json={"data": [
                {"id": i, "status": {"value": s, **({"failed": True, "exit_code": self.failed[i]} if i in self.failed else {})}}
                for i, s in self.status.items()]})
        if path in ("/models/load", "/models/unload"):
            model_id = json.loads(request.content)["model"]
            what = path.rsplit("/", 1)[1]
            self.posts.append((what, model_id))
            if model_id not in self.status:
                return httpx.Response(400, json={"error": {"message": f"model '{model_id}' not found"}})
            if what == "load" and self.status[model_id] in ("loading", "loaded"):
                return httpx.Response(500, json={"error": {"code": 500, "message": "model is already running",
                                                           "type": "server_error"}})
            if what == "load" and self.busy:
                self.busy -= 1
                return httpx.Response(500, json={"error": {"code": 500, "message": "model limit reached, try again later",
                                                           "type": "server_error"}})
            if what == "load":
                for other in self.status:                       # models_max 1: unload the rest first
                    if other != model_id:
                        self.status[other] = "unloaded"
                self.failed.pop(model_id, None)
                self.status[model_id] = "loading"
                self.pending[model_id] = self.load_polls
            else:
                if self.status[model_id] == "unloaded":
                    return httpx.Response(400, json={"error": {"code": 400, "message": "model is not running"}})
                self.status[model_id] = "unloaded"
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    def factory(self):
        transport = httpx.MockTransport(self.handler)
        return lambda base_url: Router(base_url, transport=transport, sleep=lambda s: None)

    def http_get(self, url, timeout=2.0):
        if not self.up:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"status": "ok"})


def router_settings(tmp_path, chat_model="qwen4-35b-a3b"):
    qwen = tmp_path / "models" / "Qwen4-35B-A3B-Q4_K_M.gguf"
    gemma = tmp_path / "models" / "gemma" / "gemma-12b.gguf"
    for f in (qwen, gemma):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"GGUF" + b"\0" * 100)
    (gemma.parent / "mmproj-gemma.gguf").write_bytes(b"GGUF")
    return Settings(
        engines={"llamacpp": EngineConfig(label="llama.cpp", base_url=URL, autostart=True, router=True)},
        llama_models={"qwen4-35b-a3b": qwen4_preset(qwen), "gemma-12b": LlamaModel(path=str(gemma), context=16384)},
        roles={"chat": RoleConfig(model=chat_model, engine="llamacpp")})


def wire(engines: Engines, router: FakeRouter, tmp_path):
    engines.router_factory = router.factory()
    engines.http_get = router.http_get
    engines.marker_dir = tmp_path / "engines"
    engines.launcher = lambda engine_id, cfg, stop=False: (True, "stopped" if stop else "ready")


# ------------------------------------------------------------------ presets and files
def test_qwen4_keeps_its_tuned_options_in_the_presets_file(tmp_path):
    s = router_settings(tmp_path)
    text = presets_text(s.llama_models)
    qwen = text.split("[qwen4-35b-a3b]")[1]
    for line in ("c = 32768", "n-gpu-layers = 999", "n-cpu-moe = 27", "fit = off", "spec-type = draft-mtp",
                 "override-tensor = per_layer_token_embd=CPU", "load-mode = mmap", "lazy-mode = on",
                 "reasoning-budget = 4096", "no-mmproj = true"):
        assert line in qwen, line
    gemma = text.split("[gemma-12b]")[1].split("[")[0]
    assert "c = 16384" in gemma and "n-cpu-moe" not in gemma and "reasoning-budget" not in gemma
    assert "mmproj-gemma.gguf" in gemma and "no-mmproj-offload = true" in gemma      # found next to the model
    assert text.index("[*]") < text.index("[gemma-12b]") and "jinja = true" in text and "version = 1" in text


def test_vision_off_extra_options_and_rejected_options(tmp_path):
    s = router_settings(tmp_path)
    m = s.llama_models["gemma-12b"].model_copy(update={"vision": "off", "extra": {"cache-type-k": "q8_0"}})
    text = presets_text({"gemma-12b": m})
    assert "no-mmproj = true" in text and "mmproj-gemma" not in text and "cache-type-k = q8_0" in text
    for bad in ({"port": "9999"}, {"Bad Key": "x"}, {"temp": "0.5\nport = 1"}, {"models-max": "4"}):
        with pytest.raises(ValueError):
            LlamaModel(path="x.gguf", extra=bad)


def test_presets_are_written_only_when_they_change(tmp_path):
    s = router_settings(tmp_path)
    path = tmp_path / "engines" / "llamacpp_models.ini"
    assert write_presets("llamacpp", s.llama_models, path) is True
    assert write_presets("llamacpp", s.llama_models, path) is False
    s.llama_models["gemma-12b"].context = 8192
    assert write_presets("llamacpp", s.llama_models, path) is True and "c = 8192" in path.read_text(encoding="utf-8")


def test_scan_lists_models_once_without_image_readers(tmp_path):
    root = tmp_path / "lm"
    (root / "pub" / "repo").mkdir(parents=True)
    (root / "pub" / "repo" / "Model-Q4_K_M.gguf").write_bytes(b"x" * 10)
    (root / "pub" / "repo" / "mmproj-F16.gguf").write_bytes(b"x")
    (root / "big").mkdir()
    for i in (1, 2, 3):
        (root / "big" / f"Huge-Q2-{i:05d}-of-00003.gguf").write_bytes(b"x" * 1000)
    found = {f["file"]: f for f in scan(root)}
    assert set(found) == {"Model-Q4_K_M.gguf", "Huge-Q2-00001-of-00003.gguf"}
    assert found["Model-Q4_K_M.gguf"]["vision"].endswith("mmproj-F16.gguf") and found["Model-Q4_K_M.gguf"]["folder"] == "pub/repo"
    assert found["Huge-Q2-00001-of-00003.gguf"]["suggested_id"] == "huge-q2"
    assert found["Huge-Q2-00001-of-00003.gguf"]["size_gib"] == round(3000 / 1024 ** 3, 2)
    assert found["Model-Q4_K_M.gguf"]["writing"] is True                 # just written: maybe still downloading
    import os
    old = (root / "pub" / "repo" / "Model-Q4_K_M.gguf")
    os.utime(old, (old.stat().st_atime, old.stat().st_mtime - 600))
    assert {f["file"]: f for f in scan(root)}["Model-Q4_K_M.gguf"]["writing"] is False
    assert suggest_id("gemma-4-26B-A4B-heretic-APEX-I-Balanced.gguf") == "gemma-4-26b-a4b-heretic-apex-i-balanced"
    assert scan(tmp_path / "missing") == []


def test_roles_cant_be_left_on_a_removed_model(tmp_path):
    s = router_settings(tmp_path)
    left = {"gemma-12b": s.llama_models["gemma-12b"]}
    assert check_models(left, s) == ["the chat role still uses 'qwen4-35b-a3b'"]
    assert check_models({"Bad Name": s.llama_models["gemma-12b"], **s.llama_models}, s)[0].startswith("'Bad Name'")


# ------------------------------------------------------------------ loading through the router
def test_load_waits_until_loaded_and_skips_a_loaded_model():
    fake = FakeRouter(load_polls=3)
    r = fake.factory()(URL)
    r.load("gemma-12b")
    assert fake.status == {"qwen4-35b-a3b": "unloaded", "gemma-12b": "loaded"} and fake.posts == [("load", "gemma-12b")]
    r.load("gemma-12b")
    assert len(fake.posts) == 1                                  # already loaded: no second request
    r.load("qwen4-35b-a3b")                                      # the swap: gemma goes out first
    assert fake.status == {"qwen4-35b-a3b": "loaded", "gemma-12b": "unloaded"}


def test_a_load_waits_while_the_loaded_model_is_busy():
    """Seen live: the router refuses a swap ("model limit reached") while the other model answers."""
    fake = FakeRouter(busy=3)
    fake.status["gemma-12b"] = "loaded"
    r = fake.factory()(URL)
    r.load("qwen4-35b-a3b")
    assert fake.status == {"qwen4-35b-a3b": "loaded", "gemma-12b": "unloaded"} and len(fake.posts) == 4
    fake.status["gemma-12b"] = "loading"                        # seen live: two loads of the same model at once
    r.start_load("gemma-12b")                                   # "already running" is not an error
    fake.status["gemma-12b"] = "unloaded"
    fake.busy = 10 ** 6
    with pytest.raises(ModelError) as exc:
        r.load("gemma-12b", timeout=0.05)
    assert exc.value.code == "model.busy" and "still busy" in exc.value.message


def test_a_failed_or_unknown_load_is_a_clear_error():
    fake = FakeRouter(broken={"gemma-12b"})
    r = fake.factory()(URL)
    with pytest.raises(ModelError) as exc:
        r.load("gemma-12b")
    assert exc.value.code == "model.load_failed" and "exit code 1" in exc.value.message and "llama_server.log" in exc.value.hint
    with pytest.raises(ModelError) as exc:
        r.load("nope")
    assert exc.value.code == "model.not_found" and fake.posts == [("load", "gemma-12b")]


def test_runtime_ensure_loads_the_roles_model_with_its_own_context(tmp_path):
    fake, s = FakeRouter(), router_settings(tmp_path, chat_model="gemma-12b")
    rt = Runtime(lambda: s)
    wire(rt.engines, fake, tmp_path)
    target = rt.resolve("chat")
    assert target.router and target.config.context_length == 16384       # the model's context, not the role's
    assert rt.resolve("coder").request_model == "gemma-12b"              # roles without a model follow chat
    assert rt.ensure(target) == "gemma-12b" and fake.status["gemma-12b"] == "loaded"
    state = rt.llama_state()
    assert state["models"]["gemma-12b"]["status"] == "loaded" and "chat" in state["models"]["gemma-12b"]["roles"]
    assert state["models"]["gemma-12b"]["vision_file"].endswith("mmproj-gemma.gguf")
    assert state["models"]["qwen4-35b-a3b"]["status"] == "unloaded" and state["engines"]["llamacpp"]["up"]


def test_sync_presets_makes_a_running_router_reread_them(tmp_path):
    fake, s = FakeRouter(), router_settings(tmp_path)
    eng = Engines(lambda: s)
    wire(eng, fake, tmp_path)
    assert eng.sync_presets() == ["llamacpp"] and fake.reloads == 1
    assert eng.sync_presets() == [] and fake.reloads == 1               # unchanged: no reload
    assert "[gemma-12b]" in eng.presets_file("llamacpp").read_text(encoding="utf-8")


def test_a_router_start_writes_the_presets_first(tmp_path):
    fake, s = FakeRouter(), router_settings(tmp_path)
    fake.up = False
    seen = []
    eng = Engines(lambda: s)
    wire(eng, fake, tmp_path)

    def launcher(engine_id, cfg, stop=False):
        seen.append((cfg.router, eng.presets_file(engine_id).exists()))
        fake.up = True
        return True, "ready"
    eng.launcher = launcher
    eng.ensure_running("llamacpp")
    assert seen == [(True, True)] and eng.state("llamacpp")["state"] == "ready"
    ok, _ = eng.stop("llamacpp")
    assert ok and eng.state("llamacpp")["state"] == "stopped" and eng.started_by_alias() == []


def test_the_real_launcher_starts_a_router_without_a_model(tmp_path, monkeypatch):
    import subprocess

    import alias.engines as engines
    calls = []
    monkeypatch.setenv("ALIAS_ENGINE_AUTOSTART", "")
    monkeypatch.setattr(engines, "logs_dir", lambda: tmp_path)
    monkeypatch.setattr(engines.subprocess, "run", lambda args, **kw: calls.append(args) or subprocess.CompletedProcess(args, 0))
    cfg = EngineConfig(base_url=URL, autostart=True, router=True, models_max=2, start_args="-CpuMoe 27")
    ok, _ = engines.script_launcher("llamacpp", cfg)
    args = calls[0]
    assert ok and "-Presets" in args and args[args.index("-ModelsMax") + 1] == "2" and "-CpuMoe" not in args
    assert args[args.index("-Presets") + 1].endswith("llamacpp_models.ini") and args[args.index("-Port") + 1] == "8080"


# ------------------------------------------------------------------ the Models page API
@pytest.fixture
def api(store, settings_box, tmp_path, monkeypatch):
    fake = FakeRouter()
    settings_box["settings"] = router_settings(tmp_path)
    transport, seen = fake_lmstudio(models=("qwen4-35b-a3b", "gemma-12b"), script=[content_chunks("Hi from Gemma.")])
    app = make_app(store, settings_box, transport, tmp_path)
    wire(app.state.core.runtime.engines, fake, tmp_path)
    lm = tmp_path / "lmstudio"
    (lm / "mudler" / "gemma-26b").mkdir(parents=True)
    (lm / "mudler" / "gemma-26b" / "gemma-26b-APEX.gguf").write_bytes(b"GGUF")
    (lm / "mudler" / "gemma-26b" / "mmproj.gguf").write_bytes(b"GGUF")
    import alias.server as server
    monkeypatch.setattr(server, "lmstudio_folder", lambda: lm)
    return TestClient(app), fake, settings_box, seen, lm


def test_add_load_swap_and_unload_from_the_models_page(api):
    c, fake, box, _, lm = api
    lib = c.get("/api/runtime/llama/library").json()
    assert lib["folder"] == str(lm) and [f["suggested_id"] for f in lib["files"]] == ["gemma-26b-apex"]
    path = lib["files"][0]["path"]
    state = c.post("/api/runtime/llama/add", json={"path": path, "id": "gemma-26b"}).json()
    assert state["models"]["gemma-26b"]["cpu_moe"] == -1 and state["models"]["gemma-26b"]["vision_file"].endswith("mmproj.gguf")
    assert c.post("/api/runtime/llama/add", json={"path": path, "id": "again"}).status_code == 422      # same file twice
    assert c.post("/api/runtime/llama/add", json={"path": str(lm / "nope.gguf"), "id": "x"}).status_code == 422
    assert c.get("/api/runtime/llama/library").json()["files"][0]["added_as"] == "gemma-26b"
    fake.status["gemma-26b"] = "unloaded"                       # the router re-read its presets

    rt = c.app.state.core.runtime

    def settle():
        for t in list(rt._llama_loads.values()):
            t.join(5)

    assert c.post("/api/runtime/llama/qwen4-35b-a3b/load").status_code == 200     # runs in the background
    settle()
    assert ("load", "qwen4-35b-a3b") in fake.posts and fake.status["qwen4-35b-a3b"] == "loaded"
    fake.busy = 2                                               # gemma's load waits for the busy model
    c.post("/api/runtime/llama/gemma-12b/load")
    settle()
    assert fake.status == {**fake.status, "qwen4-35b-a3b": "unloaded", "gemma-12b": "loaded"}
    assert c.get("/api/runtime/llama").json()["models"]["gemma-12b"]["error"] is None
    fake.broken = {"qwen4-35b-a3b"}
    c.post("/api/runtime/llama/qwen4-35b-a3b/load")
    settle()
    m = c.get("/api/runtime/llama").json()["models"]["qwen4-35b-a3b"]
    assert m["failed"] and "exit code 1" in m["error"] and not m["pending"]
    assert c.post("/api/runtime/llama/gemma-12b/unload").status_code == 200      # not loaded: nothing to do
    assert fake.status["gemma-12b"] == "unloaded"
    assert c.post("/api/runtime/llama/nope/load").status_code == 404


def test_settings_save_without_restart_and_protect_used_models(api):
    c, fake, box, _, _ = api
    models = {k: v.model_dump() for k, v in box["settings"].llama_models.items()}
    models["gemma-12b"]["context"] = 8192
    state = c.put("/api/runtime/llama/models", json={"models": models}).json()
    assert state["models"]["gemma-12b"]["context"] == 8192 and fake.reloads == 1      # the router re-read them
    del models["qwen4-35b-a3b"]
    r = c.put("/api/runtime/llama/models", json={"models": models})
    assert r.status_code == 422 and "chat role still uses" in r.json()["detail"]
    general = c.get("/api/settings").json()
    general["llama_models"] = {}
    c.put("/api/settings", json=general)                        # the Settings dialog can't wipe them
    assert "qwen4-35b-a3b" in box["settings"].llama_models


def test_picking_a_chat_model_swaps_it_in_for_the_next_message(api):
    c, fake, box, seen, _ = api
    status = c.get("/api/status").json()
    assert status["engine_router"] and status["router_models"] == ["gemma-12b", "qwen4-35b-a3b"]
    assert status["model"] == "qwen4-35b-a3b" and status["model_state"] == "unloaded"
    roles = {"chat": {"model": "gemma-12b", "engine": "llamacpp"}}
    assert c.put("/api/runtime/roles", json={"roles": roles, "force": True}).status_code == 200
    cid = c.post("/api/conversations", json={}).json()["id"]
    events = parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": "hello"}).text)
    assert events[-1][1]["message"]["content"] == "Hi from Gemma."
    assert seen[0]["model"] == "gemma-12b" and fake.status["gemma-12b"] == "loaded"      # loaded before the request
    assert c.get("/api/status").json()["model_state"] == "loaded"


def test_engine_stop_and_restart_without_restarting_alias(api):
    c, fake, box, _, _ = api
    eng = c.app.state.core.runtime.engines
    calls = []
    eng.launcher = lambda engine_id, cfg, stop=False: calls.append(stop) or (True, "ok")
    assert c.post("/api/runtime/engines/llamacpp/stop").json()["state"]["state"] == "stopped"
    assert c.post("/api/runtime/engines/llamacpp/restart").status_code == 200
    assert calls[:2] == [True, True]                            # stop, then restart's stop (start runs in the background)
    assert c.post("/api/runtime/engines/llamacpp/explode").status_code == 404
    assert c.post("/api/runtime/engines/nope/stop").status_code == 404


def test_turning_on_model_switching_moves_qwen4_over(store, settings_box, tmp_path, monkeypatch):
    lm = tmp_path / "lmstudio"
    qwen = lm / "lmstudio-community" / "Qwen4-35B-A3B-GGUF" / "Qwen4-35B-A3B-Q4_K_M.gguf"
    qwen.parent.mkdir(parents=True)
    qwen.write_bytes(b"GGUF")
    settings_box["settings"] = Settings(
        engines={"llamacpp": EngineConfig(label="llama.cpp", base_url=URL, autostart=True)},
        roles={"chat": RoleConfig(model="qwen4-35b-a3b", engine="llamacpp", context_length=32768)})
    transport, _ = fake_lmstudio()
    app = make_app(store, settings_box, transport, tmp_path)
    fake = FakeRouter(ids=())
    wire(app.state.core.runtime.engines, fake, tmp_path)
    import alias.server as server
    monkeypatch.setattr(server, "lmstudio_folder", lambda: lm)
    c = TestClient(app)
    out = c.post("/api/runtime/llama/enable/llamacpp").json()
    s = settings_box["settings"]
    assert s.engines["llamacpp"].router and out["restart_needed"] is True          # it was running single-model
    q = s.llama_models["qwen4-35b-a3b"]
    assert (q.path, q.cpu_moe, q.mtp, q.engram_ssd, q.reasoning_budget) == (str(qwen), 27, True, True, 4096)
    assert "[qwen4-35b-a3b]" in (tmp_path / "engines" / "llamacpp_models.ini").read_text(encoding="utf-8")
    # an engine whose role uses a model ALIAS can't place stays as it is
    settings_box["settings"] = Settings(engines={"other": EngineConfig(base_url=URL, autostart=True)},
                                        roles={"chat": RoleConfig(model="mystery", engine="other")})
    r = c.post("/api/runtime/llama/enable/other")
    assert r.status_code == 422 and "mystery" in r.json()["detail"] and not settings_box["settings"].engines["other"].router


def test_saving_engines_keeps_router_mode_and_flags_a_restart(api):
    c, fake, box, _, _ = api
    body = {"engines": {"llamacpp": {"label": "llama.cpp", "base_url": URL, "autostart": True, "router": False}}}
    saved = c.put("/api/runtime/engines", json=body).json()
    assert saved["llamacpp"]["restart_needed"] is True and not box["settings"].engines["llamacpp"].router
    body["engines"]["llamacpp"]["router"] = True
    assert c.put("/api/runtime/engines", json=body).json()["llamacpp"]["router"] is True
