"""Auto-start for other engines (alias/engines.py): llama-server started by ALIAS, stopped on Quit.

A fake launcher and a fake /health stand in for scripts\\start_llama_server.ps1 and llama-server;
the real script never runs in tests (ALIAS_ENGINE_AUTOSTART=none, set in conftest).
"""

import sys
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from alias.config import EngineConfig, RoleConfig, Settings
from alias.engines import Engines, port_of, root_url, script_launcher
from alias.llm import ModelError
from alias.startup import run_checks
from tests.conftest import content_chunks, fake_lmstudio, make_app, parse_sse

URL = "http://127.0.0.1:8080/v1"


class FakeServer:
    """A llama-server that is down until the fake launcher 'starts' it."""

    def __init__(self, up=False, start_ok=True, start_s=0.2):
        self.up, self.start_ok, self.start_s = up, start_ok, start_s
        self.calls: list[tuple[str, bool]] = []
        self.lock = threading.Lock()

    def launcher(self, engine_id, cfg, stop=False):
        with self.lock:
            self.calls.append((engine_id, stop))
        if stop:
            self.up = False
            return True, "[llama-server] stopped"
        time.sleep(self.start_s)
        if self.start_ok:
            self.up = True
            return True, "[llama-server] ready"
        return False, "[llama-server] exited with code 1; error: out of memory"

    def http_get(self, url, timeout=2.0):
        assert url == "http://127.0.0.1:8080/health"
        if not self.up:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"status": "ok"})


def settings(autostart=True, chat_on_engine=True):
    s = Settings(engines={"llamacpp": EngineConfig(label="llama.cpp", base_url=URL, autostart=autostart,
                                                   start_args="-CpuMoe 27")})
    if chat_on_engine:
        s.roles = {"chat": RoleConfig(model="qwen4-35b-a3b", engine="llamacpp", context_length=32768)}
    return s


def engines_for(server, s, tmp_path):
    return Engines(lambda: s, launcher=server.launcher, marker_dir=tmp_path / "engines", http_get=server.http_get)


def test_a_down_engine_is_started_once_and_stopped_on_quit(tmp_path):
    server, s = FakeServer(), settings()
    eng = engines_for(server, s, tmp_path)
    assert eng.autostart_ids() == ["llamacpp"]
    waiters = [threading.Thread(target=eng.ensure_running, args=("llamacpp",)) for _ in range(4)]
    for t in waiters:
        t.start()
    for t in waiters:
        t.join(5)
    assert server.up and server.calls == [("llamacpp", False)]              # four callers, one start
    assert eng.state("llamacpp")["state"] == "ready" and eng.started_by_alias() == ["llamacpp"]
    eng.ensure_running("llamacpp")                                          # up: nothing to do
    assert len(server.calls) == 1
    assert eng.stop_started() == ["llamacpp"] and not server.up
    assert server.calls[-1] == ("llamacpp", True) and eng.started_by_alias() == []


def test_a_server_you_started_yourself_is_used_and_left_running(tmp_path):
    server, s = FakeServer(up=True), settings()
    eng = engines_for(server, s, tmp_path)
    eng.ensure_running("llamacpp")
    assert server.calls == [] and eng.started_by_alias() == []
    assert eng.stop_started() == [] and server.up


def test_engines_without_autostart_are_never_started(tmp_path):
    server, s = FakeServer(), settings(autostart=False)
    eng = engines_for(server, s, tmp_path)
    eng.ensure_running("llamacpp")
    eng.ensure_running("unknown")
    assert server.calls == [] and eng.autostart_ids() == []


def test_a_failed_start_is_a_clear_error_and_is_retried_next_time(tmp_path):
    server, s = FakeServer(start_ok=False), settings()
    eng = engines_for(server, s, tmp_path)
    with pytest.raises(ModelError) as exc:
        eng.ensure_running("llamacpp")
    assert exc.value.code == "engine.start_failed" and "out of memory" in exc.value.message
    assert eng.state("llamacpp")["state"] == "failed" and eng.started_by_alias() == []
    server.start_ok = True
    eng.ensure_running("llamacpp")                                          # the next request tries again
    assert eng.state("llamacpp")["state"] == "ready" and len(server.calls) == 2


def test_background_start_does_not_block(tmp_path):
    server, s = FakeServer(start_s=0.5), settings()
    eng = engines_for(server, s, tmp_path)
    t0 = time.time()
    eng.start_background("llamacpp")
    assert time.time() - t0 < 0.3 and eng.state("llamacpp")["state"] == "starting"
    eng.ensure_running("llamacpp")                                          # waits for the same start
    assert eng.state("llamacpp")["state"] == "ready" and len(server.calls) == 1


