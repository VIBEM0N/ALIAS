"""The Windows app (SPEC §6f): single instance, startup checks, app/logs endpoints, close behaviour."""

import os
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from alias import app as alias_app
from alias.config import console_python
from alias.launcher import ServerController
from alias.startup import blocking, run_checks


class StubClient:
    def __init__(self, health):
        self._health = health

    def health(self):
        if isinstance(self._health, Exception):
            raise self._health
        return self._health

    def close(self):
        pass


def test_startup_checks(settings_box):
    s = settings_box["settings"]
    down = run_checks(s, lambda url: StubClient({"ok": False, "models": [], "error": {"message": "connection refused"}}),
                      lms_exe=lambda: None, hardware=lambda: {"gpus": []})
    by = {c["id"]: c for c in down}
    assert by["lmstudio"]["status"] == "fail" and "Start Server" in by["lmstudio"]["fix"] and blocking(down)
    assert by["lms"]["status"] == "warn" and by["gpu"]["status"] == "warn" and "model" not in by

    up = run_checks(s, lambda url: StubClient({"ok": True, "models": [s.model], "loaded": []}),
                    lms_exe=lambda: "lms.exe",
                    hardware=lambda: {"gpus": [{"name": "RTX 5070"}], "vram_free_gib": 3.1, "vram_total_gib": 11.9})
    by = {c["id"]: c for c in up}
    assert not blocking(up) and by["model"]["status"] == "ok" and "first message" in by["model"]["detail"]
    assert "RTX 5070" in by["gpu"]["detail"] and by["lms"]["status"] == "ok"

    missing = run_checks(s, lambda url: StubClient({"ok": True, "models": ["other"], "loaded": None}))
    assert {c["id"]: c for c in missing}["model"]["status"] == "warn"
    crashed = run_checks(s, lambda url: StubClient(RuntimeError("boom")))
    assert blocking(crashed)                                   # a crashing check is a failure, not a crash


@pytest.mark.skipif(os.name != "nt", reason="Windows mutex")
def test_single_instance_mutex(tmp_path):
    name = alias_app.mutex_name(tmp_path)
    assert name.startswith("Local\\ALIAS-") and name != alias_app.mutex_name(tmp_path / "other")
    h1, running1 = alias_app.acquire_single_instance(name)
    h2, running2 = alias_app.acquire_single_instance(name)
    assert not running1 and running2


def test_app_and_logs_endpoints(store, settings_box, tmp_path):
    from tests.conftest import fake_lmstudio
    from alias.server import create_app

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "alias_latest.log").write_text("a\nb WARNING x\nc ERROR y\n", encoding="utf-8")
    (logs / "bootstrap_1.log").write_text("boot\n", encoding="utf-8")
    (tmp_path / "secret.log").write_text("no", encoding="utf-8")

    class Controller:
        mode = "app"
        calls = []

        def focus(self): self.calls.append("focus")
        def hide(self): self.calls.append("hide")
        def quit(self): self.calls.append("quit")

    transport, _ = fake_lmstudio()
    from alias.llm import ModelClient
    ctl = Controller()
    app = create_app(store, tmp_path, lambda: settings_box["settings"], lambda s: s,
                     lambda url: ModelClient(url, transport=transport), git_exe=None, app_controller=ctl, logs_root=logs,
                     extra_hosts=("testserver",))
    c = TestClient(app)
    assert c.get("/api/app").json()["mode"] == "app"
    for action in ("focus", "hide", "quit"):
        assert c.post(f"/api/app/{action}").json()["ok"]
    assert ctl.calls == ["focus", "hide", "quit"] and c.post("/api/app/explode").status_code == 404

    names = [f["name"] for f in c.get("/api/logs").json()]
    assert names == ["alias_latest.log", "bootstrap_1.log"]
    assert c.get("/api/logs/alias_latest.log?lines=2").json()["lines"] == ["b WARNING x", "c ERROR y"]
    assert c.get("/api/logs/..%2Fsecret.log").status_code == 404
    assert c.get("/api/logs/secret.log").status_code == 404

    plain = TestClient(create_app(store, tmp_path, lambda: settings_box["settings"], lambda s: s,
                                  lambda url: ModelClient(url, transport=transport), git_exe=None, logs_root=logs,
                                  extra_hosts=("testserver",)))
    assert plain.get("/api/app").json()["mode"] == "server"
    assert plain.post("/api/app/quit").status_code == 409


def test_server_controller_quit():
    class Srv:
        should_exit = False
    ctl = ServerController("http://127.0.0.1:1/", "none")
    ctl.server = Srv()
    ctl.quit()
    assert ctl.server.should_exit and not hasattr(ctl, "hide")


def test_close_asks_only_while_a_project_runs(store, monkeypatch):
    app = alias_app.AliasApp()
    app.store = store
    asked = threading.Event()
    monkeypatch.setattr(app, "_ask_close", asked.set)
    store.run("INSERT INTO projects (id, name, goal, status, conversation_id, created_at, updated_at) "
              "VALUES ('p1','x','y','running',NULL,0,0)")
    assert app.on_closing() is False and asked.wait(2) and not app.quitting.is_set()
    store.run("UPDATE projects SET status='done'")
    assert app.on_closing() is True and app.quitting.is_set()
    assert app.on_closing() is True                              # once quitting, closing always goes through


def test_second_copy_appends_to_the_log(tmp_path, monkeypatch):
    import logging
    from alias import launcher
    monkeypatch.setattr(launcher, "logs_dir", lambda: tmp_path)
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        (tmp_path / "alias_latest.log").write_text("running copy\n", encoding="utf-8")
        launcher.setup_logging(fresh=False)                     # a second copy handing over
        logging.getLogger("t").info("second copy")
        for h in root.handlers:
            h.flush()
        text = (tmp_path / "alias_latest.log").read_text(encoding="utf-8")
        assert text.startswith("running copy\n") and "second copy" in text and "\x00" not in text
        launcher.setup_logging(fresh=True)                      # a new run starts afresh
        assert "running copy" not in (tmp_path / "alias_latest.log").read_text(encoding="utf-8")
    finally:
        for h in root.handlers:
            h.close()
        root.handlers[:], _ = saved
        root.setLevel(saved[1])


def test_console_python(tmp_path):
    w = tmp_path / "pythonw.exe"
    w.write_text("")
    assert console_python(str(w)) == str(w)                      # no python.exe next to it: keep it
    (tmp_path / "python.exe").write_text("")
    assert Path(console_python(str(w))).name == "python.exe"
    assert console_python(str(tmp_path / "python.exe")).endswith("python.exe")
