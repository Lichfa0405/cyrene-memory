"""R1 / Issue #16 regression: read-only EverOS retrieval must never intercept.

Synthetic records only.  Covers:
- old bug reproduction (keyword misroutes) vs fixed behaviour;
- long task briefs / short instructions / code blocks / quoted text reach the
  model exactly once, with no direct reply and no unrelated prefix;
- keyword routing default-off and honoured through the public config entry;
- ambiguous writes: adapter never blocks, real write entry clarifies with
  zero writes and never auto-creates;
- natural experience recall positive control and explicit-skip isolation;
- course retrieval requires an explicit unique binding;
- cross-project isolation and timeout fallback positive controls;
- retrieval-call and task-DB before/after comparison.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import time
import types
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE / "acceptance"))
sys.path.insert(0, str(REPO / "experiments" / "everos_adapter"))

import stage3_acceptance as base  # noqa: E402

base.install_astrbot_stubs()
os.environ.setdefault("CYRENE_DB", str(REPO / "_tmp_r1_plugin.db"))
plugin_mod = base.load_plugin_module()

import adapter as adapter_mod  # noqa: E402
from adapter import (  # noqa: E402
    AdapterConfig,
    EverOSAdapter,
    SourceMap,
    build_config_from_settings,
    classify_query,
)
import everos_gray  # noqa: E402

USER = "synthetic-actor"
SESSION = "session-r1-demo"
UMO = "synthetic-instance:FriendMessage:session-r1-demo"


def run(coro):
    return asyncio.run(coro)


def config():
    return {
        "livingmemory_compat": {"enabled": False},
        "memory_injection": {"enabled": False},
        "embedding": {"enabled": False},
        "reflection": {"enabled": False},
        "core_shadow_enable": False,
        "core_recall_pilot_enable": False,
    }


def event(content: str, *, session: str = SESSION) -> base.FakeEvent:
    item = base.FakeEvent(
        sender_id=USER,
        sender_name="Synthetic",
        session_id=session,
        platform_id="synthetic-instance",
        message_type="FriendMessage",
    )
    item.message_str = content
    return item


class FakeClient:
    """In-memory EverOS double; records every retrieval call."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.episodes: list[dict] = []
        self.hits: list[dict] = []

    def request(self, method, path, payload=None, multipart=None):
        base_path = path.split("?", 1)[0]
        self.calls.append((method, base_path, payload))
        if method == "POST" and base_path == "/api/v2/memory/search":
            return 200, {"data": {"episodes": self.episodes}}
        if method == "POST" and base_path == "/api/v2/knowledge/search":
            return 200, {"data": {"hits": self.hits}}
        if method == "POST" and base_path == "/api/v2/memory/get":
            return 200, {"data": {"episodes": []}}
        return 404, {}


def make_adapter(tmp_path, **kw):
    opts = dict(
        enabled=True,
        writes_enabled=False,
        base_url="http://unused",
        allowed_prefixes=("session-",),
        source_map_path=str(tmp_path / "map.json"),
        experience_project="shared-experience",
        project_scopes={"course_requirement": "course-req",
                        "historical_stats": "course-stats"},
        user_id=USER,
    )
    opts.update(kw)
    ad = EverOSAdapter(AdapterConfig(**opts), source_map=SourceMap(tmp_path / "map.json"))
    ad.client = FakeClient()
    return ad


# ---------------------------------------------------------------------------
# 1. old bug reproduction + fixed behaviour at the classification layer
# ---------------------------------------------------------------------------

OLD_BUG_MESSAGES = [
    # 普通任务书：含「要求/修改/任务」，旧版会命中 course_requirement 或 ambiguous_update
    "请修改任务书第三节的验收要求，注意不要改变原有编号。",
    "把这个任务的要求整理成清单，然后更新到项目文档里。",
    "帮我修改一下这份任务，要求如下：先跑通测试再提交。",
]


def test_old_bug_reproduces_on_main_and_is_fixed_on_branch():
    # On public main (pre-fix) these all misrouted.  Reproduce the old
    # behaviour by calling the historical classifier shape directly.
    import re

    def old_classify(q: str) -> str:
        if (re.search(r"(更新|改|写|修改).*(课程|任务|进度)", q)
                or re.search(r"(课程|任务|进度).*(更新|改|写|修改)", q)) \
                and not re.search(r"(现在|当前|做到哪|多少|是什么|哪些|原题|要求)", q):
            return "ambiguous_update"
        if re.search(r"(原题|要求|通知|模拟考试|00_要求|oral\s*report|展示要求|课程要求)", q, re.I):
            return "course_requirement"
        return "none"

    for msg in OLD_BUG_MESSAGES:
        assert old_classify(msg) in ("course_requirement", "ambiguous_update"), msg
        # Fixed default: nothing fires, message stays unclassified.
        assert classify_query(msg) == "none", msg
        # Even with the experimental flag on, a bare 任务书 brief must not be
        # blocked by the adapter any more (see answer_context tests).


