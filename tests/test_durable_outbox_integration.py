"""Synthetic integration: completed-tool callback, real transport, recovery.

No tool/provider is ever executed. The number of callback invocations is the
proxy for already-executed tools; service DB rows are independently counted.
"""
import asyncio
import copy
import logging
import sqlite3
import sys
from contextlib import asynccontextmanager, closing
from threading import Thread
from types import SimpleNamespace

import pytest

from remote_memory import MemoryBridgeError, RemoteMemory

LOG = logging.getLogger("durable-outbox-fixture")
IDENTITY = dict(sender_id="owner", platform_id="fixture", session_id="session")
FIELDS = dict(name="sample", arguments="fixture", output="fixture-result")


def config(port=1, **overrides):
    return dict(endpoint=f"http://127.0.0.1:{port}", platform_id="fixture",
                sender_id="owner", tool_receipts_enabled=True,
                durable_outbox_enabled=True, durable_outbox_allowed_tools=["sample"],
                **overrides)


def make_client(monkeypatch, path, port=1, **overrides):
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", "b" * 48)
    conf = config(port)
    conf.update(overrides)
    client = RemoteMemory(conf, outbox_path=path)
    client._OUTBOX_POLL = .03
    return client


async def eventually(client, predicate, timeout=5):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        rows = await client.inspect_receipts()
        if predicate(rows):
            return rows
        await asyncio.sleep(.03)
    raise AssertionError("durable queue condition did not become true")


@asynccontextmanager
async def server_fixture(tmp_path, monkeypatch, platforms=("fixture",)):
    from standalone import LocalChat, LocalHTTPServer
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", "b" * 48)
    tmp_path.mkdir()
    cfg = {"owner_user_id": "owner",
           "models": {"default": {"model": "fixture", "base_url": "http://127.0.0.1:1/v1"}},
           "memory": {"reflection": {"enabled": False}, "embedding": {"enabled": False},
                      "memory_injection": {"enabled": True}, "core_shadow_enable": False,
                      "core_recall_pilot_enable": False},
           "astrbot_bridge": {"enabled": True, "platform_id": platforms[0],
                              "platform_ids": list(platforms), "sender_id": "owner",
                              "tool_receipts_enabled": True}}
    chat = LocalChat(tmp_path, cfg)
    try:
        with LocalHTTPServer(0, chat) as server:
            thread = Thread(target=server.serve_forever, args=(.03,), daemon=True)
            thread.start()
            try:
                yield chat, server.server_port
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()
    finally:
        await chat.close()


def event_for(chat, *, sender="owner", platform="fixture"):
    module = sys.modules[type(chat).__module__]
    return module.AstrMessageEvent("", sender, "session", namespace=platform)


async def hook(chat, client, *, sender="owner", platform="fixture", output=FIELDS["output"]):
    plugin = copy.copy(chat.plugin)
    plugin.remote_memory = client
    await plugin.on_tool_respond(event_for(chat, sender=sender, platform=platform),
                                 SimpleNamespace(name="sample"), {},
                                 SimpleNamespace(content=output))


def service_rows(chat):
    with closing(chat.plugin.storage._conn()) as db:
        receipts = db.execute("SELECT receipt_id,event_id FROM tool_bridge_receipts ORDER BY receipt_id").fetchall()
        count = db.execute("SELECT count(*) FROM event_stream WHERE kind='tool'").fetchone()[0]
        return [(r[0], r[1]) for r in receipts], count


