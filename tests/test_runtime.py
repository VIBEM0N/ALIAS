"""Hardware profile, model roles and placement (alias.hardware / alias.runtime, SPEC §6e.10).

A fake ``lms`` CLI and fake GPUs stand in for LM Studio and nvidia-smi, so one GPU,
two GPUs and other engines can all be simulated.
"""

import json
import subprocess

import httpx
import pytest

from alias.config import EngineConfig, RoleConfig, Settings
from alias.hardware import Hardware, parse_gpus
from alias.llm import ModelClient, ModelError
from alias.runtime import Runtime, parse_estimate
from tests.conftest import fake_lmstudio, make_app, parse_sse, text_chunks

GEMMA = "google/gemma-4-12b-qat"
CODER = "qwen2.5-coder-14b-instruct"

ESTIMATE = """Estimated GPU Memory:   {gpu:.2f} GiB
Estimated Total Memory: {total:.2f} GiB

Estimate: This model may be loaded based on your resource guardrails settings."""


def gpu(index=0, total_gib=12.0, free_gib=12.0, name="NVIDIA GeForce RTX 5070"):
    return {"index": index, "name": name, "vendor": "nvidia", "vram_total_gib": total_gib,
            "vram_used_gib": round(total_gib - free_gib, 2), "vram_free_gib": free_gib, "utilization_pct": 0.0}


class FakeLms:
    """Imitates `lms ps --json`, `lms load` (with --estimate-only) and `lms unload`."""

    def __init__(self, sizes=None):
        self.sizes = sizes or {GEMMA: 7.0, CODER: 8.5}     # GiB on the GPU at the default context
        self.loaded: list[dict] = []
        self.calls: list[list[str]] = []

    def gib(self, key, args):
        base = self.sizes.get(key, 5.0)
        if "--context-length" in args:
            base += int(args[args.index("--context-length") + 1]) / 16384      # 1 GiB per 16K of KV cache
        if "--gpu" in args and args[args.index("--gpu") + 1] not in ("max",):
            share = args[args.index("--gpu") + 1]
            base *= 0.0 if share == "off" else float(share)
        return base

    def __call__(self, cmd, **kwargs):
        args = cmd[1:]
        self.calls.append(args)
        if args[:2] == ["ps", "--json"]:
            out = [{"identifier": m["identifier"], "modelKey": m["key"], "type": "llm", "contextLength": m["ctx"],
                    "maxContextLength": 262144, "sizeBytes": int(m["gib"] * 1024 ** 3), "parallel": 4,
                    "ttlMs": None, "status": "idle"} for m in self.loaded]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")
        if args[0] == "load":
            key = args[1]
            if "--estimate-only" in args:
                g = self.gib(key, args)
                return subprocess.CompletedProcess(cmd, 0, ESTIMATE.format(gpu=g, total=max(g, self.sizes.get(key, 5))),
                                                   f"Model: {key}\n")
            ident = args[args.index("--identifier") + 1]
            ctx = int(args[args.index("--context-length") + 1]) if "--context-length" in args else 4096
            self.loaded.append({"identifier": ident, "key": key, "ctx": ctx, "gib": self.gib(key, args)})
            return subprocess.CompletedProcess(cmd, 0, f"Model loaded: {ident}", "")
        if args[0] == "unload":
            before = len(self.loaded)
            self.loaded = [m for m in self.loaded if m["identifier"] != args[1]]
            return subprocess.CompletedProcess(cmd, 0 if len(self.loaded) < before else 1, "", "not loaded")
        return subprocess.CompletedProcess(cmd, 1, "", "unknown command")


@pytest.fixture
def lms_file(tmp_path, monkeypatch):
    exe = tmp_path / "lms.exe"
    exe.write_text("fake")
    monkeypatch.setenv("ALIAS_LMS_PATH", str(exe))
    return exe


def runtime_for(settings, gpus, lms=None):
    box = {"settings": settings}
    return Runtime(lambda: box["settings"], Hardware(gpus=lambda: gpus), runner=lms or FakeLms()), box


