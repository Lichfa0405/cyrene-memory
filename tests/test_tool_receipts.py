"""Synthetic loopback and SQLite tests. No tool or model is executed."""
import asyncio
import copy
import logging
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest

import tool_receipts
from remote_memory import RemoteMemory, MemoryBridgeError
from storage import CyreneStorage

LOG = logging.getLogger("receipt-test")
IDENTITY = dict(sender_id="owner", platform_id="fixture", session_id="session")
FIELDS = dict(name="sample", arguments="synthetic", output="fixture-output")
KEY = "a" * 32


def client(monkeypatch, port=1, enabled=True):
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", "b" * 48)
    return RemoteMemory(dict(endpoint=f"http://127.0.0.1:{port}", platform_id="fixture",
                             sender_id="owner", tool_receipts_enabled=enabled))


@pytest.fixture
def record(tmp_path):
    store = CyreneStorage(str(tmp_path / "synthetic.db"))
    plugin = SimpleNamespace(storage=store, inject_enabled=True, _is_private_chat=lambda _: True,
                             _is_cron_event=lambda _: False, _tool_evidence_dir=lambda: tmp_path)
    event = SimpleNamespace(get_sender_id=lambda: "owner", get_platform_id=lambda: "fixture",
                            get_session_id=lambda: "session", unified_msg_origin="fixture:private:session")
    return plugin, event


def test_competing_writers_and_modified_replay(record, tmp_path):
    plugin, event = record
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda _: tool_receipts.record(*record, KEY, **FIELDS), range(16)))
    assert sum(not r["duplicate"] for r in replies) == 1
    assert len({r["event_id"] for r in replies}) == 1
    for k in FIELDS:
        with pytest.raises(ValueError, match="conflict"):
            tool_receipts.record(*record, KEY, **{**FIELDS, k: "changed"})
    with closing(plugin.storage._conn()) as db:
        row, = db.execute("select * from event_stream").fetchall()
        assert row["id"] == replies[0]["event_id"]
        assert row["kind"] == row["role"] == "tool"
        assert Path(row["ref"]).read_text() == FIELDS["output"]
        assert Path(row["ref"]).stat().st_mode & 0o077 == 0
        assert len(list(tmp_path.glob("*.txt"))) == 1
        assert not db.execute("select 1 from raw_logs").fetchone()
        db.execute("delete from event_stream")
        db.commit()
    with pytest.raises(ValueError, match="missing"):
        tool_receipts.record(*record, KEY, **FIELDS)