def test_real_hook_lost_ack_restart_duplicate_without_new_hook(tmp_path, monkeypatch):
    async def run():
        async with server_fixture(tmp_path / "service", monkeypatch) as (chat, port):
            path = tmp_path / "outbox" / "receipts.db"
            first = make_client(monkeypatch, path, port)
            post, sent = first._post, []

            def lost_ack(payload):
                sent.append(dict(payload))
                result = post(payload)
                assert result["ok"] and not result["duplicate"]
                raise MemoryBridgeError("fixture ACK loss")

            first._post = lost_ack
            await hook(chat, first)
            rows = await eventually(first, lambda r: len(r) == 1 and r[0]["state"] == "pending"
                                    and r[0]["attempts"] == 1)
            key = rows[0]["receipt_id"]
            receipts, count = service_rows(chat)
            assert count == 1 and receipts[0][0] == key
            await first.close_receipts(LOG)
            # New client receives no callback; startup recovery alone sends.
            recovered = make_client(monkeypatch, path, port)
            second_post = recovered._post

            def observed(payload):
                sent.append(dict(payload))
                return second_post(payload)

            recovered._post = observed
            try:
                recovered.start_background(LOG)
                await recovered._outbox_startup
                rows = await eventually(recovered, lambda r: r and r[0]["state"] == "confirmed")
                assert rows[0]["receipt_id"] == key and rows[0]["duplicate"] is True
                assert rows[0]["event_id"] == receipts[0][1] and rows[0]["byte_count"] == 0
                assert rows[0]["attempts"] == 2
                assert len(sent) == 2 and sent[0] == sent[1]
                assert set(sent[0]) == {"action", "receipt_id", "platform_id", "sender_id",
                                         "session_id", "name", "arguments", "output"}
                assert service_rows(chat) == (receipts, 1)
            finally:
                await recovered.close_receipts(LOG)

    asyncio.run(run())


def test_hook_denies_sensitive_oversize_before_old_truncation(tmp_path, monkeypatch, caplog):
    async def run():
        async with server_fixture(tmp_path / "service", monkeypatch) as (chat, port):
            # Other test modules install an AstrBot import stub at collection.
            # Bind the actual hook module's logger explicitly so this fixture
            # always observes the same warning and redaction boundary.
            monkeypatch.setitem(chat.plugin.on_tool_respond.__func__.__globals__,
                                "logger", LOG)
            caplog.set_level(logging.WARNING, logger=LOG.name)
            c = make_client(monkeypatch, tmp_path / "outbox" / "receipts.db", port)
            calls = []

            async def no_call(*args, **kwargs):
                calls.append(kwargs)
                raise AssertionError("forbidden HTTP submission")

            c.call = no_call
            try:
                await hook(chat, c, output="password=fixture-secret")
                # This would have been clipped before the late sensitive label.
                await hook(chat, c, output=("文" * 200000) + "password=fixture-tail")
                assert await c.inspect_receipts() == []
                assert calls == []
                assert "fixture-secret" not in caplog.text and "fixture-tail" not in caplog.text
                assert "未确认" in caplog.text
            finally:
                await c.close_receipts(LOG)

    asyncio.run(run())


def test_revoked_webchat_original_actor_after_restart(tmp_path, monkeypatch):
    async def run():
        async with server_fixture(tmp_path / "service", monkeypatch, ("fixture", "webchat")) as (chat, port):
            path = tmp_path / "outbox" / "receipts.db"
            c = make_client(monkeypatch, path, port, platform_ids=["fixture", "webchat"],
                            sender_ids=["owner", "astrbot"])

            async def offline(*args, **kwargs):
                raise MemoryBridgeError("fixture offline")

            c.call = offline
            await hook(chat, c, sender="astrbot", platform="webchat")
            rows = await eventually(c, lambda r: r and r[0]["state"] == "pending"
                                    and r[0]["attempts"] == 1)
            key = rows[0]["receipt_id"]
            await c.close_receipts(LOG)
            recovered = make_client(monkeypatch, path, port,
                                    platform_ids=["fixture", "webchat"], sender_ids=["owner"])
            calls = []

            async def forbidden(*args, **kwargs):
                calls.append(kwargs)
                raise AssertionError("revoked actor submitted")

            recovered.call = forbidden
            try:
                await recovered.start_receipts(LOG)
                rows = await eventually(recovered, lambda r: r and r[0]["state"] == "review")
                assert rows[0]["receipt_id"] == key and rows[0]["reason"] == "authorization_denied"
                assert rows[0]["byte_count"] == 0 and not calls
                assert await recovered.reconsider_receipt(key, LOG) is False
            finally:
                await recovered.close_receipts(LOG)

    asyncio.run(run())


