"""REA's Java and a REA outage during a step: Ghidra 12 needs JDK 25+, whatever the system JAVA_HOME says,
and a step whose REA runs were BLOCKED holds the project instead of passing as done."""

import json
import os

from alias.core import build_core
from alias.llm import ModelClient
from alias.projects import rea_blocked
from alias.rea import find_java_home, java_major
from alias.worker import Worker
from tests.conftest import add_fake_ghidra, content_chunks, fake_lmstudio, text_chunks, tool_call_chunks

STATEMENT = "I own this program or am authorized to inspect it. I wrote it."


def jdk(root, name, version):
    home = root / name
    (home / "bin").mkdir(parents=True)
    (home / "bin" / ("java.exe" if os.name == "nt" else "java")).write_bytes(b"")
    (home / "release").write_text(f'IMPLEMENTOR="Test"\nJAVA_VERSION="{version}"\n', encoding="utf-8")
    return home


def test_java_versions_are_read_from_the_release_file(tmp_path):
    assert java_major(jdk(tmp_path, "jdk-25.0.2", "25.0.2")) == 25
    assert java_major(jdk(tmp_path, "jre1.8.0_481", "1.8.0_481")) == 8
    assert java_major(tmp_path / "missing") is None
    (tmp_path / "no-java").mkdir()
    (tmp_path / "no-java" / "release").write_text('JAVA_VERSION="26"\n', encoding="utf-8")
    assert java_major(tmp_path / "no-java") is None                      # no bin/java: not a JDK


def test_an_old_java_home_is_passed_over_for_the_newest_jdk_25_or_later(tmp_path):
    roots = [tmp_path / "Java", tmp_path / "Microsoft"]
    old = jdk(roots[1], "jdk-21.0.13.103-hotspot", "21.0.13")
    jdk(roots[0], "jre1.8.0_481", "1.8.0_481")
    jdk(roots[0], "jdk-25.0.2", "25.0.2")
    newest = jdk(roots[0], "jdk-26", "26")
    assert find_java_home(str(old) + "\\", roots) == newest
    assert find_java_home("", roots) == newest
    good = jdk(tmp_path, "my-jdk-25", "25.0.1")
    assert find_java_home(f'"{good}"', roots) == good                    # a JAVA_HOME that qualifies is kept
    assert find_java_home(str(old), [roots[1]]) is None                   # nothing new enough


def test_rea_alone_gets_the_jdk(fake_rea, monkeypatch, tmp_path):
    old = jdk(tmp_path / "Microsoft", "jdk-21", "21.0.13")
    monkeypatch.setenv("JAVA_HOME", str(old))
    good = jdk(fake_rea.engines_dir, "jdk-25.0.2", "25.0.2")
    assert "JAVA_HOME" not in fake_rea.env() or fake_rea.env()["JAVA_HOME"] == str(old)    # no Ghidra: left alone
    add_fake_ghidra(fake_rea)
    env = fake_rea.env()
    path_key = next(k for k in env if k.upper() == "PATH")
    assert env["JAVA_HOME"] == str(good) and env[path_key].startswith(str(good / "bin") + os.pathsep)
    assert os.environ["JAVA_HOME"] == str(old)                            # the system setting is untouched
    assert fake_rea.doctor(refresh=True)["java"] == str(good)
    fake_rea.java_roots = []
    monkeypatch.delenv("JAVA_HOME")
    assert any("JDK 25" in p for p in fake_rea.doctor(refresh=True)["problems"])


def test_only_a_blocked_last_rea_run_counts():
    blocked = {"name": "rea_run", "ok": False, "error": {"code": "rea.blocked",
               "message": "BLOCKED: REA cannot run 'xrefs' here. ghidra: needs JDK 25",
               "hint": "Update JAVA_HOME. Report this as BLOCKED with the fix; don't guess."}}
    ok = {"name": "rea_run", "ok": True, "error": None}
    write = {"name": "write_file", "ok": True, "error": None}
    assert rea_blocked([]) == "" and rea_blocked([write]) == ""
    assert rea_blocked([ok, blocked, write]) == "BLOCKED: REA cannot run 'xrefs' here. ghidra: needs JDK 25 REA's fix: Update JAVA_HOME."
    assert rea_blocked([blocked, ok, write]) == ""                         # REA recovered during the step
    other = {"name": "rea_run", "ok": False, "error": {"code": "rea.VALIDATION_ERROR", "message": "bad address"}}
    assert rea_blocked([other]) == ""                                      # a wrong argument is the model's to fix


def test_a_step_where_rea_went_down_is_held_then_runs_again(store, tmp_path, settings_box, fake_rea):
    exe = tmp_path / "apps" / "tool.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ" + b"\0" * 200)
    t = fake_rea.add_target(str(exe), STATEMENT)
    plan = {"steps": [{"title": "Decompile main", "instructions": "Decompile main.", "outputs": ["findings.md"]}]}
    decompile = {"command": "decompile", "target": t["id"], "args": {"address": "main"}}
    script = [content_chunks(json.dumps(plan)),
              tool_call_chunks("rea_run", decompile, "call_1"),                  # no Ghidra: BLOCKED
              tool_call_chunks("write_file", {"path": "findings.md", "content": "BLOCKED: no Ghidra.\n"}, "call_2"),
              text_chunks("REA was blocked."),
              tool_call_chunks("rea_run", decompile, "call_3"),                  # after the fix
              tool_call_chunks("write_file", {"path": "findings.md", "content": "main decompiled.\n"}, "call_4"),
              text_chunks("Done.")]
    transport, _ = fake_lmstudio(script=script)
    core = build_core(store, tmp_path, lambda: settings_box["settings"], lambda url: ModelClient(url, transport=transport),
                      git_exe=None, rea=fake_rea)
    p = core.projects.create("tool: main", "What does main do?", "rea", t["id"])
    w = Worker(core)
    w.acquire()
    assert w.tick("rea")
    core.projects.approve(p["id"], ["rea_run"])
    assert w.tick("rea")
    p = core.projects.get(p["id"])
    step = p["steps"][0]
    assert p["status"] == "needs_review" and "REA stopped working" in p["error"]
    assert step["status"] == "pending" and step["attempts"] == 0 and "GHIDRA_INSTALL_DIR" in step["error"]
    notes = [m["content"] for m in store.list_messages(p["conversation_id"])]
    assert any("held: REA stopped working" in n and "Resume" in n for n in notes)

    add_fake_ghidra(fake_rea)
    core.projects.approve(p["id"])                                         # Resume
    assert w.tick("rea")
    p = core.projects.get(p["id"])
    assert p["steps"][0]["status"] == "done" and p["status"] == "running"