def test_atomic_failure(record, tmp_path):
    plugin, _ = record
    tool_receipts.record(*record, "b"*32, **{**FIELDS, "output": ""})
    with closing(plugin.storage._conn()) as db:
        db.execute("""CREATE TRIGGER reject BEFORE INSERT ON tool_bridge_receipts
                    BEGIN SELECT RAISE(ABORT,'test rollback'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            tool_receipts.record(*record, KEY, **FIELDS)
        assert not list(tmp_path.glob("*.txt"))
        for table in ("event_stream", "tool_bridge_receipts"):
            assert db.execute("select count(*) from " + table).fetchone()[0] == 1
        db.execute("drop trigger reject")
        plugin._tool_evidence_dir = lambda: tmp_path / "absent"
        with pytest.raises(FileNotFoundError):
            tool_receipts.record(*record, KEY, **FIELDS)
        assert db.execute("select count(*) from event_stream").fetchone()[0] == 1


def test_real_hook_http_lost_ack_and_replay(tmp_path, monkeypatch):
    from standalone import LocalChat, LocalHTTPServer
    app = sys.modules[LocalChat.__module__]
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", "b" * 48)
    cfg = {"owner_user_id": "owner",
           "models": {"default": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}},
           "memory": {"reflection": {"enabled": False}, "embedding": {"enabled": False},
                      "memory_injection": {"enabled": True}, "core_shadow_enable": False,
                      "core_recall_pilot_enable": False},
           "astrbot_bridge": {"enabled": True, "platform_id": "fixture", "sender_id": "owner"}}

    async def run():
        chat = LocalChat(tmp_path, cfg)
        try:
            with LocalHTTPServer(0, chat) as server:
                thread = Thread(target=server.serve_forever, args=(.05,), daemon=True)
                thread.start()
                try:
                    c = client(monkeypatch, server.server_port)
                    with pytest.raises(MemoryBridgeError):
                        await c.call(IDENTITY, "tool_receipt", receipt_id=KEY, **FIELDS)
                    chat.tool_receipts_enabled = True
                    plugin = copy.copy(chat.plugin)
                    plugin.remote_memory = c
                    c._RECEIPT_DELAYS = (0, .01, .01)
                    post, sent, replies = c._post, [], []

                    def flaky(payload):
                        sent.append(payload)
                        if len(sent) == 1:
                            raise MemoryBridgeError("offline")
                        result = post(payload)
                        replies.append(result)
                        if len(sent) == 2:
                            raise MemoryBridgeError("ACK lost")
                        return result

                    c._post = flaky
                    event = app.AstrMessageEvent("", "owner", "session", namespace="fixture")
                    async with chat.lock:
                        await plugin.on_tool_respond(event, SimpleNamespace(name="sample"),
                                                     {}, SimpleNamespace(content=["synthetic"]))
                        await asyncio.wait_for(asyncio.gather(*tuple(c._receipts)), 4)
                    assert len(sent) == 3 and sent[0] == sent[1] == sent[2]
                    assert sent[0]["action"] == "tool_receipt"
                    assert [r["duplicate"] for r in replies] == [False, True]
                    assert replies[0]["event_id"] == replies[1]["event_id"]
                    c._post = post
                    for change in ({"sender_id": "other"}, {"session_id": "other"},
                                   {"platform_id": "other"}, {"receipt_id": "bad"}):
                        with pytest.raises(MemoryBridgeError):
                            await asyncio.to_thread(post, {**sent[0], **change})
                    # Identical output on a distinct tool hook is a distinct event.
                    await plugin.on_tool_respond(event, SimpleNamespace(name="sample"), {},
                                                 SimpleNamespace(content=["synthetic"]))
                    await asyncio.gather(*tuple(c._receipts))
                    with closing(chat.plugin.storage._conn()) as db:
                        assert db.execute("select count(*) from event_stream where kind='tool'").fetchone()[0] == 2
                    big = await c.call(IDENTITY, "tool_receipt", receipt_id=KEY,
                                       **{**FIELDS, "output": "🌸"*200000})
                    assert big["ok"]
                    chat.plugin.inject_enabled = False
                    assert (await c.call(IDENTITY, "tool_result", **FIELDS)) == {"ok": False}
                    with pytest.raises(MemoryBridgeError):
                        await c.call(IDENTITY, "tool_receipt", receipt_id="c"*32, **FIELDS)
                finally:
                    await asyncio.to_thread(server.shutdown)
                    thread.join()
        finally:
            await chat.close()
    asyncio.run(run())


def test_queue_bounds_and_shutdown(monkeypatch, caplog):
    async def run():
        c = client(monkeypatch)
        calls = []

        async def wait(*args, **kwargs):
            calls.append(kwargs)
            await asyncio.Event().wait()

        c.call = wait
        ids = [c.queue_receipt(IDENTITY, FIELDS, LOG) for _ in range(32)]
        assert len(set(ids)) == 32 and None not in ids
        assert c.queue_receipt(IDENTITY, FIELDS, LOG) is None
        await asyncio.sleep(.02)
        assert len(calls) == 2
        await c.close_receipts(LOG)
        assert not c._receipts and c.queue_receipt(IDENTITY, FIELDS, LOG) is None
        assert client(monkeypatch, enabled="true").receipts_enabled is False
    asyncio.run(run())
    assert FIELDS["output"] not in caplog.text


@pytest.mark.parametrize("status,expected", [(403, 1), (404, 1), (503, 3), (429, 3), (200, 1)])
def test_rejection_and_no_false_ack(monkeypatch, caplog, status, expected):
    import remote_memory as transport
    from urllib.error import HTTPError
    from io import BytesIO
    calls = []

    def respond(req, **kwargs):
        calls.append(req)
        if status == 200:
            return BytesIO(b'{"ok":true,"event_id":1,"receipt_id":"wrong","duplicate":false}')
        raise HTTPError(req.full_url, status, "fixture", {}, None)

    monkeypatch.setattr(transport, "build_opener", lambda *args: SimpleNamespace(open=respond))

    async def run():
        c = client(monkeypatch)
        c._RECEIPT_DELAYS = (0, 0, 0)
        c.queue_receipt(IDENTITY, FIELDS, LOG)
        await asyncio.gather(*tuple(c._receipts))
    asyncio.run(run())
    assert len(calls) == expected
    assert "最终未确认" in caplog.text and FIELDS["output"] not in caplog.text


def test_real_outage(tmp_path, monkeypatch):
    """Optional wall-clock drill uses the same assertions as the fast test."""
    import os
    import socket
    from standalone import LocalChat, LocalHTTPServer
    real_time = os.environ.get("CYRENE_DRILL_20S") == "1"

    async def run():
        # Bound but not listening: connection refused, no port reuse by a peer.
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
            c = client(monkeypatch, port)
            if not real_time:
                c._RECEIPT_DELAYS = (0, .05, .1, .2, .4)
            cfg = {"owner_user_id": "owner",
                   "models": {"default": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}},
                   "memory": {"reflection": {"enabled": False}, "embedding": {"enabled": False},
                              "core_shadow_enable": False, "core_recall_pilot_enable": False},
                   "astrbot_bridge": {"enabled": True, "platform_id": "fixture", "sender_id": "owner",
                                      "tool_receipts_enabled": True}}
            chat = LocalChat(tmp_path, cfg)
            failed = asyncio.Event()
            failures, acks = [], []
            call = c.call

            async def count(*args, **kw):
                try:
                    response = await call(*args, **kw)
                except MemoryBridgeError:
                    failures.append(kw["receipt_id"])
                    if len(set(failures)) == 2:
                        failed.set()
                    raise
                acks.append(response)
                return response

            c.call = count
            ids = {c.queue_receipt(IDENTITY, FIELDS, LOG) for _ in range(2)}
            await asyncio.wait_for(failed.wait(), 3)
            if real_time:
                await asyncio.sleep(20)
        try:
            with LocalHTTPServer(port, chat) as server:
                thread = Thread(target=server.serve_forever, args=(.05,), daemon=True)
                thread.start()
                try:
                    await asyncio.wait_for(asyncio.gather(*tuple(c._receipts)), 20)
                    assert len(acks) == 2 and set(failures) == ids == {r["receipt_id"] for r in acks}
                    assert all(r["ok"] and not r["duplicate"] for r in acks)
                    if real_time:
                        assert len(failures) == 10
                    with closing(chat.plugin.storage._conn()) as db:
                        assert db.execute("select count(*) from event_stream where kind='tool'").fetchone()[0] == 2
                finally:
                    await asyncio.to_thread(server.shutdown)
                    thread.join()
        finally:
            await chat.close()
    asyncio.run(run())
