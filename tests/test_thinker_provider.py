"""No credentials, external network, personal records or real provider."""
import asyncio
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from standalone import LocalChat
from thinker import build
from thinker.metrics import counts, estimate

ChatModel = sys.modules[LocalChat.__module__].ChatModel
SCOPE = {"event_ids": [1], "task_ids": [], "since": 0, "until": 200}
REQUEST = {"request_id": "one", "question": "为何改动", "scope_id": "demo"}


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.delenv("R2_FAKE_KEY", raising=False)
    seen = []
    with closing(sqlite3.connect(tmp_path / "cyrene_memory.db")) as db:
        db.executescript("""
        CREATE TABLE event_stream(id, user_id, created_at, role, content);
        INSERT INTO event_stream VALUES (1,'demo',100,'user','Synthetic evidence');
        """)

    class Mock(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(req)
            name = req["model"]
            if name == "slow":
                time.sleep(0.4)
            if name in ("busy", "denied", "slow"):
                self.send_response(401 if name == "denied" else 429)
                self.send_header("Retry-After", "12")
                self.end_headers()
                self.wfile.write(b"private upstream response")
                return
            content = "OK" if len(req["messages"]) == 1 else json.dumps({
                "reason": "Evidence", "conclusion": "Changed", "unknown": "", "refs": ["event:1"]})
            payload = {
                "model": name, "id": "response-01",
                "choices": [{"message": {"content": content},
                             "finish_reason": "length" if name == "short" else "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                          "total_tokens": 12, "extra": "not for logs"}}
            self.send_response(200)
            self.send_header("x-request-id", "req-01")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Mock) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            url = "http://127.0.0.1:%d/v1" % server.server_port

            def make(primary="good", **opts):
                configs = {a: {"base_url": url, "api_key_env": "R2_FAKE_KEY", "model": m}
                           for a, m in (("p", primary), ("b", "backup"))}
                settings = {"enabled": True, "model": "p", "models": configs,
                            "system_prompt": "separate prompt", "scopes": {"demo": SCOPE}, **opts}
                return build(tmp_path, "demo", settings, {}, factory=ChatModel)
            yield make, seen
        finally:
            server.shutdown()
            thread.join()


async def run(app, probe=False, **opts):
    assert app
    body = {"request_id": "test"} if probe else {**REQUEST, **opts}
    ticket = await app.request("POST", "probe" if probe else "submit", {}, body)
    await asyncio.wait_for(app.active, timeout=5)
    return app.archive.read(ticket["run_id"])


def test_probe_only_fixed_payload(fixture):
    make, seen = fixture
    result = asyncio.run(run(make(), True))
    assert result["status"] == "completed"
    assert seen == [{"model": "good", "messages": [{"role": "user", "content": "Reply with OK only."}]}]
    info = result["attempts"][0]
    assert info["request_id"] == "req-01" and info["response_id"] == "response-01"
    assert info["finish_reason"] == "stop" and info["estimated_cost"] is None
    assert result["usage"]["total_tokens"] == 12 and "extra" not in result["usage"]


def test_per_job_prompt_rates_and_retry(fixture):
    make, seen = fixture
    app = make(rates_per_million={"p": {"currency": "CNY", "input": 1, "output": 2}})
    async def exercise():
        result = await run(app, system_prompt="custom")
        assert result["status"] == "completed"
        assert result["attempts"][0]["estimated_cost"]["amount"] == "0.000014"
        assert seen[0]["messages"][0]["content"].startswith("custom")
        assert "Synthetic evidence" in str(seen) and "tools" not in seen[0]
        with pytest.raises(ValueError):
            await run(app, system_prompt="different")
        assert len(seen) == 1
    asyncio.run(exercise())


@pytest.mark.parametrize("primary,state,attempts", [
    ("busy", "completed", 2), ("denied", "failed", 1), ("short", "failed", 1),
    ("slow", "timed_out", 1)])
def test_bounded_fallback(fixture, primary, state, attempts):
    make, seen = fixture
    app = make(primary, fallback_model="b", timeout_seconds=0.15 if primary == "slow" else 3)
    result = asyncio.run(run(app))
    assert result["status"] == state
    assert len(seen) == attempts and result["degraded"] == (attempts == 2)
    assert "private upstream response" not in str(result)
    if primary == "busy":
        assert result["actual_model"] == "backup"
        assert result["attempts"][0]["retry_after"] == 12
    if primary == "short":
        assert result["usage"]["total_tokens"] == 12


def test_probe_no_fallback(fixture):
    make, seen = fixture
    result = asyncio.run(run(make("busy", fallback_model="b"), True))
    assert result["status"] == "failed" and len(seen) == 1


def test_missing_secret_never_opens_network(fixture, monkeypatch):
    make, seen = fixture
    client_module = sys.modules[ChatModel.__module__]
    monkeypatch.setattr(client_module, "build_opener", lambda *_: pytest.fail("network"))
    app = make(models={"p": {"model": "fixture", "base_url": "https://example.invalid",
                             "api_key_env": "R2_FAKE_KEY"}})
    result = asyncio.run(run(app, True))
    assert "密钥" in result["error"] and not seen


def test_counts_missing_and_cached():
    assert counts(None) is None
    assert counts({"prompt_tokens": True, "completion_tokens": -1}) is None
    rate = {"hit": 1, "miss": 2, "output": 3, "currency": "CNY"}
    assert estimate({"prompt_tokens": 8}, rate) is None
    assert estimate({"prompt_cache_hit_tokens": 1, "prompt_cache_miss_tokens": 2,
                     "completion_tokens": 3}, rate)["amount"] == "0.000014"
