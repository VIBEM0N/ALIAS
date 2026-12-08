import json

import pytest

from alias.artifacts import ArtifactRegistry
from alias.brain import Brain
from alias.config import ModuleConfig, Settings
from alias.modules import ModuleRegistry, Result, Services, ToolContext


@pytest.fixture
def env(store, tmp_path):
    settings = Settings()
    artifacts = ArtifactRegistry(store, tmp_path)
    brain = Brain(tmp_path / "vault", store, git_exe=None)
    services = Services(store, artifacts, brain, lambda: settings)
    registry = ModuleRegistry(services)
    ctx = ToolContext(services, "c_test", "j_test", artifacts.workspace("c_test"))
    return registry, ctx, settings


def test_builtin_modules_discovered(env):
    registry, _, _ = env
    assert {"files", "python_runner", "brain"} <= set(registry.manifests)
    assert not registry.broken
    active = registry.active_modules()
    assert "files" in active and "brain" in active and "python_runner" not in active
    names = [t["function"]["name"] for t in registry.tools(active)]
    assert "write_file" in names and "run_python" not in names
    for t in registry.tools(active):
        assert t["type"] == "function" and t["function"]["parameters"]["type"] == "object"


def test_call_errors_are_structured(env):
    registry, ctx, _ = env
    assert registry.call("nope", "{}", ctx).error["code"] == "tool.unknown"
    assert registry.call("run_python", '{"code": "1"}', ctx).error["code"] == "module.disabled"
    bad = registry.call("write_file", "{not json", ctx)
    assert bad.error["code"] == "tool.bad_arguments" and bad.retriable
    assert registry.call("write_file", "[1, 2]", ctx).error["code"] == "tool.bad_arguments"
    missing = registry.call("write_file", '{"path": "a.txt"}', ctx)
    assert "content" in missing.error["message"]
    assert registry.call("read_file", {"path": "C:/Windows/win.ini"}, ctx).error["code"] == "path.invalid"


def test_invented_arguments_are_dropped(env):
    registry, ctx, _ = env
    r = registry.call("write_file", {"path": "a.txt", "content": "hi", "overwrite": True}, ctx)
    assert r.ok


def test_files_module_round_trip(env):
    registry, ctx, _ = env
    w = registry.call("write_file", {"path": "dir/a.py", "content": "x = 1\nx = 1\n"}, ctx)
    assert w.ok and w.artifacts[0]["status"] == "verified"
    assert registry.call("read_file", {"path": "dir/a.py"}, ctx).output == "x = 1\nx = 1\n"
    assert registry.call("edit_file", {"path": "dir/a.py", "old_text": "x = 1", "new_text": "y"}, ctx).error["code"] \
        == "edit.no_unique_match"
    e = registry.call("edit_file", {"path": "dir/a.py", "old_text": "x = 1\nx", "new_text": "y = 2\nx"}, ctx)
    assert e.ok and e.artifacts[0]["version"] == 2
    listing = registry.call("list_files", {}, ctx).output
    assert "dir/a.py" in listing
    assert registry.call("read_file", {"path": "nope.txt"}, ctx).error["code"] == "file.not_found"


def test_python_runner(env):
    registry, ctx, settings = env
    settings.modules["python_runner"] = ModuleConfig(enabled=True, settings={"max_timeout_s": 2})
    ok = registry.call("run_python", {"code": "print('hi')"}, ctx)
    assert ok.ok and "hi" in ok.output and ok.evidence["exit_code"] == 0
    fail = registry.call("run_python", {"code": "raise SystemExit(3)"}, ctx)
    assert fail.error["code"] == "python.exit_nonzero" and fail.evidence["exit_code"] == 3
    slow = registry.call("run_python", {"code": "import time\ntime.sleep(30)", "timeout_s": 60}, ctx)
    assert slow.error["code"] == "python.timeout" and slow.evidence["elapsed_s"] < 15
    both = registry.call("run_python", {"code": "1", "path": "a.py"}, ctx)
    assert both.error["code"] == "python.bad_request"
    # scratch snippets are not reported as artifacts
    assert all(".alias_run" not in a["relpath"] for a in ok.artifacts)


def test_broken_and_duplicate_manifests(tmp_path, env):
    _, ctx, _ = env
    root = tmp_path / "mods"
    (root / "good").mkdir(parents=True)
    (root / "good" / "module.json").write_text(json.dumps({
        "id": "good", "name": "Good", "version": "1", "description": "d",
        "operations": [{"name": "do_it", "description": "x"}]}), encoding="utf-8")
    (root / "twin").mkdir()
    (root / "twin" / "module.json").write_text(json.dumps({
        "id": "twin", "name": "Twin", "version": "1", "description": "d",
        "operations": [{"name": "do_it", "description": "x"}]}), encoding="utf-8")
    (root / "junk").mkdir()
    (root / "junk" / "module.json").write_text("{not json", encoding="utf-8")
    (root / "wrongid").mkdir()
    (root / "wrongid" / "module.json").write_text(json.dumps({
        "id": "other", "name": "x", "version": "1", "description": "d"}), encoding="utf-8")
    reg = ModuleRegistry(ctx.services, root)
    assert set(reg.manifests) == {"good"}
    assert set(reg.broken) == {"twin", "junk", "wrongid"}
    assert "already provided" in reg.broken["twin"]
    assert all(m["kind"] == "broken" for m in reg.describe() if m["id"] in reg.broken)


def test_result_model_text_is_compact_and_bounded():
    r = Result.success("x" * 50000)
    text = r.to_model_text(limit=1000)
    assert len(text) <= 1000 and text.endswith("[truncated by ALIAS]")
    f = json.loads(Result.failure("a.b", "msg", "hint", retriable=True).to_model_text())
    assert f == {"ok": False, "error": {"code": "a.b", "message": "msg", "hint": "hint"}, "retriable": True}
