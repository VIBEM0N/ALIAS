"""The live monitor (alias/monitor.py): CPU, RAM and GPU, and the model's tokens from llama-server's /slots."""

from types import SimpleNamespace

from fastapi.testclient import TestClient

from alias.config import EngineConfig, Settings
from alias.hardware import Hardware, parse_gpus
from alias.monitor import Monitor, slot_activity
from tests.conftest import fake_lmstudio, make_app


def slot(processing, prompt=9934, done=9934, decoded=0, task=7, nt_list=False):
    nt = {"n_decoded": decoded, "n_remain": -1}
    return {"id": 0, "n_ctx": 32768, "is_processing": processing, "id_task": task, "n_prompt_tokens": prompt,
            "n_prompt_tokens_processed": done, "n_prompt_tokens_cache": 0, "next_token": [nt] if nt_list else nt}


def test_slot_phases():
    assert slot_activity(slot(False))["phase"] == "idle"
    reading = slot_activity(slot(True, done=4000))
    assert reading["phase"] == "reading" and reading["prompt_done"] == 4000 and reading["prompt_tokens"] == 9934
    writing = slot_activity(slot(True, decoded=120, nt_list=True))          # older servers send a list
    assert writing["phase"] == "writing" and writing["generated"] == 120 and writing["n_ctx"] == 32768


class FakeServer:
    """llama-server in router mode: /models lists what is loaded, /slots?model= its slots."""

    def __init__(self):
        self.slots = [slot(False)]
        self.urls = []

    def get(self, url, timeout):
        self.urls.append(url)
        if url.endswith("/models"):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "qwen4-35b-a3b", "status": {"value": "loaded"}}, {"id": "gemma", "status": {"value": "unloaded"}}]})
        if "/slots?model=qwen4-35b-a3b" in url:
            return SimpleNamespace(status_code=200, json=lambda: self.slots)
        return SimpleNamespace(status_code=404, json=lambda: {})


def make_monitor(server, clock):
    settings = Settings(engines={"llamacpp": EngineConfig(base_url="http://127.0.0.1:8080/v1"),
                                 "remote": EngineConfig(base_url="http://10.0.0.5:8080/v1")})
    hw = Hardware(gpus=lambda: [{"index": 0, "name": "RTX", "vram_total_gib": 12.0, "vram_used_gib": 11.0,
                                 "vram_free_gib": 1.0, "utilization_pct": 90.0, "temperature_c": 61.0}])
    return Monitor(lambda: settings, hw, http_get=server.get, clock=clock)


def test_tokens_and_speed_from_two_readings():
    server, now = FakeServer(), [1000.0]
    mon = make_monitor(server, lambda: now[0])
    [m] = mon.models()
    assert m["model"] == "qwen4-35b-a3b" and m["phase"] == "idle" and m["tok_s"] is None
    assert not any("10.0.0.5" in u for u in server.urls)                    # only engines on this PC
    server.slots = [slot(True, decoded=100)]
    now[0] += 1.5
    assert mon.models()[0]["tok_s"] is None                                # first reading of this reply
    server.slots = [slot(True, decoded=190)]
    now[0] += 2.0
    m = mon.models()[0]
    assert m["phase"] == "writing" and m["generated"] == 190 and m["tok_s"] == 45.0
    now[0] += 1.0                                                          # no new token yet: keep the last speed
    assert mon.models()[0]["tok_s"] == 45.0
    server.slots = [slot(True, decoded=10, task=8)]                        # a new reply starts afresh
    now[0] += 1.0
    assert mon.models()[0]["tok_s"] is None


def test_snapshot_has_resources_and_is_shared_for_a_second():
    server, now = FakeServer(), [1000.0]
    mon = make_monitor(server, lambda: now[0])
    snap = mon.snapshot()
    r = snap["resources"]
    assert r["gpus"][0]["utilization_pct"] == 90.0 and r["gpus"][0]["temperature_c"] == 61.0
    assert r["ram_total_gib"] is None or r["ram_used_gib"] <= r["ram_total_gib"]
    calls = len(server.urls)
    now[0] += 0.5
    assert mon.snapshot() is snap and len(server.urls) == calls
    now[0] += 1.0
    assert mon.snapshot() is not snap


def test_an_unreachable_server_is_left_out():
    def down(url, timeout):
        raise OSError("refused")
    settings = Settings(engines={"llamacpp": EngineConfig(base_url="http://127.0.0.1:8080/v1")})
    mon = Monitor(lambda: settings, Hardware(gpus=lambda: []), http_get=down)
    assert mon.models() == [] and mon.snapshot()["resources"]["gpus"] == []


def test_gpu_temperature_is_parsed_when_present():
    [g] = parse_gpus("0, NVIDIA GeForce RTX 5070, 12227, 11632, 307, 87, 63")
    assert g["utilization_pct"] == 87.0 and g["temperature_c"] == 63.0
    [old] = parse_gpus("0, GPU, 1000, 500, 500, 10")
    assert old["temperature_c"] is None


def test_api_monitor_reports_what_is_running(store, tmp_path, settings_box):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    p = client.post("/api/projects", json={"name": "Demo", "goal": "Do a thing."}).json()
    snap = client.get("/api/monitor").json()
    assert {"resources", "models", "lanes", "running", "at"} <= set(snap)
    assert [r["id"] for r in snap["running"]] == [p["id"]] and snap["running"][0]["step"] is None
    store.run("INSERT INTO project_steps (id, project_id, idx, title, instructions, outputs, kind, blocked_by, status, "
              "started_at) VALUES ('s_1', ?, 0, 'First', 'x', '[]', 'build', '[]', 'running', 1000)", (p["id"],))
    store.run("UPDATE projects SET status='running' WHERE id=?", (p["id"],))
    import time
    time.sleep(1.0)                                    # past the shared snapshot
    step = client.get("/api/monitor").json()["running"][0]["step"]
    assert step["title"] == "First" and step["idx"] == 0