# ---------------------------------------------------------------- parsing
def test_parse_estimate_and_gpus():
    est = parse_estimate(ESTIMATE.format(gpu=11.84, total=11.84))
    assert est == {"gpu_gib": 11.84, "total_gib": 11.84,
                   "note": "This model may be loaded based on your resource guardrails settings."}
    assert parse_estimate("Estimated GPU Memory: 512 MiB")["gpu_gib"] == 0.5
    gpus = parse_gpus("0, NVIDIA GeForce RTX 5070, 12227, 11500, 727, 3\n1, NVIDIA GeForce RTX 3060, 12288, 0, 12288, 0\n")
    assert [g["name"] for g in gpus] == ["NVIDIA GeForce RTX 5070", "NVIDIA GeForce RTX 3060"]
    assert gpus[0]["vram_free_gib"] == 0.71 and gpus[1]["utilization_pct"] == 0.0
    prof = Hardware(gpus=lambda: gpus).profile()
    assert prof["vram_total_gib"] == pytest.approx(23.94, abs=0.01) and len(prof["gpus"]) == 2
    assert Hardware(gpus=lambda: []).profile()["vram_total_gib"] == 0


# ---------------------------------------------------------------- roles
def test_roles_share_chat_instance_unless_placed():
    s = Settings(roles={"planner": RoleConfig(context_length=32768, reasoning="none"),
                        "coder": RoleConfig(model=CODER), "vision": RoleConfig(reasoning="low")})
    rt, _ = runtime_for(s, [gpu()])
    chat, planner, coder, vision = (rt.resolve(r) for r in ("chat", "planner", "coder", "vision"))
    assert chat.request_model == GEMMA and chat.extra == {}
    assert planner.request_model == f"{GEMMA}#planner" and planner.extra == {"reasoning_effort": "none"}
    assert coder.request_model == CODER and coder.model_key == CODER
    assert vision.request_model == GEMMA and vision.extra == {"reasoning_effort": "low"}   # shares chat's instance
    emb = rt.resolve("embedding")
    assert emb.model_key == s.embedding_model and emb.managed


def test_role_on_another_engine():
    s = Settings(engines={"llama": EngineConfig(label="llama-server 2 GPUs", base_url="http://127.0.0.1:8080/v1/")},
                 roles={"rea": RoleConfig(model="big-moe", engine="llama"), "coder": RoleConfig(engine="gone")})
    rt, _ = runtime_for(s, [gpu()])
    rea = rt.resolve("rea")
    assert rea.base_url == "http://127.0.0.1:8080/v1" and not rea.managed and rea.request_model == "big-moe"
    assert rt.ensure(rea) == "big-moe"                       # ALIAS never loads models on other engines
    with pytest.raises(ModelError) as exc:
        rt.resolve("coder")
    assert exc.value.code == "runtime.no_engine"
    assert any(r.get("error") for r in rt.roles())


def test_roles_without_a_model_follow_chat_to_its_engine():
    s = Settings(engines={"llamacpp": EngineConfig(base_url="http://127.0.0.1:8080/v1")},
                 roles={"chat": RoleConfig(model="qwen4-35b-a3b", engine="llamacpp", context_length=32768),
                        "coder": RoleConfig(reasoning="low"), "vision": RoleConfig(model="gemma-vision")})
    rt, _ = runtime_for(s, [gpu()])
    for role in ("planner", "coder", "rea"):
        t = rt.resolve(role)
        assert (t.engine, t.base_url, t.request_model, t.managed) == ("llamacpp", "http://127.0.0.1:8080/v1",
                                                                      "qwen4-35b-a3b", False)
        assert t.config.context_length == 32768
    assert rt.resolve("coder").extra == {"reasoning_effort": "low"}
    assert rt.resolve("vision").engine == "lmstudio" and rt.resolve("vision").managed     # its own model stays put
    assert rt.resolve("embedding").engine == "lmstudio"


# ---------------------------------------------------------------- loading
def test_ensure_loads_with_placement_and_reuses(lms_file):
    lms = FakeLms()
    s = Settings(roles={"planner": RoleConfig(context_length=32768, gpu="0.5", ttl_s=600)})
    rt, _ = runtime_for(s, [gpu(free_gib=11.0)], lms)
    planner = rt.resolve("planner")
    assert rt.ensure(planner) == f"{GEMMA}#planner"
    load = next(a for a in lms.calls if a[0] == "load" and "--estimate-only" not in a)
    assert load == ["load", GEMMA, "--identifier", f"{GEMMA}#planner", "-y", "--context-length", "32768",
                    "--gpu", "0.5", "--ttl", "600"]
    n = len(lms.calls)
    assert rt.ensure(planner) == f"{GEMMA}#planner"
    assert not any(a[0] == "load" for a in lms.calls[n:])     # already loaded as configured

    # Changing the context reloads that instance (and only that one).
    s.roles["planner"] = RoleConfig(context_length=65536, gpu="0.5")
    rt.ensure(rt.resolve("planner"))
    assert ["unload", f"{GEMMA}#planner"] in lms.calls
    assert [m["ctx"] for m in lms.loaded] == [65536]


