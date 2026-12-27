"""Offline review cases. Model messages are untrusted; no real providers."""
import asyncio
import json
import sqlite3
from unittest.mock import patch
from types import SimpleNamespace

import pytest

from test_reflection_flow import OWNER, Model, config, fixture_db, app_for, durable_facts
from thinker import Thinker, reflection


def event(i, text, *, role="user", time=None):
    return dict(ref=f"event:{i}", text=text, role=role, created_at=i if time is None else time)


def claim(statement, *rows, kind="decision", quote=None):
    return dict(kind=kind, statement=statement, counter=[],
                support=[dict(ref=e["ref"], quote=quote or e["text"]) for e in rows])


def message(*claims):
    return {"content": json.dumps(dict(outcome="proposed", reason="fixture", claims=claims))}


def check(rows, *claims):
    worker = SimpleNamespace(owner=OWNER, _digest=Thinker._digest,
                             reflection_payload={"reflection": {"batch_id": "fixture", "manifest": {}, "raw_ids": []}})
    return reflection.result(worker, message(*claims), rows)["reflection"]


@pytest.mark.parametrize("source,statement", [
    ("blue", "user chose green"), ("选蓝色", "用户选择绿色"), ("使用 128K", "使用 1M"),
    ("先不执行", "先执行"), ("不买", "买"), ("先备份再合并", "先合并再备份"),
    ("打算改成按需加载", "已经改成按需加载"), ("A", "a"),
])
def test_wrong_conclusion(source, statement):
    row = event(1, source)
    result = check([row], claim(statement, row))
    assert result["review_status"] == "hold"
    assert result["claims"][0]["review_status"] == "hold"


def test_omitted_later_user_and_padding_support():
    old, new = event(9, "选蓝色", time=3), event(10, "改成绿色", time=3)
    for cited in [(old,), (old, new)]:
        item = check([new, old], claim("选蓝色", *cited))["claims"][0]
        assert item["review_status"] == "hold"
        assert {"code": "later_user_context", "refs": ["event:10"]} in item["review"]["flags"]
    assert check([old, new], claim("改成绿色", new))["review_status"] == "pending"


def test_quoted_fragment_drops_negation():
    row = event(1, "并没有选择绿色")
    assert check([row], claim("选择绿色", row, quote="选择绿色"))["review_status"] == "hold"


def test_assistant_cannot_supply_a_user_decision():
    u, a = event(1, "我没决定"), event(2, "选绿色", role="assistant")
    assert check([u, a], claim("选绿色", a, u))["review_status"] == "hold"


@pytest.mark.parametrize("kind", ["decision", "user_report", "suggestion", "hypothesis", "reversal"])
def test_advice_does_not_verify_completion(kind):
    u, a = event(1, "请帮忙部署"), event(2, "建议先做备份", role="assistant")
    result = check([u, a], claim("已部署", u, a, kind=kind))
    assert result["review_status"] == "hold"
    assert "execution_unverified" in {f["code"] for f in result["claims"][0]["review"]["flags"]}


@pytest.mark.parametrize("text", ["建议改成蓝色", "是否选蓝色？", "如果有空就部署", "先试试蓝色?", "maybe later"])
def test_literal_is_not_necessarily_a_decision(text):
    u = event(1, text)
    assert check([u], claim(text, u))["review_status"] == "hold"


def test_mixed_candidates_are_not_auto_approved():
    u = event(1, "选蓝色")
    a = event(2, "建议备份", role="assistant")
    result = check([u, a], claim("选蓝色", u), claim("建议备份", a, kind="suggestion"), claim("选红色", u))
    assert [c["review_status"] for c in result["claims"]] == ["pending", "pending", "hold"]
    assert result["review_status"] == "hold"


