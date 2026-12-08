"""Voice: read replies aloud and dictate messages, offline, with what Windows already has.

* Read aloud: Windows' SAPI voices (System.Speech; here Microsoft David and Zira).
* Dictation: the page records the microphone and sends a 16 kHz WAV; Windows' desktop speech
  recognizer (System.Speech, en-US dictation) turns it into text.

Nothing leaves this PC and nothing is downloaded. Both run in a short-lived Windows PowerShell
(System.Speech is a .NET Framework assembly). Text and audio go through temp files, and options
through environment variables, so nothing the page sends is ever part of a command line.
"""

from __future__ import annotations

import base64
import html
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

MAX_SPEAK_CHARS = 4000            # one request; the page reads a long reply in chunks
MAX_WAV_BYTES = 16 * 1024 * 1024  # ~8 minutes of 16 kHz mono 16-bit audio

_PS_VOICES = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$v = @($s.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object {
  @{ name = $_.VoiceInfo.Name; culture = $_.VoiceInfo.Culture.Name; gender = "$($_.VoiceInfo.Gender)" } })
$r = @([System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers() | ForEach-Object { $_.Culture.Name })
$s.Dispose()
[Console]::OutputEncoding = [Text.Encoding]::UTF8
@{ voices = $v; recognizers = $r } | ConvertTo-Json -Compress -Depth 4
"""

_PS_SPEAK = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
if ($env:ALIAS_VOICE) { try { $s.SelectVoice($env:ALIAS_VOICE) } catch { } }
$s.Rate = [int]$env:ALIAS_RATE
$s.SetOutputToWaveFile($env:ALIAS_OUT)
$s.Speak([IO.File]::ReadAllText($env:ALIAS_IN, [Text.Encoding]::UTF8))
$s.Dispose()
"""

_PS_LISTEN = r"""
Add-Type -AssemblyName System.Speech
$e = New-Object System.Speech.Recognition.SpeechRecognitionEngine((New-Object System.Globalization.CultureInfo($env:ALIAS_CULTURE)))
$e.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
$e.SetInputToWaveFile($env:ALIAS_IN)
$out = New-Object System.Collections.Generic.List[string]
$misses = 0
for ($i = 0; $i -lt 2000 -and $misses -lt 2; $i++) {
  # At the end of the file Recognize() returns null, or throws "No audio input is supplied".
  try { $r = $e.Recognize() } catch { break }
  if ($r -eq $null) { $misses++ } else { $misses = 0; $out.Add($r.Text) }
}
$e.Dispose()
[IO.File]::WriteAllText($env:ALIAS_OUT, ($out -join ' '), (New-Object Text.UTF8Encoding $false))
"""


class VoiceError(RuntimeError):
    """Speech failed; the message is for the user."""


def _first_error(stderr: str) -> str:
    """The first error line, also from PowerShell's CLIXML error stream."""
    found = re.findall(r'<S S="Error">(.*?)</S>', stderr)
    text = " ".join(found).replace("_x000D__x000A_", " ") if found else stderr
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return (text or "unknown error")[:300]


Runner = Callable[[str, dict[str, str], float], subprocess.CompletedProcess]


def run_powershell(script: str, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess:
    # -EncodedCommand: the whole script as one unit (read from stdin, PowerShell runs it line by line and
    # multi-line blocks break). The script is a constant of this module; user data only travels in env/files.
    prelude = "$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\n"
    encoded = base64.b64encode((prelude + script).encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        env={**os.environ, **env}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


class Voice:
    def __init__(self, runner: Runner = run_powershell, tmp_dir: Path | None = None):
        self.runner = runner
        self.tmp_dir = Path(tmp_dir or tempfile.gettempdir())
        self._info: dict[str, Any] | None = None
        self._lock = threading.Lock()

    def _run(self, script: str, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess:
        try:
            proc = self.runner(script, env, timeout)
        except FileNotFoundError as exc:
            raise VoiceError("Windows PowerShell wasn't found, and voice needs it.") from exc
        except subprocess.TimeoutExpired as exc:
            raise VoiceError("Windows speech took too long.") from exc
        if proc.returncode != 0:
            log.warning("voice PowerShell failed: %s", (proc.stderr or "").strip()[:800])
            raise VoiceError("Windows speech failed: " + _first_error(proc.stderr or ""))
        return proc

    def info(self, refresh: bool = False) -> dict[str, Any]:
        """Installed voices and speech recognizers (cached)."""
        with self._lock:
            if self._info is None or refresh:
                try:
                    data = json.loads(self._run(_PS_VOICES, {}, 30).stdout.strip() or "{}")
                    voices = data.get("voices") or []
                    self._info = {"ok": True, "voices": voices if isinstance(voices, list) else [voices],
                                  "recognizers": data.get("recognizers") or [], "error": ""}
                except (VoiceError, ValueError) as exc:
                    self._info = {"ok": False, "voices": [], "recognizers": [], "error": str(exc)}
            return dict(self._info)

    def _tmp(self, suffix: str) -> Path:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="alias_voice_", suffix=suffix, dir=self.tmp_dir)
        os.close(fd)
        return Path(name)

    def speak(self, text: str, voice: str = "", rate: int = 0) -> bytes:
        """Text to WAV bytes."""
        text = text.strip()[:MAX_SPEAK_CHARS]
        if not text:
            raise VoiceError("Nothing to read.")
        src, out = self._tmp(".txt"), self._tmp(".wav")
        try:
            src.write_text(text, encoding="utf-8")
            self._run(_PS_SPEAK, {"ALIAS_IN": str(src), "ALIAS_OUT": str(out), "ALIAS_VOICE": voice[:120],
                                  "ALIAS_RATE": str(max(-10, min(10, int(rate))))}, 120)
            data = out.read_bytes()
            if len(data) <= 44:
                raise VoiceError("Windows produced no audio.")
            return data
        finally:
            src.unlink(missing_ok=True)
            out.unlink(missing_ok=True)

    def transcribe(self, wav: bytes, culture: str = "en-US") -> str:
        """WAV bytes (16 kHz mono PCM is best) to text."""
        if len(wav) > MAX_WAV_BYTES:
            raise VoiceError("That recording is too long. Keep dictation under a few minutes.")
        if len(wav) < 44 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
            raise VoiceError("That isn't a WAV recording.")
        src, out = self._tmp(".wav"), self._tmp(".txt")
        try:
            src.write_bytes(wav)
            self._run(_PS_LISTEN, {"ALIAS_IN": str(src), "ALIAS_OUT": str(out), "ALIAS_CULTURE": culture}, 180)
            return out.read_text(encoding="utf-8").strip()
        finally:
            src.unlink(missing_ok=True)
            out.unlink(missing_ok=True)