def test_chat_waits_for_an_auto_started_engine(store, settings_box, tmp_path):
    server = FakeServer()
    settings_box["settings"] = settings()
    transport, seen = fake_lmstudio(models=("qwen4-35b-a3b",), script=[content_chunks("Hi from Qwen.")])
    app = make_app(store, settings_box, transport, tmp_path)
    runtime = app.state.core.runtime
    runtime.engines.launcher, runtime.engines.http_get = server.launcher, server.http_get
    runtime.engines.marker_dir = tmp_path / "engines"
    c = TestClient(app)
    status = c.get("/api/status").json()
    assert status["engine_autostart"] is True and status["engine_state"] is None
    cid = c.post("/api/conversations", json={}).json()["id"]
    events = parse_sse(c.post(f"/api/conversations/{cid}/messages", json={"text": "hello"}).text)
    assert events[-1][1]["message"]["content"] == "Hi from Qwen."
    assert server.calls == [("llamacpp", False)] and seen[0]["model"] == "qwen4-35b-a3b"
    assert c.get("/api/runtime").json()["engines"]["llamacpp"]["state"]["state"] == "ready"


def test_engine_settings_round_trip_through_the_models_page_api(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    c = TestClient(make_app(store, settings_box, transport, tmp_path))
    body = {"engines": {"llamacpp": {"label": "llama.cpp", "base_url": URL, "autostart": True,
                                     "start_args": "-CpuMoe 27 -Extra '--spec-type draft-mtp'"}}}
    saved = c.put("/api/runtime/engines", json=body).json()
    assert saved["llamacpp"]["autostart"] is True and "-CpuMoe 27" in saved["llamacpp"]["start_args"]
    bad = {"engines": {"llamacpp": {"base_url": URL, "start_args": "-CpuMoe 27; Remove-Item C:\\"}}}
    assert c.put("/api/runtime/engines", json=bad).status_code == 422       # no command separators


def test_startup_checks_with_chat_on_another_engine(tmp_path):
    server, s = FakeServer(), settings()
    eng = engines_for(server, s, tmp_path)
    down, _ = fake_lmstudio(status=500)

    from alias.llm import ModelClient
    results = run_checks(s, client_factory=lambda url: ModelClient(url, transport=httpx.MockTransport(
        lambda r: httpx.Response(503))), engines=eng)
    by_id = {r["id"]: r for r in results}
    assert by_id["engine-llamacpp"]["status"] == "ok" and "Starting in the background" in by_id["engine-llamacpp"]["detail"]
    assert by_id["lmstudio"]["status"] == "warn" and "search by meaning" in by_id["lmstudio"]["fix"]
    assert "model" not in by_id                                             # chat isn't on LM Studio
    server.up = True
    assert {r["id"]: r for r in run_checks(s, client_factory=lambda url: ModelClient(url, transport=down), engines=eng)}[
        "engine-llamacpp"]["detail"] == f"Running at {URL}."


def test_the_real_launcher_is_off_in_tests_and_urls_are_parsed():
    ok, detail = script_launcher("llamacpp", EngineConfig(base_url=URL, autostart=True))
    assert not ok and "switched off" in detail
    assert root_url(URL + "/") == "http://127.0.0.1:8080" and port_of(URL) == 8080 and port_of("http://localhost/v1") == 80


@pytest.mark.skipif(sys.platform != "win32", reason="the start script is PowerShell")
def test_the_launcher_returns_while_the_server_it_started_keeps_running(tmp_path, monkeypatch):
    """Seen live: the started server inherited a pipe, so waiting for the script's output never ended."""
    import alias.engines as engines
    script = tmp_path / "fake_start.ps1"
    child = tmp_path / "child.py"
    child.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    script.write_text(
        "param([int]$Port, [switch]$Stop)\n"
        f"$p = Start-Process -FilePath '{sys.executable}' -ArgumentList '-I','{child}' -WindowStyle Hidden -PassThru "
        f"-RedirectStandardError '{tmp_path / 'e.txt'}' -RedirectStandardOutput '{tmp_path / 'o.txt'}'\n"
        "Set-Content -LiteralPath (Join-Path $PSScriptRoot 'pid.txt') -Value $p.Id\n"
        "Write-Host \"[llama-server] ready on $Port\"\n", encoding="utf-8")
    monkeypatch.setattr(engines, "START_SCRIPT", script)
    monkeypatch.setattr(engines, "logs_dir", lambda: tmp_path)
    monkeypatch.setenv("ALIAS_ENGINE_AUTOSTART", "")
    t0 = time.time()
    ok, detail = script_launcher("llamacpp", EngineConfig(base_url=URL, autostart=True))
    elapsed = time.time() - t0
    pid = int((tmp_path / "pid.txt").read_text().strip())
    try:
        assert ok and "ready on 8080" in detail
        assert elapsed < 20                                                  # not until the child exits (30 s)
    finally:
        import subprocess
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
