"""Independent standalone HTTP acceptance for the pinned R2.4 reader.

Every row and model response is synthetic. Only the dashboard uses real TCP,
on localhost. The canonical model port HTTP parser sees an in-memory wire.
"""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import socket
import sqlite3
from contextlib import asynccontextmanager, closing
from http.client import HTTPConnection, HTTPResponse
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlencode

import pytest

OWNER = "r2500-fixture-owner"
KEY = "r2500-fixture-key-never-send"
SECRET = "private-foreign-canary"
PROFILE = {"enabled": True, "alias": "review", "provider": "deepseek",
           "model": "deepseek-flash", "key_env": "CYRENE_MODEL_DEEPSEEK_KEY",
           "request_timeout_seconds": 20}
QUESTION = {"request_id": "r2500-first", "scope_id": "demo",
            "question": "Original choice?", "filters": {"project": "included"}}


@pytest.fixture
def standalone(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    monkeypatch.delenv("CYRENE_MODEL_API_KEY", raising=False)
    monkeypatch.setenv("CYRENE_MODEL_DEEPSEEK_KEY", KEY)
    # Never let an unintended model fallback leave the local fixture.
    connect = socket.socket.connect

    def local_only(sock, address):
        if not isinstance(address, tuple) or address[0] != "127.0.0.1":
            raise AssertionError("unexpected network attempt")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    return importlib.import_module("standalone")


def make_source(path, *, wal=False):
    with closing(sqlite3.connect(path)) as db:
        if wal:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.executescript("""
            CREATE TABLE event_stream(id INTEGER,user_id TEXT,role TEXT,content TEXT,created_at REAL);
            CREATE TABLE l2_events(id INTEGER,user_id TEXT,event_time REAL,created_at REAL,content TEXT);
        """)
        db.execute("INSERT INTO l2_events VALUES(1,?,50,50,'verify original')", (OWNER,))
        for i in range(1, 8):
            text = "amber" if i == 1 else "filler" if i < 6 else SECRET
            db.execute("INSERT INTO event_stream VALUES(?,?,'user',?,?)",
                       (i, OWNER if i != 6 else "foreign", text, i))
        db.commit()


def settings(source, *, opt_in=True, network=True):
    return {
        "owner_user_id": OWNER,
        "models": {"default": {"model": "ordinary-chat-fixture", "base_url": "http://127.0.0.1:1/v1"}},
        "memory": {"reflection": {"enabled": False}, "embedding": {"enabled": False},
                   "memory_injection": {"enabled": False}, "core_shadow_enable": False,
                   "core_recall_pilot_enable": False},
        "demiurge_r24": {
            "enabled": opt_in, "database": str(source), "allow_network": network,
            "model_port": dict(PROFILE),
            "thinker": {"enabled": True, "model": "review", "timeout_seconds": 30,
                        "request_timeout_seconds": 20, "scheduler": {"enabled": True},
                        "scopes": {"demo": {"sources": ["event", "l2"], "since": 0, "until": 100,
                                            "projects": {"included": ["l2:1", *[f"event:{i}" for i in range(1, 7)]],
                                                         "other": ["event:7"]},
                                            "links": {"l2:1": ["event:1", "event:7"]}}}},
        },
    }


class Wire:
    def __init__(self, requests):
        self.sock = self
        self.requests = requests

    def connect(self):
        pass

    def settimeout(self, seconds):
        assert seconds > 0

    def close(self):
        pass

    def request(self, method, path, body, headers):
        parsed = json.loads(body)
        assert method == "POST"
        assert headers["Authorization"] == "Bearer " + KEY
        assert parsed["model"] == "deepseek-flash"
        assert "tools" not in parsed
        messages = parsed["messages"]
        assert SECRET not in str(messages) and KEY not in str(messages)
        rows = json.loads(messages[-1]["content"])["evidence"]
        self.requests.append(rows)
        if len(self.requests) == 1:
            assert len(rows) == 5 and "amber" not in str(rows)
            assert any(row["ref"] == "l2:1" and row["raw_link_available"] for row in rows)
            self.answer = {"action": "query", "query": {"from_ref": "l2:1"}}
        else:
            assert len(self.requests) == 2 and len(rows) == 6 and "amber" in str(rows)
            self.answer = {"action": "final", "conclusion": "amber", "reason": "original choice",
                           "unknown": "deployment", "refs": ["event:1"]}

    def makefile(self, mode):
        body = json.dumps({"choices": [{"finish_reason": "stop", "message": {
            "role": "assistant", "content": json.dumps(self.answer),
            "reasoning_content": "hidden-model-canary"}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35}}).encode()
        return io.BytesIO(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)

    def getresponse(self):
        response = HTTPResponse(self)
        response.begin()
        return response


@asynccontextmanager
async def opened(standalone, directory, config):
    chat = standalone.LocalChat(directory, config)
    try:
        chat.start()
        prefix = standalone.PAGE_API_PREFIX + "/thinker_"
        with standalone.LocalHTTPServer(0, chat) as server:
            worker = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            worker.start()
            try:
                def exchange(name, body, auth):
                    headers = {"Content-Type": "application/json"}
                    if auth:
                        headers["Authorization"] = "Bearer " + server.token
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=8)) as conn:
                        conn.request("POST" if body is not None else "GET", prefix + name,
                                     json.dumps(body).encode() if body is not None else None, headers)
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())

                async def http(name, body=None, *, auth=True, expect=200):
                    status, result = await asyncio.to_thread(exchange, name, body, auth)
                    assert status == expect, (name, status, result)
                    return result

                yield http
            finally:
                await asyncio.to_thread(server.shutdown)
                worker.join()
    finally:
        await chat.close()