def test_durable_opt_in_unavailable_no_legacy_fallback(tmp_path, monkeypatch, caplog):
    async def run():
        path = tmp_path / "outbox" / "receipts.db"
        path.parent.mkdir(mode=0o700)
        path.write_text("corrupted queue fixture")
        path.chmod(0o600)
        original = path.read_bytes()
        c = make_client(monkeypatch, path)
        calls = []

        async def no_call(*args, **kwargs):
            calls.append(kwargs)

        c.call = no_call
        assert await c.record_receipt(IDENTITY, FIELDS, LOG) is None
        assert not c._receipts and calls == [] and path.read_bytes() == original
        assert "未确认" in caplog.text and FIELDS["output"] not in caplog.text
        await c.close_receipts(LOG)

    asyncio.run(run())


def test_invalid_ack_manual_reconsider_same_record(tmp_path, monkeypatch):
    async def run():
        async with server_fixture(tmp_path / "service", monkeypatch) as (chat, port):
            c = make_client(monkeypatch, tmp_path / "outbox" / "receipts.db", port)
            post, sent = c._post, []

            def wrong(payload):
                sent.append(dict(payload))
                # It claims success but cannot be accepted as a SQLite event ID.
                return {"ok": True, "receipt_id": payload["receipt_id"],
                        "event_id": 2**70, "duplicate": False}

            c._post = wrong
            try:
                key = await c.record_receipt(IDENTITY, FIELDS, LOG)
                rows = await eventually(c, lambda r: r and r[0]["state"] == "review")
                assert rows[0]["reason"] == "invalid_ack" and rows[0]["attempts"] == 1

                def actual(payload):
                    sent.append(dict(payload))
                    return post(payload)

                c._post = actual
                assert await c.reconsider_receipt(key, LOG) is True
                rows = await eventually(c, lambda r: r and r[0]["state"] == "confirmed")
                assert rows[0]["attempts"] == 2 and rows[0]["receipt_id"] == key
                assert sent[0] == sent[1]
                assert service_rows(chat)[1] == 1
            finally:
                await c.close_receipts(LOG)

    asyncio.run(run())


def test_default_off_no_durable_file_and_both_switches_required(tmp_path, monkeypatch):
    async def run():
        path = tmp_path / "outbox" / "receipts.db"
        c = make_client(monkeypatch, path, durable_outbox_enabled=False)
        assert await c.start_receipts(LOG) is False
        assert not path.exists()
        await c.close_receipts(LOG)
        c = make_client(monkeypatch, path, tool_receipts_enabled=False)
        assert await c.record_receipt(IDENTITY, FIELDS, LOG) is None
        assert not path.exists() and not c._receipts
        await c.close_receipts(LOG)

    asyncio.run(run())


def test_startup_busy_then_retry_without_new_record(tmp_path, monkeypatch):
    async def run():
        async with server_fixture(tmp_path / "service", monkeypatch) as (chat, port):
            path = tmp_path / "outbox" / "receipts.db"
            seed = make_client(monkeypatch, path, port)
            queue = await asyncio.to_thread(seed._open_outbox)
            # Actual pending row already exists before any current client event.
            key = "c" * 32
            queue.enqueue(IDENTITY, {**FIELDS, "receipt_id": key})
            recovered = make_client(monkeypatch, path, port)
            db = sqlite3.connect(path)
            db.execute("BEGIN IMMEDIATE")
            try:
                recovered.start_background(LOG)
                await asyncio.sleep(1.5)
                db.rollback()
            finally:
                db.close()
            try:
                await recovered._outbox_startup
                rows = await eventually(recovered, lambda r: r and r[0]["state"] == "confirmed")
                assert rows[0]["receipt_id"] == key and service_rows(chat)[1] == 1
            finally:
                await recovered.close_receipts(LOG)

    asyncio.run(run())


def test_config_unsafe_lease_pauses_without_blocking_chat(tmp_path, monkeypatch):
    async def run():
        c = make_client(monkeypatch, tmp_path / "outbox" / "receipts.db",
                        durable_outbox_lease_seconds=1)
        assert await c.start_receipts(LOG) is False
        assert c._outbox_failed
        assert await c.record_receipt(IDENTITY, FIELDS, LOG) is None

        # Independent ordinary bridge call unaffected by queue failure.
        observed = []

        def post(payload):
            observed.append(payload)
            return {"ok": True, "prefix": "fixture"}

        c._post = post
        assert await c.call(IDENTITY, "prepare") == {"ok": True, "prefix": "fixture"}
        assert observed[0]["action"] == "prepare"
        await c.close_receipts(LOG)

    asyncio.run(run())


