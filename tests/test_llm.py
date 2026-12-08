import httpx
import pytest

from alias.llm import ModelClient, ModelError
from tests.conftest import fake_lmstudio


def test_stream_collects_content_and_usage():
    transport, seen = fake_lmstudio(reply="one two three")
    client = ModelClient("http://x/v1", transport=transport)
    events = list(client.stream_chat("m", [{"role": "user", "content": "hi"}]))
    text = "".join(e.text for e in events if e.kind == "content")
    assert text == "onetwothree"
    assert events[-1].kind == "done" and events[-1].finish_reason == "stop"
    assert events[-1].usage["completion_tokens"] == 3
    assert seen[0]["stream"] is True and seen[0]["model"] == "m"


def test_reasoning_only_reply_is_a_typed_error():
    chunks = [{"choices": [{"delta": {"reasoning_content": "thinking..."}}]},
              {"choices": [{"delta": {}, "finish_reason": "length"}]}]
    transport, _ = fake_lmstudio(chunks=chunks)
    client = ModelClient("http://x/v1", transport=transport)
    with pytest.raises(ModelError) as exc:
        list(client.stream_chat("m", []))
    assert exc.value.code == "model.reasoning_exhausted"
    assert "LM Studio" not in exc.value.hint and "ReasoningBudget" in exc.value.hint    # not LM Studio's port
    transport, _ = fake_lmstudio(chunks=chunks)
    with pytest.raises(ModelError) as exc:
        list(ModelClient("http://127.0.0.1:1234/v1", transport=transport).stream_chat("m", []))
    assert "LM Studio" in exc.value.hint


def test_context_full_is_not_called_reasoning_exhausted():
    # Live (2026-12-08): llama-server stopped at n_tokens 32767 of a 32768 window after ~4.2k reasoning tokens.
    chunks = [{"choices": [{"delta": {"reasoning_content": "thinking..."}}]},
              {"choices": [{"delta": {}, "finish_reason": "length"}]},
              {"choices": [], "usage": {"prompt_tokens": 28500, "completion_tokens": 4267}}]
    transport, _ = fake_lmstudio(chunks=chunks)
    with pytest.raises(ModelError) as exc:
        list(ModelClient("http://127.0.0.1:8080/v1", transport=transport).stream_chat("m", [], max_tokens=16384))
    assert exc.value.code == "model.context_full" and "28500" in exc.value.message
    transport, _ = fake_lmstudio(chunks=chunks)          # the reply limit itself was hit: still reasoning_exhausted
    with pytest.raises(ModelError) as exc:
        list(ModelClient("http://127.0.0.1:8080/v1", transport=transport).stream_chat("m", [], max_tokens=4267))
    assert exc.value.code == "model.reasoning_exhausted"


def test_fit_rounds_trims_oldest_tool_results_first():
    from alias.agent import KEEP_RESULTS, fit_rounds, prompt_tokens
    from alias import toolproto
    big = "x" * 40_000
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "investigate"}]
    for i in range(5):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "rea_run", "arguments": '{"command": "x"}'}}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"result {i} " + big})
    msgs.append(toolproto.result_message("rea_run", "c9", "json-mode " + big))
    assert fit_rounds(msgs, None, 1_000_000, 4000) == 0                  # fits: nothing changes
    window = 40_000
    cut = fit_rounds(msgs, None, window, 8000)
    assert cut >= 1 and prompt_tokens(msgs, None) + 8000 <= window
    results = [m for m in msgs if m["role"] == "tool" or str(m["content"]).startswith("[Tool result")]
    assert all(len(m["content"]) > 40_000 for m in results[-KEEP_RESULTS:])  # newest kept verbatim
    assert results[0]["content"].startswith("[Trimmed by ALIAS") and "result 0" in results[0]["content"]
    assert results[0]["tool_call_id"] == "c0"                            # still pairs with its call


def test_fit_rounds_shrinks_huge_tool_call_arguments():
    import json as _json
    from alias.agent import fit_rounds
    args = _json.dumps({"path": "a.html", "content": "y" * 60_000})
    msgs = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": args}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "assistant", "content": "next"}, {"role": "user", "content": "more"}]
    assert fit_rounds(msgs, None, 8000, 2000) == 1
    _json.loads(msgs[1]["tool_calls"][0]["function"]["arguments"])     # still valid JSON


def test_engine_context_reads_llama_server_props(monkeypatch):
    import httpx as _httpx
    from alias.runtime import Runtime
    from alias.config import Settings
    seen = []

    def fake_get(url, timeout):
        seen.append(url)
        return _httpx.Response(200, json={"default_generation_settings": {"n_ctx": 32768}, "total_slots": 1})
    monkeypatch.setattr(_httpx, "get", fake_get)
    rt = Runtime(lambda: Settings())
    assert rt.engine_context("http://127.0.0.1:8080/v1") == 32768
    assert rt.engine_context("http://127.0.0.1:8080/v1") == 32768 and seen == ["http://127.0.0.1:8080/props"]