# ---------------------------------------------------------------------------
# 2. adapter layer: no clarify, no fixed task ids, no interception
# ---------------------------------------------------------------------------


def test_adapter_never_returns_blocking_clarify(tmp_path):
    ad = make_adapter(tmp_path)
    for msg in OLD_BUG_MESSAGES + ["帮我把示例任务的进度更新一下"]:
        result = ad.answer_context(SESSION, msg)
        assert not result.get("clarify"), msg
        assert result.get("clarify_ignored") in (True, None), msg
        assert result["writes"] == 0
    assert ad.client.calls == []  # read-only context path makes no retrieval calls


def test_no_fixed_task_id_queries_anymore(tmp_path):
    src = (REPO / "experiments" / "everos_adapter" / "adapter.py").read_text(encoding="utf-8")
    assert "IN (2,1)" not in src and "IN (1,2)" not in src
    # A db with only tasks 1/2 exists; the ambiguous path must not read it.
    db = tmp_path / "cyrene.db"
    conn = sqlite3.connect(db)
    conn.execute("create table tasks (id integer primary key, title text)")
    conn.executemany("insert into tasks(id,title) values (?,?)",
                     [(1, "示例任务一"), (2, "示例任务二")])
    conn.commit()
    conn.close()
    before = db.read_bytes()
    ad = make_adapter(tmp_path, cyrene_db=str(db))
    result = ad.answer_context(SESSION, "帮我把示例任务的进度更新一下")
    assert result["route"] == "ambiguous_update"
    assert result["enabled"] is True and result["context"] == ""
    assert db.read_bytes() == before  # zero writes, zero reads of fixed ids


def test_keyword_routing_default_off_and_config_entry(tmp_path):
    # Public config entry honours the flag; default is OFF.
    cfg_default = build_config_from_settings(
        {"enabled": True}, actor=USER, data_dir=tmp_path)
    assert cfg_default.keyword_routing_enabled is False
    cfg_on = build_config_from_settings(
        {"enabled": True, "keyword_routing_enabled": True},
        actor=USER, data_dir=tmp_path)
    assert cfg_on.keyword_routing_enabled is True
    assert AdapterConfig().keyword_routing_enabled is False

    # With routing OFF, course/progress keywords no longer retrieve anything.
    ad_off = make_adapter(tmp_path, keyword_routing_enabled=False)
    r = ad_off.answer_context(SESSION, "课程要求是什么？现在做到哪了？")
    assert r["route"] == "none" and r["everos_calls"] == 0

    # With routing ON (drill mode), course keywords route again; without an
    # explicit unique binding the gate refuses instead of retrieving.
    ad_on = make_adapter(tmp_path / "on", keyword_routing_enabled=True)
    r2 = ad_on.answer_context(SESSION, "课程要求是什么？")
    assert r2["enabled"] is False and r2["route"] == "course_binding_required"
    assert r2["everos_calls"] == 0


def test_explicit_skip_retrieval_is_not_fallbacked(tmp_path):
    ad = make_adapter(tmp_path, natural_experience_fallback=True)
    r = ad.answer_context(SESSION, "不用查记忆了，直接回答我这个问题。")
    assert r["route"] == "skipped" and r["reason"] == "explicit_skip_retrieval"
    assert r["enabled"] is False and r["everos_calls"] == 0
    # Unclassified messages still use the opt-in natural experience fallback.
    r2 = ad.answer_context(SESSION, "今天天气不错，随便聊两句。")
    assert r2["route"] == "experience"
    assert any(p == "/api/v2/memory/search" for _, p, _ in ad.client.calls)


def test_natural_experience_fallback_positive_control(tmp_path):
    ad = make_adapter(tmp_path, natural_experience_fallback=True)
    ad.client.episodes = [{
        "id": "ep_1", "episode": "合成经历：上次示例案例的处理过程",
        "atomic_facts": [{"id": "f1", "content": "合成事实"}],
    }]
    r = ad.answer_context(SESSION, "上次那个类似的情况后来怎么着来着？")
    assert r["enabled"] is True and r["route"] == "experience"
    assert "合成经历" in r["context"]
    assert r["writes"] == 0


