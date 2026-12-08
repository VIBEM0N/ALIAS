"""The local server serves only ALIAS's own page on this PC."""

from fastapi.testclient import TestClient

from alias.server import LOOPBACK_HOSTS, request_refusal
from tests.conftest import fake_lmstudio, make_app


def test_dns_rebinding_host_is_refused(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    assert client.get("/api/health").status_code == 200
    r = client.get("/api/conversations", headers={"host": "evil.example:8627"})
    assert r.status_code == 403 and "own page" in r.text


def test_cross_site_writes_are_refused(store, settings_box, tmp_path):
    transport, _ = fake_lmstudio()
    client = TestClient(make_app(store, settings_box, transport, tmp_path))
    bad = [{"origin": "https://evil.example"}, {"origin": "null"}, {"sec-fetch-site": "cross-site"}]
    for headers in bad:
        assert client.put("/api/modules/python_runner", json={"enabled": True}, headers=headers).status_code == 403
    assert client.post("/api/conversations", json={}, headers={"origin": "http://testserver"}).status_code == 200
    assert client.post("/api/conversations", json={}).status_code == 200          # scripts send no Origin
    # Reads from another site are left to the browser's same-origin policy (no CORS headers are sent).
    assert client.get("/api/health", headers={"origin": "https://evil.example"}).status_code == 200


def test_host_parsing():
    ok = LOOPBACK_HOSTS
    assert request_refusal({"host": "127.0.0.1:8627"}, "GET", ok) == ""
    assert request_refusal({"host": "localhost:8627"}, "GET", ok) == ""
    assert request_refusal({"host": "[::1]:8627"}, "GET", ok) == ""
    assert request_refusal({"host": "127.0.0.1.evil.example"}, "GET", ok)
    assert request_refusal({"host": ""}, "GET", ok)
    assert request_refusal({"host": "127.0.0.1:8627", "origin": "http://localhost:8627"}, "POST", ok) == ""
    assert request_refusal({"host": "127.0.0.1:8627", "origin": "http://localhost.evil.example"}, "POST", ok)