def test_actual_plugin_initialize_recovers_when_constructed_outside_loop(tmp_path, monkeypatch):
    """AstrBot initialize seam via existing offline Star host compatibility."""
    async def run():
        async with server_fixture(tmp_path / "service", monkeypatch) as (chat, port):
            path = tmp_path / "outbox" / "receipts.db"
            app_module = sys.modules[type(chat).__module__]
            plugin = await asyncio.to_thread(
                app_module.CyreneMemoryPlugin, app_module.Context(),
                {"remote_memory": {**config(port), "enabled": True}})
            client = plugin.remote_memory
            client._outbox_path = path
            client._OUTBOX_POLL = .03
            assert client._outbox_startup is None
            assert not hasattr(plugin, "storage")
            queue = await asyncio.to_thread(client._open_outbox)
            key = "d" * 32
            queue.enqueue(IDENTITY, {**FIELDS, "receipt_id": key})
            try:
                await plugin.initialize()
                rows = await eventually(client, lambda r: r and r[0]["state"] == "confirmed")
                assert rows[0]["receipt_id"] == key
                assert service_rows(chat)[1] == 1
            finally:
                await plugin.terminate()
            assert client._outbox_worker.done()

    asyncio.run(run())


def test_persistence_thread_does_not_block_other_bridge_call(tmp_path, monkeypatch):
    async def run():
        path = tmp_path / "outbox" / "receipts.db"
        c = make_client(monkeypatch, path)
        await c.start_receipts(LOG)
        # Separate real SQLite connection holds a write transaction. Record
        # persistence waits asynchronously; ordinary prepare still completes.
        db = sqlite3.connect(path)
        db.execute("BEGIN IMMEDIATE")
        sent = []

        async def call(identity, action, **fields):
            sent.append(action)
            if action == "prepare":
                return {"prefix": "fixture"}
            return {"ok": True, "receipt_id": fields["receipt_id"],
                    "event_id": 1, "duplicate": False}

        c.call = call
        pending = asyncio.create_task(c.record_receipt(IDENTITY, FIELDS, LOG))
        try:
            await asyncio.sleep(.02)
            assert not pending.done()
            assert await asyncio.wait_for(c.call(IDENTITY, "prepare"), .4) == {"prefix": "fixture"}
            assert "tool_receipt" not in sent
            db.rollback()
            assert await pending is not None
            rows = await eventually(c, lambda r: r and r[0]["state"] == "confirmed")
            assert rows[0]["byte_count"] == 0
        finally:
            db.close()
            await c.close_receipts(LOG)

    asyncio.run(run())


def test_new_local_policy_fences_old_running_client(tmp_path, monkeypatch):
    async def run():
        path = tmp_path / "outbox" / "receipts.db"
        old = make_client(monkeypatch, path, platform_ids=["fixture", "webchat"],
                          sender_ids=["owner", "astrbot"])
        # Open a real old policy handle without a worker, hold a claimed row.
        old.outbox = await asyncio.to_thread(old._open_outbox)
        key = "e" * 32
        ident = {**IDENTITY, "platform_id": "webchat", "source_actor": "astrbot"}
        old.outbox.enqueue(ident, {**FIELDS, "receipt_id": key})
        lease = old.outbox.claim()
        new = make_client(monkeypatch, path, platform_ids=["fixture", "webchat"],
                          sender_ids=["owner"])
        new.outbox = await asyncio.to_thread(new._open_outbox)
        calls = []

        async def forbidden(*args, **kwargs):
            calls.append(kwargs)

        old.call = forbidden
        # Existing handle is fenced in pre-submit check, never gets HTTP out.
        with pytest.raises(ValueError, match="configuration_mismatch"):
            await old._send_outbox_lease(lease, LOG)
        assert not calls
        # Restarting an old configuration cannot reactivate its retired policy
        # or invalidate the new policy. No fallback if startup is refused.
        stale = make_client(monkeypatch, path, platform_ids=["fixture", "webchat"],
                            sender_ids=["owner", "astrbot"])
        stale.call = forbidden
        assert not await stale.start_receipts(LOG)
        assert stale._outbox_failed and stale.outbox is None
        assert await stale.record_receipt(ident, FIELDS, LOG) is None
        assert not calls and new.outbox.inspect()[0]["receipt_id"] == key
        await stale.close_receipts(LOG)
        await old.close_receipts(LOG)
        await new.close_receipts(LOG)

    asyncio.run(run())