def test_course_retrieval_requires_unique_explicit_binding(tmp_path):
    req = tmp_path / "req.txt"
    req.write_text("课程要求：示例课程说明。", encoding="utf-8")
    aliases = {
        "课程甲": {"course_id": "c-a", "project_id": "course-req",
                   "requirement_path": str(req)},
        "课程乙": {"course_id": "c-b", "project_id": "course-req-2",
                   "requirement_path": str(req)},
    }
    ad = make_adapter(tmp_path, keyword_routing_enabled=True, course_aliases=aliases)

    # No binding at all: the word 要求 alone must not pick a default project.
    r_none = ad.answer_context(SESSION, "课程要求是什么？")
    assert r_none["enabled"] is False
    assert r_none["route"] == "course_binding_required"
    assert r_none["meta"]["reason"] == "course_binding_missing"

    # Ambiguous binding (two courses named): refuse, retrieve nothing.
    r_amb = ad.answer_context(SESSION, "课程甲和课程乙的要求分别是什么？")
    assert r_amb["enabled"] is False
    assert r_amb["meta"]["reason"] == "course_binding_ambiguous"

    # Unique binding: retrieve from exactly that course's project.
    r_ok = ad.answer_context(SESSION, "课程甲的要求是什么？")
    assert r_ok["enabled"] is True and r_ok["route"] == "course_requirement"
    assert r_ok["meta"]["course_id"] == "c-a"
    assert "cyrene://course/c-a/00_要求" in r_ok["sources"]
    searches = [p for _, path, p in ad.client.calls if path == "/api/v2/knowledge/search"]
    assert searches and all(s.get("project_id") == "course-req" for s in searches)


# ---------------------------------------------------------------------------
# 3. host entry: messages reach the model exactly once
# ---------------------------------------------------------------------------


class RecordingAdapter:
    def __init__(self, result):
        self.result = result
        self.calls = []
        self.query_timeout_seconds = 2.0
        self.config = AdapterConfig(
            enabled=True, allowed_prefixes=("session-",), session_routes={})

    def should_handle(self, session):
        return True

    def answer_context(self, session, query):
        self.calls.append((session, query))
        return dict(self.result)


def make_plugin(tmp_path):
    os.environ["CYRENE_DB"] = str(tmp_path / "plugin.db")
    return plugin_mod.CyreneMemoryPlugin(types.SimpleNamespace(), config())


MESSAGES = {
    "long_brief": (
        "任务书：本项目要求分三个阶段完成。第一阶段：搭建环境并跑通基线测试；"
        "第二阶段：按需求文档修改核心模块，注意保持接口兼容；第三阶段：整理文档并"
        "提交评审。要求：每个阶段都要有可验证的产出，任务进度每周五更新一次，"
        "遇到问题先查历史记忆再提问。\n" + "补充说明：以上要求适用于所有子任务。" * 20
    ),
    "short_instruction": "把这个任务的进度更新一下，要求写清楚卡点。",
    "code_block": (
        "帮我看看这段代码哪里有问题：\n```python\ndef update_task(title, summary):\n"
        "    # 要求：保留旧摘要\n    return title + summary\n```\n"
        "任务：修复后更新到任务库。"
    ),
    "quoted_text": (
        "引用一段原文：「课程要求写明：作业需提交 PDF，截止时间为周日 22:00。」"
        "请基于这段引用回答问题，不要检索其他资料。"
    ),
}


def test_messages_reach_model_once_without_interception(tmp_path):
    plugin = make_plugin(tmp_path)
    try:
        adapter = RecordingAdapter({
            "enabled": True, "route": "none", "context": "", "sources": [],
            "meta": {}, "everos_calls": 0, "injection_chars": 0, "writes": 0,
        })
        plugin.everos_adapter = adapter
        for name, text in MESSAGES.items():
            item = event(text)
            request = types.SimpleNamespace(prompt="ORIGINAL-" + name)
            with mock.patch.object(plugin, "_is_private_chat", return_value=False):
                run(plugin.on_llm_request(item, request))
            assert not item.stopped, name
            assert item.sent == [], name
            assert request.prompt.endswith("ORIGINAL-" + name), name
            # No unrelated EverOS prefix was injected.
            assert "EVEROS" not in request.prompt and "当前结论规则" not in request.prompt, name
            assert adapter.calls[-1] == (SESSION, text), name
    finally:
        run(plugin.terminate())