def test_ensure_refuses_when_gpu_is_full(lms_file):
    lms = FakeLms()
    rt, _ = runtime_for(Settings(roles={"coder": RoleConfig(model=CODER)}), [gpu(free_gib=3.0)], lms)
    with pytest.raises(ModelError) as exc:
        rt.ensure(rt.resolve("coder"))
    assert exc.value.code == "runtime.no_room"
    assert "8.5 GiB" in exc.value.message and "GPU offload" in exc.value.hint
    assert not lms.loaded


def test_budget_one_gpu_vs_two(lms_file):
    roles = {"coder": RoleConfig(model=CODER), "planner": RoleConfig(context_length=16384)}
    rt, _ = runtime_for(Settings(roles=roles), [gpu()])
    report = rt.budget(Settings(roles=roles))
    # chat (7) + planner (7 + 1) + coder (8.5) = 23.5 GiB > 11.6 usable
    assert not report["ok"] and report["checked"]
    assert report["gpu_needed_gib"] == pytest.approx(23.5)
    assert "23.5 GiB" in report["reason"] and report["suggestion"]
    two, _ = runtime_for(Settings(roles=roles), [gpu(0, 12, 12), gpu(1, 16, 16, "RTX 4060 Ti")])
    assert two.budget(Settings(roles=roles))["ok"]            # 23.5 <= 27.6 over both GPUs
    # Rarely used roles can stay out of the budget.
    lean = {"coder": RoleConfig(model=CODER, keep_loaded=False, ttl_s=300)}
    assert rt.budget(Settings(roles=lean))["ok"]


def test_budget_counts_the_context_a_model_is_loaded_with(lms_file):
    lms = FakeLms()
    lms.loaded.append({"identifier": GEMMA, "key": GEMMA, "ctx": 81920, "gib": 12.0})   # user loaded it with 80K
    rt, _ = runtime_for(Settings(), [gpu()], lms)
    report = rt.budget(Settings())
    assert report["instances"][0]["config"]["context_length"] == 81920
    assert report["gpu_needed_gib"] == pytest.approx(12.0) and not report["ok"]    # 7 + 5 GiB of KV cache


def test_without_cli_falls_back_to_rest_load():
    transport, seen = fake_lmstudio()
    loads = []

    def handler(request):
        if request.url.path.endswith("/api/v1/models/load"):
            loads.append(json.loads(request.content))
            return httpx.Response(200, json={"status": "loaded"})
        return transport.handle_request(request)

    rt = Runtime(lambda: Settings(), Hardware(gpus=lambda: []))
    client = ModelClient("http://127.0.0.1:1234/v1", transport=httpx.MockTransport(handler))
    assert rt.ensure(rt.resolve("chat"), client) == GEMMA
    assert loads == [{"model": GEMMA}]
    assert rt.budget(Settings())["checked"] is False


# ---------------------------------------------------------------- API + agent
def test_runtime_api_refuses_roles_that_do_not_fit(store, settings_box, tmp_path, lms_file):
    from fastapi.testclient import TestClient
    transport, _ = fake_lmstudio()
    rt = Runtime(lambda: settings_box["settings"], Hardware(gpus=lambda: [gpu()]), runner=FakeLms())
    from alias.server import create_app
    app = create_app(store, tmp_path, lambda: settings_box["settings"],
                     lambda s: settings_box.__setitem__("settings", s) or s,
                     lambda url: ModelClient(url, transport=transport), git_exe=None,
                     extra_hosts=("testserver",), runtime=rt)
    c = TestClient(app)
    hw = c.get("/api/hardware").json()
    assert hw["gpus"][0]["name"] == "NVIDIA GeForce RTX 5070" and hw["vram_total_gib"] == 12.0
    state = c.get("/api/runtime").json()
    assert state["lms"] and {r["role"] for r in state["roles"]} >= {"chat", "planner", "coder", "embedding", "rea"}

    too_big = {"roles": {"coder": {"model": CODER}, "planner": {"context_length": 16384}}}
    r = c.put("/api/runtime/roles", json=too_big)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "runtime.over_budget"
    assert settings_box["settings"].roles == {}
    assert c.put("/api/runtime/roles", json={**too_big, "force": True}).status_code == 200
    assert set(settings_box["settings"].roles) == {"coder", "planner"}
    assert c.put("/api/runtime/roles", json={"roles": {"wizard": {}}}).status_code == 422

    # The general settings form can't wipe roles.
    body = settings_box["settings"].model_dump()
    body["roles"] = {}
    c.put("/api/settings", json=body)
    assert set(settings_box["settings"].roles) == {"coder", "planner"}

    est = c.post("/api/runtime/estimate", json={"role": "planner"}).json()
    assert est["instance"] == f"{GEMMA}#planner" and est["gpu_gib"] == pytest.approx(8.0)
    loaded = c.post("/api/runtime/load", json={"role": "planner"}).json()
    assert [i["identifier"] for i in loaded["instances"]] == [f"{GEMMA}#planner"]
    assert c.post("/api/runtime/unload", json={"identifier": f"{GEMMA}#planner"}).json()["instances"] == []
    r = c.put("/api/runtime/engines", json={"engines": {"Bad Id": {"base_url": "http://127.0.0.1:8080/v1"}}})
    assert r.status_code == 422
    saved = c.put("/api/runtime/engines", json={"engines": {
        "llama": {"base_url": "http://127.0.0.1:8080/v1"}, "lan": {"base_url": "http://192.168.1.20:8080/v1"}}}).json()
    assert saved["llama"]["local"] is True and saved["lan"]["local"] is False      # the UI warns about "lan"