async def wait_job(http, job_id):
    path = "job_detail?" + urlencode({"job_id": job_id})
    async with asyncio.timeout(15):
        while True:
            detail = await http(path)
            if detail["status"] not in ("queued", "running", "cancelling"):
                return detail
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("wal", [False, True])
def test_r2500_real_dashboard_reader_and_restart(standalone, tmp_path, wal):
    source = tmp_path / "selected.db"
    if wal:
        # A WAL-origin database needs a consistent, dedicated DELETE snapshot.
        origin = tmp_path / "origin-wal.db"
        make_source(origin, wal=True)
        with closing(sqlite3.connect(origin)) as live, closing(sqlite3.connect(source)) as snap:
            live.backup(snap)
            assert snap.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    else:
        make_source(source)
    data_dir = tmp_path / "host"
    data_dir.mkdir()
    original = source.read_bytes()
    requests = []

    async def exercise():
        # On the unmodified baseline this assertion fails before any port import.
        # No test can pass merely by exercising the old thinker implementation.
        with pytest.MonkeyPatch.context() as patch:
            async with opened(standalone, data_dir, settings(source)) as http:
                await http("status", auth=False, expect=403)
                status = await http("status")
                assert status["enabled"] and status["jobs_enabled"]
                assert status["model"] == PROFILE["model"]
                assert status["fallback"] is None
                assert not status["reflection_batches"]
                module = importlib.import_module(
                    standalone.LocalChat.__module__.rsplit(".", 1)[0] + ".demiurge_r24.model_port.client")
                patch.setattr(module, "HTTPSConnection", lambda *args, **kwargs: Wire(requests))
                queued = await http("job_submit", QUESTION)
                job_id = queued["job_id"]
                detail = await wait_job(http, job_id)
                assert detail["status"] == "completed", detail
                assert detail["attempt_no"] == 1
                assert detail["model_calls"] == 2
                assert detail["usage"]["total_tokens"] == 70
                result = detail["result"]
                assert result["conclusion"] == "amber"
                assert result["additional_rounds"] == 1
                assert [s["ref"] for s in result["sources"]] == ["event:1"]
                assert result["sources"][0]["quote"].endswith("user: amber")
                assert (await http("job_submit", QUESTION))["job_id"] == job_id
                assert len(requests) == 2
            async with opened(standalone, data_dir, settings(source)) as http:
                recovered = await wait_job(http, job_id)
                assert recovered["result"] == result
                assert len((await http("jobs"))["jobs"]) == 1
                assert (await http("job_submit", QUESTION))["job_id"] == job_id
                assert len(requests) == 2
        archive = data_dir / "demiurge_r24" / "thinker.db"
        assert archive.is_file()
        assert not (data_dir / "thinker.db").exists()
        assert source.read_bytes() == original
        assert (data_dir / "cyrene_memory.db").read_bytes() != archive.read_bytes()
        with closing(sqlite3.connect(source)) as db:
            assert db.execute("SELECT count(*) FROM event_stream").fetchone() == (7,)
            assert db.execute("SELECT count(*) FROM l2_events").fetchone() == (1,)
        assert all(s.encode() not in archive.read_bytes()
                   for s in (KEY, SECRET, "hidden-model-canary", str(source)))

    asyncio.run(exercise())


def test_r2500_default_and_disabled_do_not_create_archive(standalone, tmp_path):
    source = tmp_path / "nonexistent.db"
    data = tmp_path / "host"
    data.mkdir()

    async def exercise():
        config = settings(source, opt_in=False)
        async with opened(standalone, data, config) as http:
            assert await http("status") == {"enabled": False}
            await http("job_submit", QUESTION, expect=404)
        config.pop("demiurge_r24")
        async with opened(standalone, data, config) as http:
            assert await http("status") == {"enabled": False}
            await http("job_submit", QUESTION, expect=404)
        assert not source.exists()
        assert not (data / "demiurge_r24" / "thinker.db").exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("active", [False, True])
def test_r2500_wal_source_requires_dedicated_snapshot(standalone, tmp_path, active):
    source = tmp_path / "wal.db"
    make_source(source, wal=True)
    data = tmp_path / "host"
    data.mkdir()
    keeper = sqlite3.connect(source) if active else None
    try:
        if keeper:
            keeper.execute("INSERT INTO l2_events VALUES(2,?,51,51,'pending journal')", (OWNER,))
            keeper.commit()
            assert source.with_name("wal.db-wal").exists()
        originals = {p: p.read_bytes() for p in tmp_path.glob("wal.db*")}
        with pytest.raises(ValueError):
            standalone.LocalChat(data, settings(source))
        assert {p: p.read_bytes() for p in tmp_path.glob("wal.db*")} == originals
        assert not (data / "demiurge_r24" / "thinker.db").exists()
    finally:
        if keeper:
            keeper.close()