def test_legacy_clarify_from_old_adapter_does_not_block_entry(tmp_path):
    plugin = make_plugin(tmp_path)
    try:
        adapter = RecordingAdapter({
            "enabled": True, "route": "ambiguous_update", "context": "",
            "sources": [], "clarify": "OLD-CLARIFY-MUST-NOT-BLOCK",
            "everos_calls": 0, "injection_chars": 0, "writes": 0,
        })
        plugin.everos_adapter = adapter
        item = event("帮我把示例任务的进度更新一下")
        request = types.SimpleNamespace(prompt="ORIGINAL")
        with mock.patch.object(plugin, "_is_private_chat", return_value=False):
            run(plugin.on_llm_request(item, request))
        assert not item.stopped
        assert item.sent == []
        assert request.prompt == "ORIGINAL"
    finally:
        run(plugin.terminate())


def test_remote_memory_bridge_prefix_never_intercepts(tmp_path):
    """Independent memory-service chain: the host asks the bridge to prepare;
    a prefix-only answer must still deliver the original message to the model
    exactly once, and a bridge failure must fall through to normal chat."""
    plugin = make_plugin(tmp_path)
    try:
        class FakeBridge:
            def __init__(self, result):
                self.result = result
                self.calls = []

            def identity(self, ev):
                return "synthetic-identity"

            async def call(self, identity, action, **kw):
                self.calls.append((action, kw.get("text", "")))
                if isinstance(self.result, Exception):
                    raise self.result
                return dict(self.result)

        # Prefix-only prepare: message reaches the model once, untouched.
        bridge = FakeBridge({"prefix": "", "direct": None})
        plugin.remote_memory = bridge
        item = event(MESSAGES["long_brief"])
        request = types.SimpleNamespace(prompt="ORIGINAL-REMOTE")
        run(plugin.on_llm_request(item, request))
        assert not item.stopped and item.sent == []
        assert request.prompt == "ORIGINAL-REMOTE"
        assert bridge.calls == [("prepare", MESSAGES["long_brief"])]

        # Bridge outage: normal conversation continues, nothing intercepted.
        plugin.remote_memory = FakeBridge(plugin_mod.MemoryBridgeError("down"))
        item2 = event(MESSAGES["short_instruction"])
        request2 = types.SimpleNamespace(prompt="ORIGINAL-DOWN")
        run(plugin.on_llm_request(item2, request2))
        assert not item2.stopped and item2.sent == []
        assert request2.prompt == "ORIGINAL-DOWN"
    finally:
        plugin.remote_memory = None
        run(plugin.terminate())


def test_timeout_fallback_positive_control(tmp_path):
    plugin = make_plugin(tmp_path)
    try:
        class SlowAdapter(RecordingAdapter):
            def __init__(self, result):
                super().__init__(result)
                self.query_timeout_seconds = 0.1

            def answer_context(self, session, query):
                self.calls.append((session, query))
                time.sleep(1.0)
                return {"enabled": True, "route": "course_requirement",
                        "context": "TOO-LATE", "sources": [],
                        "everos_calls": 1, "injection_chars": 0, "writes": 0}

        adapter = SlowAdapter({})
        plugin.everos_adapter = adapter
        item = event("课程要求是什么？")
        request = types.SimpleNamespace(prompt="ORIGINAL-TIMEOUT")

        async def go():
            started = time.monotonic()
            with mock.patch.object(plugin, "_is_private_chat", return_value=False):
                await plugin.on_llm_request(item, request)
            return time.monotonic() - started

        elapsed = run(go())
        assert elapsed < 0.45
        assert not item.stopped and item.sent == []
        assert request.prompt.endswith("ORIGINAL-TIMEOUT")
        assert plugin.last_everos_result["fallback"] == "everos_timeout"
    finally:
        run(plugin.terminate())


# ---------------------------------------------------------------------------
# 4. real write entry: ambiguous target -> clarify, zero writes, no creation
# ---------------------------------------------------------------------------


def _write_tool_parts(plugin, title, summary="进度：合成", status="active"):
    async def collect():
        return [part async for part in plugin.cyrene_update_task(
            event("写任务"), title=title, summary=summary, status=status)]
    return run(collect())