def test_tool_call_cut_off_by_llama_server_is_explained():
    # Real llama-server answer (2026-12-08): a write_file call with a whole HTML page hit max_tokens.
    msg = ("Failed to parse tool call arguments as JSON: [json.exception.parse_error.101] parse error at line 1, "
           "column 11964: syntax error while parsing value - invalid string: missing closing quote; last read: "
           "'\"<!DOCTYPE html>...'")
    transport, _ = fake_lmstudio(status=500, error_body={"error": {"code": 500, "message": msg}})
    with pytest.raises(ModelError) as exc:
        list(ModelClient("http://127.0.0.1:8080/v1", transport=transport).stream_chat("m", []))
    assert exc.value.code == "model.reply_cut_off" and "Max response tokens" in exc.value.hint
    assert "LM Studio" not in exc.value.message


def test_tool_call_cut_off_by_token_limit_is_explained():
    chunks = [{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {
                  "name": "write_file", "arguments": '{"path": "a.html", "content": "<html><body>'}}]}}]},
              {"choices": [{"delta": {}, "finish_reason": "length"}]}]
    transport, _ = fake_lmstudio(chunks=chunks)
    with pytest.raises(ModelError) as exc:
        list(ModelClient("http://x/v1", transport=transport).stream_chat("m", []))
    assert exc.value.code == "model.reply_cut_off"


def test_other_servers_are_not_called_lm_studio():
    transport, _ = fake_lmstudio(status=503, error_body={"error": {"message": "Loading model"}})
    with pytest.raises(ModelError) as exc:
        list(ModelClient("http://127.0.0.1:8080/v1", transport=transport).stream_chat("m", []))
    assert exc.value.message.startswith("The model server at 127.0.0.1:8080 returned HTTP 503")


def test_not_loaded_model_maps_to_typed_error():
    transport, _ = fake_lmstudio(status=404, error_body={"error": {"message": "No models loaded."}})
    client = ModelClient("http://x/v1", transport=transport)
    with pytest.raises(ModelError) as exc:
        list(client.stream_chat("m", []))
    assert exc.value.code == "model.not_loaded"
    assert "LM Studio" in exc.value.hint


def test_broken_engine_load_failure_gets_runtime_hint():
    # Real message seen from LM Studio on the user's PC (2026-12-07).
    msg = ("Failed to load model \"google/gemma-4-12b-qat\". Error: Selected backend advertises invalid, "
           "missing, or non-executable engine protocol executable path 'llama-server.exe'.")
    transport, _ = fake_lmstudio(status=400, error_body={"error": msg})
    with pytest.raises(ModelError) as exc:
        list(ModelClient("http://x/v1", transport=transport).stream_chat("google/gemma-4-12b-qat", []))
    assert exc.value.code == "model.load_failed"
    assert "Runtime" in exc.value.hint


def test_unreachable_server():
    def boom(request):
        raise httpx.ConnectError("refused")

    client = ModelClient("http://127.0.0.1:9/v1", transport=httpx.MockTransport(boom))
    health = client.health()
    assert health["ok"] is False and health["error"]["code"] == "model.unreachable"
    with pytest.raises(ModelError) as exc:
        list(client.stream_chat("m", []))
    assert exc.value.code == "model.unreachable"


def test_health_hides_embedding_models():
    transport, _ = fake_lmstudio(models=("gemma", "text-embedding-nomic"))
    assert ModelClient("http://x/v1", transport=transport).health()["models"] == ["gemma"]


def _lms(loaded, load_status=200):
    import json
    import httpx as _httpx
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v0/models":
            return _httpx.Response(200, json={"data": [{"id": m, "state": "loaded"} for m in loaded]})
        if request.url.path == "/api/v1/models/load":
            if load_status == 200:
                loaded.append(json.loads(request.content)["model"])
                return _httpx.Response(200, json={"status": "loaded"})
            return _httpx.Response(load_status, json={"error": {"message": "Failed to load model: out of memory"}})
        return _httpx.Response(404)
    return _httpx.MockTransport(handler), calls


def test_ensure_loaded_loads_explicitly_only_when_missing():
    from alias.llm import ModelClient
    transport, calls = _lms(["google/gemma-4-12b-qat"])
    ModelClient("http://x/v1", transport=transport).ensure_loaded("google/gemma-4-12b-qat")
    assert ("POST", "/api/v1/models/load") not in calls
    transport, calls = _lms(["text-embedding-nomic-embed-text-v1.5"])
    ModelClient("http://x/v1", transport=transport).ensure_loaded("google/gemma-4-12b-qat")
    assert ("POST", "/api/v1/models/load") in calls


def test_ensure_loaded_reports_load_failure():
    import pytest as _pytest
    from alias.llm import ModelClient, ModelError
    transport, _ = _lms([], load_status=500)
    with _pytest.raises(ModelError) as exc:
        ModelClient("http://x/v1", transport=transport).ensure_loaded("m")
    assert exc.value.code == "model.load_failed"
    transport, _ = _lms([], load_status=404)            # older LM Studio: no load API, fall back to JIT
    ModelClient("http://x/v1", transport=transport).ensure_loaded("m")