def test_real_job_keeps_unsupported_claim_for_review(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    authority = fixture_db(path)
    before = durable_facts(path)

    class Wrong(Model):
        async def complete(self, messages, **kw):
            self.events.append(messages)
            return message(claim("user chose green", event(1, "blue")))

    async def run():
        model = Wrong([])
        app = app_for(tmp_path, config(), {"stub": model})
        try:
            store = app.scheduler.store
            payload = reflection.prepare(app, "sample")[0]
            store.submit_reflection(payload)
            task = store.claim("tester")
            await app.execute_job(task, store, asyncio.Event())
            record = app.archive.read(task["run_id"])
            assert len(model.events) == 1
            assert record["status"] == "completed"
            assert record["reflection"]["review_status"] == "hold"
            assert record["sources"][0]["quote"] == "blue"
            assert record["reflection"]["claims"][0]["statement"] == "user chose green"
            assert "raw_ids" not in record["reflection"] and "manifest" not in record["reflection"]
            receipt = authority.lookup_receipt(OWNER, payload["request_id"])
            assert receipt["disposition"] == "hold"
            assert receipt["result_digest"] == record["reflection"]["proposal_hash"]
        finally:
            await app.close()
    asyncio.run(run())
    assert durable_facts(path) == before


@pytest.mark.parametrize("text", ["已部署", "已完成", "部署成功", "we shipped it"])
def test_even_a_literal_report_is_not_a_receipt(text):
    u = event(1, text)
    item = check([u], claim(text, u, kind="user_report"))["claims"][0]
    assert item["review_status"] == "hold"
    assert item["review"]["matched_refs"] == ["event:1"]
    assert item["review"]["flags"] == [{"code": "execution_unverified", "refs": ["event:1"]}]


def test_later_context_affects_review_not_original_claim_id():
    old = event(10, "蓝色", time=1)
    later = event(2, "换成绿色", time=2)
    candidate = claim("用户选择蓝色", old)
    first = check([old], candidate)
    second = check([later, old], candidate)
    assert first["review_status"] == "pending"
    assert second["review_status"] == "hold"
    assert second["claims"][0]["claim_id"] == first["claims"][0]["claim_id"]
    assert second["proposal_hash"] != first["proposal_hash"]
    assert second == check([old, later], candidate)


def test_explicit_counter_and_later_context_stay_distinct():
    old, new = event(1, "蓝色"), event(2, "绿色")
    candidate = claim("蓝色", old)
    candidate["counter"] = [{"ref": new["ref"], "quote": new["text"]}]
    item = check([old, new], candidate)["claims"][0]
    assert item["review_status"] == "hold"
    assert {f["code"] for f in item["review"]["flags"]} == {"explicit_counter", "later_user_context"}


def test_model_cannot_self_attest():
    u = event(1, "blue")
    with pytest.raises(ValueError):
        check([u], dict(claim("blue", u), review={"version": 1, "flags": []}))


@pytest.mark.parametrize("source", ["不买", "blue or green", "blue?", "暂不考虑"])
def test_ambiguous_or_negative_text_not_treated_as_a_bare_choice(source):
    row = event(1, source)
    assert check([row], claim("用户选择" + source, row))["review_status"] == "hold"


def test_partial_quote_redaction_rejected_before_memory_receipt(tmp_path):
    from storage import CyreneStorage
    from reflection_authority import ReflectionAuthority

    path = tmp_path / "cyrene_memory.db"
    store = CyreneStorage(str(path))
    with patch("storage.time.time", return_value=5):
        assert store.append_chat_turn(OWNER, "synthetic", "prefixpassword=fixturevalue")[0] == 1
    authority = ReflectionAuthority(path)
    authority.initialize_mode(OWNER, "thinker_review")
    before = durable_facts(path)

    class Partial(Model):
        async def complete(self, messages, **kw):
            self.events.append(messages)
            return message(claim("interpretation", event(1, "prefixpassword=fixturevalue"),
                                 kind="hypothesis", quote="password=fixturevalue"))

    async def run():
        app = app_for(tmp_path, config(), {"stub": Partial([])})
        try:
            store = app.scheduler.store
            payload = reflection.prepare(app, "sample")[0]
            store.submit_reflection(payload)
            task = store.claim("tester")
            await app.execute_job(task, store, asyncio.Event())
            record = app.archive.read(task["run_id"])
            assert len(app.model.events) == 1
            assert record["status"] == "failed" and "reflection" not in record
            assert "fixturevalue" not in str(record)
            assert authority.lookup_receipt(OWNER, payload["request_id"]) is None
        finally:
            await app.close()
    asyncio.run(run())
    assert durable_facts(path) == before
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT state FROM reflection_source_items WHERE raw_id=1").fetchone() == ("hold",)
