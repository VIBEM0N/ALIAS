"""Read aloud and dictation (alias.voice), with a fake PowerShell: tests never run Windows speech."""

import json
import os
import struct
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from alias.voice import Voice, _PS_LISTEN, _PS_SPEAK
from tests.conftest import fake_lmstudio, make_app


def wav(seconds=0.1, rate=16000):
    n = int(seconds * rate)
    return (b"RIFF" + struct.pack("<I", 36 + n * 2) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", n * 2) + b"\x00\x00" * n)


class FakePowerShell:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, script, env, timeout):
        self.calls.append((script, dict(env)))
        if self.fail:
            return subprocess.CompletedProcess([], 1, "", "Exception: no audio device\n")
        if script is _PS_SPEAK:
            assert "ALIAS_IN" in env and os.environ.get("ALIAS_IN") is None       # the text is in a file, not argv
            self.spoken = Path(env["ALIAS_IN"]).read_text(encoding="utf-8")
            Path(env["ALIAS_OUT"]).write_bytes(wav())
            return subprocess.CompletedProcess([], 0, "", "")
        if script is _PS_LISTEN:
            assert Path(env["ALIAS_IN"]).read_bytes()[:4] == b"RIFF"
            Path(env["ALIAS_OUT"]).write_text("open the wiring notes", encoding="utf-8")
            return subprocess.CompletedProcess([], 0, "", "")
        out = {"voices": [{"name": "Microsoft Zira Desktop", "culture": "en-US", "gender": "Female"}], "recognizers": ["en-US"]}
        return subprocess.CompletedProcess([], 0, json.dumps(out), "")


def client_with(store, settings_box, tmp_path, ps):
    transport, _ = fake_lmstudio()
    app = make_app(store, settings_box, transport, tmp_path)
    app.state.voice.runner = ps
    return TestClient(app)


def test_voices_and_settings(store, settings_box, tmp_path):
    client = client_with(store, settings_box, tmp_path, FakePowerShell())
    info = client.get("/api/voice").json()
    assert info["ok"] and info["voices"][0]["name"] == "Microsoft Zira Desktop" and info["recognizers"] == ["en-US"]
    assert info["settings"] == {"voice": "", "rate": 0, "auto_read": False, "culture": "en-US"}


def test_speak_returns_wav_and_uses_the_voice_settings(store, settings_box, tmp_path):
    ps = FakePowerShell()
    client = client_with(store, settings_box, tmp_path, ps)
    s = client.get("/api/settings").json()
    s["voice"].update({"voice": "Microsoft Zira Desktop", "rate": 3})
    assert client.put("/api/settings", json=s).status_code == 200
    r = client.post("/api/voice/speak", json={"text": "Héllo, wörld; $(rm -rf) \"quoted\""})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav" and r.content[:4] == b"RIFF"
    _, env = ps.calls[-1]
    assert env["ALIAS_VOICE"] == "Microsoft Zira Desktop" and env["ALIAS_RATE"] == "3"
    assert ps.spoken == "Héllo, wörld; $(rm -rf) \"quoted\""             # exactly the text, via a UTF-8 file
    assert not list((tmp_path / "tmp").glob("alias_voice_*"))             # temp files cleaned up


def test_transcribe(store, settings_box, tmp_path):
    client = client_with(store, settings_box, tmp_path, FakePowerShell())
    r = client.post("/api/voice/transcribe", content=wav(), headers={"Content-Type": "audio/wav"})
    assert r.status_code == 200 and r.json() == {"text": "open the wiring notes"}
    assert client.post("/api/voice/transcribe", content=b"not audio").status_code == 422


def test_windows_speech_errors_are_reported(store, settings_box, tmp_path):
    client = client_with(store, settings_box, tmp_path, FakePowerShell(fail=True))
    r = client.post("/api/voice/speak", json={"text": "hi"})
    assert r.status_code == 422 and "no audio device" in r.json()["detail"]
    assert client.get("/api/voice").json()["ok"] is False


def test_voice_is_cached(tmp_path):
    ps = FakePowerShell()
    v = Voice(runner=ps, tmp_dir=tmp_path)
    v.info(); v.info()
    assert len(ps.calls) == 1
    v.info(refresh=True)
    assert len(ps.calls) == 2