def test_r2500_legacy_positive_control(standalone, tmp_path):
    data = tmp_path / "host"
    data.mkdir()
    config = settings(tmp_path / "missing.db", opt_in=False)
    config["thinker"] = {"enabled": True, "model": "default", "timeout_seconds": 30,
                         "scopes": {"demo": {"event_ids": [1], "task_ids": [],
                                             "since": 0, "until": 100}}}

    async def exercise():
        async with opened(standalone, data, config) as http:
            status = await http("status")
            assert status["enabled"] and status["model"] == "ordinary-chat-fixture"
            assert not status["jobs_enabled"]
        assert (data / "thinker.db").exists()
        assert not (data / "demiurge_r24" / "thinker.db").exists()

    asyncio.run(exercise())


def test_r2500_cancel_late_model_result_and_restart(standalone, tmp_path, monkeypatch):
    source = tmp_path / "selected.db"
    make_source(source)
    data = tmp_path / "host"
    data.mkdir()
    original = source.read_bytes()
    requests = []
    entered, release, finished = Event(), Event(), Event()

    class BlockedWire(Wire):
        def request(self, *args, **kwargs):
            super().request(*args, **kwargs)
            entered.set()
            try:
                assert release.wait(12), "fixture never released model"
                self.answer = {"action": "final", "conclusion": "late-candidate",
                               "reason": "late", "unknown": "late", "refs": ["l2:1"]}
            finally:
                finished.set()

    async def exercise():
        try:
            async with opened(standalone, data, settings(source)) as http:
                assert (await http("status"))["enabled"]
                module = importlib.import_module(
                    standalone.LocalChat.__module__.rsplit(".", 1)[0] + ".demiurge_r24.model_port.client")
                monkeypatch.setattr(module, "HTTPSConnection", lambda *args, **kwargs: BlockedWire(requests))
                job_id = (await http("job_submit", QUESTION))["job_id"]
                assert await asyncio.to_thread(entered.wait, 10)
                cancellation = await http("job_cancel", {"job_id": job_id})
                assert cancellation["status"] in {"cancelling", "cancelled"}
                release.set()
                assert await asyncio.to_thread(finished.wait, 10)
                detail = await wait_job(http, job_id)
                assert detail["status"] == "cancelled", detail
                assert "late-candidate" not in str(detail)
            async with opened(standalone, data, settings(source)) as http:
                recovered = await wait_job(http, job_id)
                assert recovered["status"] == "cancelled"
                assert "late-candidate" not in str(recovered)
                assert len(requests) == 1
                assert len((await http("jobs"))["jobs"]) == 1
            assert source.read_bytes() == original
        finally:
            release.set()

    asyncio.run(exercise())


def test_r2500_cancel_during_socket_setup_never_posts(standalone, tmp_path, monkeypatch):
    """The actual host job cancellation precedes transport return from settimeout."""
    source = tmp_path / "selected.db"
    make_source(source)
    data = tmp_path / "host"
    data.mkdir()
    original = source.read_bytes()
    posts = []
    setup, release, closed = Event(), Event(), Event()

    class SetupWire(Wire):
        def settimeout(self, seconds):
            super().settimeout(seconds)
            setup.set()
            assert release.wait(12), "fixture never released socket setup"

        def request(self, *args, **kwargs):
            posts.append("POST")
            return super().request(*args, **kwargs)

        def close(self):
            closed.set()

    async def exercise():
        try:
            async with opened(standalone, data, settings(source)) as http:
                assert (await http("status"))["enabled"]
                module = importlib.import_module(
                    standalone.LocalChat.__module__.rsplit(".", 1)[0] + ".demiurge_r24.model_port.client")
                monkeypatch.setattr(module, "HTTPSConnection", lambda *args, **kwargs: SetupWire([]))
                job_id = (await http("job_submit", QUESTION))["job_id"]
                assert await asyncio.to_thread(setup.wait, 10)
                assert not posts
                cancellation = await http("job_cancel", {"job_id": job_id})
                assert cancellation["status"] in {"cancelling", "cancelled"}
                # Releasing immediately after the independent HTTP cancel reply
                # tests the persistent boundary, not only coroutine cancellation.
                release.set()
                assert await asyncio.to_thread(closed.wait, 10)
                detail = await wait_job(http, job_id)
                assert detail["status"] == "cancelled", detail
                assert detail["attempt_no"] == 1
                assert not posts
            async with opened(standalone, data, settings(source)) as http:
                recovered = await wait_job(http, job_id)
                assert recovered["status"] == "cancelled"
                assert recovered["attempt_no"] == 1
                assert len((await http("jobs"))["jobs"]) == 1
                assert not posts
            assert source.read_bytes() == original
        finally:
            release.set()

    asyncio.run(exercise())