def test_server_current_permission_denial_is_permanent(tmp_path, monkeypatch):
    async def run():
        async with server_fixture(tmp_path / "service", monkeypatch) as (chat, port):
            chat.tool_receipts_enabled = False
            c = make_client(monkeypatch, tmp_path / "outbox" / "receipts.db", port)
            try:
                key = await c.record_receipt(IDENTITY, FIELDS, LOG)
                rows = await eventually(c, lambda r: r and r[0]["state"] == "review")
                assert rows[0]["reason"] == "authorization_denied" and rows[0]["attempts"] == 1
                assert rows[0]["byte_count"] == 0
                assert await c.reconsider_receipt(key, LOG) is False
                with closing(chat.plugin.storage._conn()) as db:
                    assert db.execute("SELECT count(*) FROM event_stream WHERE kind='tool'").fetchone()[0] == 0
            finally:
                await c.close_receipts(LOG)

    asyncio.run(run())


def test_no_event_activation_scrubs_delayed_alias_and_new_grant_only_sends_new_record(
        tmp_path, monkeypatch, capsys):
    """Policy activation, not polling, decides the fate of old receipts.

    The completed hook and HTTP receiver are real code paths with synthetic
    identity/material.  The old retry timestamp is deliberately far away so
    passing cannot depend on a recovery worker happening to claim it.
    """
    import json
    import time
    from durable_outbox import main as operator_main

    async def run():
        async with server_fixture(tmp_path / "service", monkeypatch,
                                  ("fixture", "webchat")) as (chat, port):
            path = tmp_path / "outbox" / "receipts.db"
            base = dict(platform_ids=["fixture", "webchat"],
                        sender_ids=["owner", "astrbot"])
            first = make_client(monkeypatch, path, port, **base)
            sent = []

            async def offline(identity, action, **fields):
                sent.append((dict(identity), dict(fields)))
                raise MemoryBridgeError("fixture offline")

            first.call = offline
            try:
                # User-facing hook preserves source_actor locally but only
                # canonical owner appears in the HTTP wire envelope.
                await hook(chat, first, sender="astrbot", platform="webchat")
                await hook(chat, first, sender="owner", platform="fixture")
                rows = await eventually(
                    first, lambda r: len(r) == 2 and
                    all(x["state"] == "pending" and x["attempts"] == 1 for x in r))
                assert len(sent) == 2
                key = next(fields["receipt_id"] for identity, fields in sent
                           if identity["platform_id"] == "webchat")
                legal_key = next(fields["receipt_id"] for identity, fields in sent
                                 if identity["platform_id"] == "fixture")
                assert all(identity["sender_id"] == "owner" and
                           "source_actor" not in identity for identity, _ in sent)
            finally:
                await first.close_receipts(LOG)
            # No callbacks or network attempts during configuration B.
            # Set only the revoked record's synthetic deadline in the future;
            # the valid row keeps its original timing, age, and attempts.
            with closing(sqlite3.connect(path)) as db, db:
                before = db.execute(
                    "SELECT created_at,expires_at,attempts,attempt_limit "
                    "FROM outbox_records WHERE receipt_id=?", (key,)
                ).fetchone()
                db.execute("UPDATE outbox_records SET available_at=? WHERE receipt_id=?",
                           (time.time() + 60, key))
            second = make_client(monkeypatch, path, port,
                                 platform_ids=base["platform_ids"],
                                 sender_ids=["owner"])
            bad_calls = []

            async def second_call(identity, action, **fields):
                bad_calls.append(fields["receipt_id"])
                raise MemoryBridgeError("fixture offline")

            second.call = second_call
            try:
                assert await second.start_receipts(LOG)
                # Synchronous metadata observation immediately after activation;
                # no event-loop yield or polling needed to classify either row.
                by_id = {r["receipt_id"]: r for r in second.outbox.peek()}
                revoked = by_id[key]
                assert revoked["state"] == "review"
                assert revoked["reason"] == "authorization_denied"
                assert revoked["byte_count"] == 0
                assert (revoked["created_at"], revoked["expires_at"],
                        revoked["attempts"], revoked["attempt_limit"]) == before
                assert by_id[legal_key]["state"] == "pending"
                assert by_id[legal_key]["byte_count"] > 0
                assert by_id[legal_key]["attempts"] == 1
                with closing(sqlite3.connect(path)) as db:
                    assert db.execute(
                        "SELECT identity_json,payload_json,token,lease_until "
                        "FROM outbox_records WHERE receipt_id=?", (key,)
                    ).fetchone() == (None, None, None, None)
                assert await second.reconsider_receipt(key, LOG) is False
            finally:
                await second.close_receipts(LOG)
            assert key not in bad_calls

            # Change to C (a new fingerprint, not the retired A fingerprint).
            # The original actor is now allowed to create new work, not restore
            # a historical receipt whose payload has already been invalidated.
            third = make_client(monkeypatch, path, port,
                                platform_ids=base["platform_ids"],
                                sender_ids=["owner", "astrbot", "extra"])
            try:
                assert await third.start_receipts(LOG)
                assert await third.reconsider_receipt(key, LOG) is False
                await hook(chat, third, sender="astrbot", platform="webchat")
                final = await eventually(
                    third, lambda r: len(r) == 3 and
                    sum(x["state"] == "confirmed" for x in r) == 2)
                by_id = {r["receipt_id"]: r for r in final}
                assert by_id[key]["state"] == "review"
                assert by_id[key]["reason"] == "authorization_denied"
                assert by_id[key]["byte_count"] == 0
                assert by_id[key]["attempts"] == 1
                assert by_id[legal_key]["state"] == "confirmed"
                fresh_key, = set(by_id) - {key, legal_key}
                assert by_id[fresh_key]["state"] == "confirmed"
                receipts, count = service_rows(chat)
                assert count == 2 and {r[0] for r in receipts} == {legal_key, fresh_key}
            finally:
                await third.close_receipts(LOG)

            # Owner-local CLI shares the exact active policy and may inspect
            # metadata, but cannot resurrect the revoked historical receipt.
            operator_cfg = {
                "endpoint": f"http://127.0.0.1:{port}",
                "platform_id": "fixture",
                "platform_ids": base["platform_ids"],
                "sender_id": "owner",
                "sender_ids": ["owner", "astrbot", "extra"],
                "durable_outbox_max_records": 1024,
                "durable_outbox_max_bytes": 16_000_000,
                "durable_outbox_max_age": 86400,
                "durable_outbox_max_attempts": 12,
                "durable_outbox_lease_seconds": 30,
                "durable_outbox_allowed_tools": ["sample"],
            }
            cfg_path = tmp_path / "operator.json"
            cfg_path.write_text(json.dumps(operator_cfg))
            argv = ["--db", str(path), "--config", str(cfg_path)]
            assert operator_main(argv + ["inspect"]) == 0
            metadata = json.loads(capsys.readouterr().out)
            assert {r["receipt_id"]: r["state"] for r in metadata}[key] == "review"
            assert all("identity_json" not in row and "payload_json" not in row
                       for row in metadata)
            assert operator_main(argv + ["reconsider", "--receipt-id", key]) == 1
            assert json.loads(capsys.readouterr().out)["reconsidered"] is False
            # A stale note/CLI config is read-only and cannot change authority.
            cfg_path.write_text(json.dumps({**operator_cfg, "sender_ids": ["owner"]}))
            before_bytes = path.read_bytes()
            assert operator_main(argv + ["inspect"]) == 2
            assert path.read_bytes() == before_bytes

    asyncio.run(run())