def test_chat_uses_role_engine_and_reasoning(store, settings_box, tmp_path):
    from fastapi.testclient import TestClient
    hosts = []
    transport, seen = fake_lmstudio(script=[text_chunks("from llama")])

    def handler(request):
        if request.url.path.endswith("/chat/completions"):
            hosts.append(request.url.port)
        return transport.handle_request(request)

    settings_box["settings"] = Settings(
        engines={"llama": EngineConfig(base_url="http://127.0.0.1:8080/v1")},
        roles={"chat": RoleConfig(model="local-moe", engine="llama", reasoning="none")})
    c = TestClient(make_app(store, settings_box, httpx.MockTransport(handler), tmp_path))
    cid = c.post("/api/conversations").json()["id"]
    events = parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": "hi"}).text)
    done = [d for e, d in events if e == "done"][0]
    assert done["message"]["meta"]["model"] == "local-moe"
    assert "tokens_per_s" in done["message"]["meta"]       # None here: a mocked reply is too fast to time
    from alias.agent import LoopOutcome
    o = LoopOutcome(usage={"prompt_tokens": 900, "completion_tokens": 240}, model_s=4.0)
    assert o.tokens_per_s() == 60.0 and LoopOutcome().tokens_per_s() is None
    assert seen[0]["model"] == "local-moe" and seen[0]["reasoning_effort"] == "none"
    assert hosts == [8080]                                     # the chat request never went to LM Studio
    # Another engine samples with the model's own settings: ALIAS's temperature made Qwen4's thinking loop.
    assert "temperature" not in seen[0]


def test_lm_studio_chat_still_gets_the_alias_temperature(store, settings_box, tmp_path):
    from fastapi.testclient import TestClient
    transport, seen = fake_lmstudio(script=[text_chunks("hi")])
    settings_box["settings"] = Settings(temperature=0.55)
    c = TestClient(make_app(store, settings_box, transport, tmp_path))
    cid = c.post("/api/conversations").json()["id"]
    parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": "hi"}).text)
    assert seen[0]["temperature"] == 0.55


def test_status_follows_the_chat_role_to_its_engine(store, settings_box, tmp_path):
    from fastapi.testclient import TestClient
    seen = []
    transport, _ = fake_lmstudio(models=("qwen4-35b-a3b",))

    def handler(request):
        seen.append(str(request.url))
        return transport.handle_request(request)

    settings_box["settings"] = Settings(engines={"llamacpp": EngineConfig(label="llama.cpp", base_url="http://127.0.0.1:8080/v1")},
                                        roles={"chat": RoleConfig(model="qwen4-35b-a3b", engine="llamacpp")})
    c = TestClient(make_app(store, settings_box, httpx.MockTransport(handler), tmp_path))
    s = c.get("/api/status").json()
    assert (s["model"], s["engine"], s["engine_label"]) == ("qwen4-35b-a3b", "llamacpp", "llama.cpp")
    assert s["model_available"] is True and s["model_loaded"] is None and s["lmstudio"]["ok"]
    assert seen and all(u.startswith("http://127.0.0.1:8080/") for u in seen)      # never asked LM Studio
    settings_box["settings"] = Settings()
    s = c.get("/api/status").json()
    assert (s["engine"], s["engine_label"], s["model"]) == ("lmstudio", "LM Studio", GEMMA)