def test_ambiguous_write_clarifies_with_zero_writes(tmp_path):
    plugin = make_plugin(tmp_path)
    try:
        st = plugin.storage
        st.upsert_task(USER, "示例任务一", "active", "进度：旧")
        st.upsert_task(USER, "示例任务二", "active", "进度：旧")
        before = st.get_all_tasks(USER)

        # Similar-but-not-exact titles: ambiguous, must clarify and not write.
        parts = _write_tool_parts(plugin, "示例任务")
        text = "".join(parts)
        assert "未写入" in text
        after = st.get_all_tasks(USER)
        assert len(after) == len(before)  # zero writes, no auto-create
        assert [t["title"] for t in after] == [t["title"] for t in before]

        # Empty title never writes either.
        parts2 = _write_tool_parts(plugin, "   ")
        assert "未写入" in "".join(parts2)
        assert len(plugin.storage.get_all_tasks(USER)) == len(before)
    finally:
        run(plugin.terminate())


def test_exact_unique_write_still_works_and_sections_protected(tmp_path):
    plugin = make_plugin(tmp_path)
    try:
        st = plugin.storage
        st.upsert_task(USER, "配置 MCP 通信", "active",
                       "进度：已完成握手；下一步：联调")
        parts = _write_tool_parts(plugin, "配置 MCP 通信", "进度：联调完成")
        assert "已更新任务" in "".join(parts)
        row = [t for t in st.get_all_tasks(USER) if t["title"] == "配置 MCP 通信"][0]
        assert "联调完成" in row["summary"]
        # Sectioned record + unlabeled overwrite is still rejected (managed guard).
        parts2 = _write_tool_parts(plugin, "配置 MCP 通信", "整段覆盖文本")
        assert "未写入" in "".join(parts2)
    finally:
        run(plugin.terminate())


def test_brand_new_task_is_created_only_when_unambiguous(tmp_path):
    plugin = make_plugin(tmp_path)
    try:
        st = plugin.storage
        parts = _write_tool_parts(plugin, "排查安卓构建", "进度：开始")
        assert "已更新任务" in "".join(parts)
        assert len(st.get_all_tasks(USER)) == 1
    finally:
        run(plugin.terminate())


# ---------------------------------------------------------------------------
# 5. cross-project isolation + task-DB / retrieval-call accounting
# ---------------------------------------------------------------------------


def test_cross_project_isolation(tmp_path):
    ad = make_adapter(tmp_path, allowed_prefixes=("session-r1-",))
    other = base.FakeEvent(sender_id="other", sender_name="Other",
                           session_id="session-other", platform_id="synthetic-instance",
                           message_type="FriendMessage")
    assert ad.should_handle(SESSION) is True
    assert ad.should_handle("session-other") is False
    r = ad.answer_context("session-other", "示例案例怎么处理的？")
    assert r["enabled"] is False and r["everos_calls"] == 0
    assert ad.client.calls == []

    # Identity-level isolation through the gray guard.
    e1 = event("hi")
    e2 = base.FakeEvent(sender_id=USER, sender_name="S", session_id="session-other",
                        platform_id="synthetic-instance", message_type="FriendMessage")
    assert everos_gray.identity_key(e1) != everos_gray.identity_key(e2)
    assert not everos_gray.route_allowed(
        (everos_gray.identity_key(e1),), everos_gray.identity_key(e2))


def test_retrieval_calls_and_task_db_unchanged_by_readonly_path(tmp_path):
    db = tmp_path / "cyrene.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "create table tasks (id integer primary key, user_id text, title text, "
        "status text, summary text, updated_at real)")
    conn.execute(
        "insert into tasks values (1, ?, '合成任务', 'active', '进度：旧', 0)", (USER,))
    conn.commit()
    conn.close()
    db_before = db.read_bytes()

    ad = make_adapter(tmp_path, cyrene_db=str(db), natural_experience_fallback=True,
                      keyword_routing_enabled=True,
                      course_aliases={"课程甲": {"course_id": "c-a",
                                                 "project_id": "course-req"}})
    ad.client.episodes = [{"id": "ep_1", "episode": "合成经历"}]
    ad.client.hits = [{"document": {"doc_id": "d1", "title": "00_要求"},
                       "topic_id": "t1", "content": "课程要求原文"}]
    for msg in ("课程甲的要求是什么？", "课程现在做到哪？", "以前旧统计怎么写的？",
                "示例案例怎么处理的？", "普通任务书，要求写清楚。"):
        ad.answer_context(SESSION, msg)
    # Read-only path: zero writes, and the task DB is byte-identical.
    assert ad.metrics["everos_writes"] == 0
    assert db.read_bytes() == db_before
    # Every retrieval call went to the read APIs only.
    assert all(path in ("/api/v2/memory/search", "/api/v2/knowledge/search",
                        "/api/v2/memory/get")
               for _, path, _ in ad.client.calls)