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
import tempfile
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
os.environ.setdefault("CYRENE_DB", str(Path(tempfile.mkdtemp(prefix="r1-plugin-")) / "plugin.db"))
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
    "short_instruction": "帮我把这段说明整理成三条要点，逐条列出来。",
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
    r = ad.answer_context("session-other", "上次那个类似的情况后来怎么着来着？")
    assert r["enabled"] is False and r["everos_calls"] == 0
    assert ad.client.calls == []

    # Identity-level isolation through the gray guard.
    e1 = event("hi")
    e2 = base.FakeEvent(sender_id=USER, sender_name="S", session_id="session-other",
                        platform_id="synthetic-instance", message_type="FriendMessage")
    assert everos_gray.identity_key(e1) != everos_gray.identity_key(e2)
    assert not everos_gray.route_allowed(
        (everos_gray.identity_key(e1),), everos_gray.identity_key(e2))


# ---------------------------------------------------------------------------
# 6. R1 rework: residual keyword false recall (review item 1)
# ---------------------------------------------------------------------------

TECH_BRIEFS = [
    "检查项目中重复的依赖，并计算安装包 SHA256",
    "帮我给这批图片做去重，按像素指纹分组",
    "统计一下日志里的重复记录，输出 sha256 校验和",
]

MATERIAL_MESSAGES = [
    "任务书：本项目要求分三个阶段完成，每个阶段都要有可验证的产出。",
    "帮我看看这段代码哪里有问题：\n```python\ndef f(x):\n    return x + 1\n```\n",
    "引用一段原文：「课程要求写明：作业需提交 PDF，截止时间为周日 22:00。」",
    "不用查记忆了，直接回答我这个问题。",
    "帮我把这段说明整理成三条要点，逐条列出来。",
]


def test_technical_words_never_recall_experience(tmp_path):
    """关闭 keyword_routing 时，技术词不得触发经历检索（含 fallback 开启）。"""
    ad = make_adapter(tmp_path, natural_experience_fallback=True,
                      keyword_routing_enabled=False)
    ad.client.episodes = [{"id": "ep_x", "episode": "合成经历"}]
    for msg in TECH_BRIEFS:
        r = ad.answer_context(SESSION, msg)
        assert r["route"] == "none", msg
        # 零检索调用、零注入内容（route=none 时不产生任何检索）。
        assert r["everos_calls"] == 0, msg
        assert r["injection_chars"] == 0 and r["context"] == "", msg
    assert ad.client.calls == []

    # 即使演练开关打开，技术词也不再进入 experience 路由。
    ad_on = make_adapter(tmp_path / "on", natural_experience_fallback=True,
                         keyword_routing_enabled=True)
    ad_on.client.episodes = [{"id": "ep_x", "episode": "合成经历"}]
    for msg in TECH_BRIEFS:
        r = ad_on.answer_context(SESSION, msg)
        assert r["route"] != "experience", msg
        assert r["everos_calls"] == 0, msg
    assert ad_on.client.calls == []


def test_material_messages_skip_fallback_even_when_enabled(tmp_path):
    """任务书/代码/引用/明确跳过：fallback 开启也不得被捞回，零检索零注入。"""
    ad = make_adapter(tmp_path, natural_experience_fallback=True)
    ad.client.episodes = [{"id": "ep_x", "episode": "合成经历"}]
    for msg in MATERIAL_MESSAGES:
        r = ad.answer_context(SESSION, msg)
        assert r["everos_calls"] == 0, msg
        assert r["injection_chars"] == 0 and r["context"] == "", msg
        assert r["route"] in ("none", "skipped"), msg
    assert ad.client.calls == []

    # 正控：自然经历交流仍被召回（不是长度阈值，是内容语义）。
    r = ad.answer_context(SESSION, "上次那个类似的情况后来怎么着来着？")
    assert r["route"] == "experience" and r["everos_calls"] == 1


# ---------------------------------------------------------------------------
# 7. R1 rework: course binding completeness (review item 3)
# ---------------------------------------------------------------------------


def test_course_binding_requires_project_id_and_requirement_path(tmp_path):
    """缺 project_id 或 requirement_path 的绑定一律拒绝，零回退、零调用。"""
    req = tmp_path / "req.txt"
    req.write_text("课程要求：示例课程说明。", encoding="utf-8")
    # 默认配置存在（requirement_path / project_scopes 都有值）也不得回退。
    ad = make_adapter(
        tmp_path, keyword_routing_enabled=True,
        requirement_path=str(req),
        course_aliases={
            "缺项目": {"course_id": "c-x", "requirement_path": str(req)},
            "缺要求": {"course_id": "c-y", "project_id": "course-req-x"},
            "全缺": {"course_id": "c-z"},
        },
    )
    ad.client.episodes = [{"id": "ep_x", "episode": "合成经历"}]
    ad.client.hits = [{"document": {"doc_id": "d1", "title": "t"},
                       "topic_id": "t1", "content": "x"}]
    for msg, alias in (("缺项目的要求是什么？", "缺项目"),
                       ("缺要求课程的要求是什么？", "缺要求"),
                       ("全缺课程的要求是什么？", "全缺")):
        r = ad.answer_context(SESSION, msg)
        assert r["enabled"] is False, msg
        assert r["route"] == "course_binding_required", msg
        assert r["reason"] == "course_binding_incomplete", msg
        assert r["meta"]["missing_fields"], msg
        assert r["meta"]["alias"] == alias, msg
        assert r["everos_calls"] == 0 and r["injection_chars"] == 0, msg
    # 零 API 调用、零文件读取：只有拒绝，没有任何检索。
    assert ad.client.calls == []

    # 唯一完整绑定正控继续通过。
    ad2 = make_adapter(tmp_path / "ok", keyword_routing_enabled=True,
                       course_aliases={"课程甲": {
                           "course_id": "c-a", "project_id": "course-req",
                           "requirement_path": str(req)}})
    r_ok = ad2.answer_context(SESSION, "课程甲的要求是什么？")
    assert r_ok["enabled"] is True and r_ok["route"] == "course_requirement"
    assert "cyrene://course/c-a/00_要求" in r_ok["sources"]


# ---------------------------------------------------------------------------
# 8. R1 rework: task write ambiguity rework (review item 2)
# ---------------------------------------------------------------------------


def test_exact_match_not_truncated_by_limit(tmp_path):
    """完全匹配必须先于近似候选截断确定（不能被 limit 截掉）。"""
    st = plugin_mod.CyreneStorage(str(tmp_path / "tasks.db"))
    # 8+ 个近似项 + 1 个完全匹配项。
    for i in range(9):
        st.upsert_task(USER, f"示例任务变体{i}", "active", f"进度：{i}")
    st.upsert_task(USER, "目标标题", "active", "进度：目标")
    similar = st.find_similar_open_tasks(USER, "目标标题", limit=3)
    titles = [row["title"] for row in similar]
    assert titles[0] == "目标标题"  # exact first, before any truncation
    assert "目标标题" in titles


def test_title_normalization_matches_write(tmp_path):
    """空格规范化后的标题与最终落库标题完全一致。"""
    st = plugin_mod.CyreneStorage(str(tmp_path / "tasks.db"))
    plugin = make_plugin(tmp_path)
    try:
        plugin.storage = st
        parts = _write_tool_parts(plugin, "  配置   MCP\t通信  ", "进度：联调")
        assert "已更新任务" in "".join(parts)
        rows = st.get_all_tasks(USER)
        assert len(rows) == 1
        assert rows[0]["title"] == "配置 MCP 通信"  # normalized on write
        # 匹配、写入、提示使用同一规范化：连续空白折叠后同名仍命中。
        assert st.get_task_summary(USER, "配置   MCP 通信") == "进度：联调"
        # 近似/歧义判断也用同一规范化标题。
        similar = st.find_similar_open_tasks(USER, "配置  MCP  通信")
        assert [row["title"] for row in similar] == ["配置 MCP 通信"]
        # 不同空白的同题写入不会重复建行（规范化一致 → 合并到同一行）。
        parts2 = _write_tool_parts(plugin, "配置 MCP  通信", "进度：续")
        assert "已更新任务" in "".join(parts2)
        assert len(st.get_all_tasks(USER)) == 1
    finally:
        run(plugin.terminate())


def test_same_name_multiple_items_offer_executable_disambiguation(tmp_path):
    """同名多项：澄清并列出候选 ID，可用 task_id 精确更新。"""
    plugin = make_plugin(tmp_path)
    try:
        st = plugin.storage
        # 明确新建两次同名任务，制造「同名多项」场景。
        st.upsert_task(USER, "重复标题", "active", "进度：一")
        st.upsert_task(USER, "重复标题", "active", "进度：二", create=True)
        rows = [r for r in st.get_all_tasks(USER) if r["title"] == "重复标题"]
        ids = sorted(r["id"] for r in rows)

        async def write(**kw):
            return "".join([p async for p in plugin.cyrene_update_task(
                event("写任务"), title=kw.pop("title", "重复标题"),
                summary="进度：新", **kw)])

        text = run(write())
        assert "未写入" in text
        for tid in ids:
            assert f"ID {tid}" in text  # executable disambiguation: IDs listed
        before = st.get_all_tasks(USER)
        assert len(before) == 2

        # 带 task_id：按 ID 精确更新，校验归属。
        text = run(write(task_id=ids[0]))
        assert "已更新任务" in text and f"#{ids[0]}" in text
        after = st.get_all_tasks(USER)
        assert len(after) == 2  # no new row
        target = [r for r in after if r["id"] == ids[0]][0]
        other = [r for r in after if r["id"] == ids[1]][0]
        assert "进度：新" in target["summary"]
        assert "进度：新" not in other["summary"]

        # 别的用户的 ID：拒绝，零写入。
        text = run(write(task_id=999999))
        assert "未写入" in text
        assert len(st.get_all_tasks(USER)) == 2
    finally:
        run(plugin.terminate())


def test_explicit_new_task_confirmation_overrides_ambiguity(tmp_path):
    """明确新建：用户确认后 create_new=true 可新建相似/相同标题，不无限拒绝。"""
    plugin = make_plugin(tmp_path)
    try:
        st = plugin.storage
        st.upsert_task(USER, "示例任务", "active", "进度：旧")

        async def write(title="示例任务", **kw):
            return "".join([p async for p in plugin.cyrene_update_task(
                event("写任务"), title=title, summary="进度：新任务", **kw)])

        # 不带确认参数：同名精确命中但只有一项 → 正常更新（不拦截）。
        text = run(write())
        assert "已更新任务" in text

        # 近似标题 + 无确认：澄清、零写入。
        st.upsert_task(USER, "示例任务二", "active", "进度：二")
        before = len(st.get_all_tasks(USER))
        text = run(write(title="示例任务 参"))
        assert "未写入" in text  # 近似歧义：澄清，不自动新建
        assert len(st.get_all_tasks(USER)) == before

        # 明确新建：即使同名/相近，也插入新行，不被同一段歧义逻辑拒绝。
        before = len(st.get_all_tasks(USER))
        text = run(write(create_new=True))
        assert "已更新任务" in text
        assert len(st.get_all_tasks(USER)) == before + 1

        # 再次提交相同标题 + 明确新建：仍然允许。
        text = run(write(create_new=True))
        assert "已更新任务" in text
        assert len(st.get_all_tasks(USER)) == before + 2
    finally:
        run(plugin.terminate())


def test_cplusplus_vs_c_review_not_ambiguous(tmp_path):
    """「C++ 复习」与「C 语言复习」不再被近似阈值误判为歧义。"""
    st = plugin_mod.CyreneStorage(str(tmp_path / "tasks.db"))
    st.upsert_task(USER, "C 语言复习", "active", "进度：选择题")
    similar = st.find_similar_open_tasks(USER, "C++ 复习")
    assert all(row["title"] != "C 语言复习" for row in similar)
    # 写入端也不拦截：新建 C++ 复习成功。
    plugin = make_plugin(tmp_path)
    try:
        plugin.storage = st
        parts = _write_tool_parts(plugin, "C++ 复习", "进度：模板")
        assert "已更新任务" in "".join(parts)
        titles = {row["title"] for row in st.get_all_tasks(USER)}
        assert titles == {"C 语言复习", "C++ 复习"}
    finally:
        run(plugin.terminate())


# ---------------------------------------------------------------------------
# 9. R1 rework: real composition regression (review item 4)
#    Real EverOSAdapter + real standalone LocalChat prepare path + model stub.
# ---------------------------------------------------------------------------

COMBO_MESSAGES = {
    "long_brief": (
        "任务书：本项目要求分三个阶段完成。第一阶段：搭建环境并跑通基线测试；"
        "第二阶段：按需求文档修改核心模块，注意保持接口兼容；第三阶段：整理文档并"
        "提交评审。要求：每个阶段都要有可验证的产出。"
    ),
    "short_instruction": "帮我把这段说明整理成三条要点，逐条列出来。",
    "code_block": (
        "帮我看看这段代码哪里有问题：\n```python\ndef update_task(title, summary):\n"
        "    # 要求：保留旧摘要\n    return title + summary\n```\n"
        "任务：修复后更新到任务库。"
    ),
    "quoted_text": (
        "引用一段原文：「课程要求写明：作业需提交 PDF，截止时间为周日 22:00。」"
        "请基于这段引用回答问题。"
    ),
    "tech_brief": "检查项目中重复的依赖，并计算安装包 SHA256",
    "small_talk": "今天天气不错，随便聊两句。",
    "natural_experience": "上次那个类似的情况后来怎么着来着？",
    "explicit_skip": "不用查记忆了，直接回答我这个问题。",
}

# Messages that must never receive experience injection.
NO_EXPERIENCE_INJECTION = ("long_brief", "short_instruction", "code_block",
                           "quoted_text", "tech_brief", "explicit_skip")


def _combo_session(name: str) -> str:
    """Stable 32-hex session id for the composition test (standalone validates
    sessions as 32 lowercase hex chars, so the adapter allowlist uses a hex
    prefix over the UMO)."""
    import hashlib
    digest = hashlib.sha256(("session-r1-" + name).encode()).hexdigest()
    return "a51f" + digest[:28]


def test_real_composition_regression(tmp_path):
    """真实 EverOSAdapter + standalone prepare 路径 + 模型替身的完整调用链。

    断言：每条消息模型恰好调用一次且收到完整原文一次；EverOS 检索调用次数与
    目标项目正确；任务书/代码/引用/技术词零经历注入；自然经历交流正控通过；
    明确跳过零调用；任务库前后条目差异只来自显式写入测试。
    """
    import http.client
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from standalone import LocalChat  # type: ignore  (repo on sys.path)

    db_path = tmp_path / "combo.db"
    st = plugin_mod.CyreneStorage(str(db_path))
    st.upsert_task(USER, "合成任务甲", "active", "进度：基线")

    adapter_state = {
        "episodes": [{"id": "ep_combo", "episode": "合成经历：上次类似情况的处理"}],
        "hits": [],
        "calls": [],       # (method, path, payload)
        "reads": [],       # file reads observed by the audit hook
    }

    class ComboModelHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = _json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model_stub.calls.append(body["messages"][-1]["content"])
            data = _json.dumps(
                {"choices": [{"message": {"content": "合成回复"}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    class ComboEverOSClient:
        """Records every retrieval call with its target project."""

        def request(self, method, path, payload=None, multipart=None):
            base_path = path.split("?", 1)[0]
            adapter_state["calls"].append((method, base_path, payload))
            if base_path == "/api/v2/memory/search":
                return 200, {"data": {"episodes": adapter_state["episodes"]}}
            if base_path == "/api/v2/knowledge/search":
                return 200, {"data": {"hits": adapter_state["hits"]}}
            if base_path == "/api/v2/memory/get":
                return 200, {"data": {"episodes": []}}
            return 404, {}

    # Audited file reads: the course gate must not read any file when it
    # refuses a partial binding (zero file reads).
    real_open = __builtins__["open"] if isinstance(__builtins__, dict) else __builtins__.open

    def audited_open(file, *args, **kwargs):
        name = str(file)
        if name.endswith(".txt") or "requirement" in name:
            adapter_state["reads"].append(name)
        return real_open(file, *args, **kwargs)

    model_stub = types.SimpleNamespace(calls=[])
    with ThreadingHTTPServer(("127.0.0.1", 0), ComboModelHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            data_dir = tmp_path / "combo-local"
            data_dir.mkdir(parents=True)
            settings = {
                "owner_user_id": USER,
                "models": {"default": {"model": "combo-model",
                                        "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "everos_adapter": {
                    "enabled": True,
                    "writes_enabled": False,
                    "natural_experience_fallback": True,
                    # Course-binding drill: keyword routing on so course
                    # queries reach the binding gate; technical words still
                    # never route to experience (covered by the adapter tests).
                    "keyword_routing_enabled": True,
                    "allowed_prefixes": ["a51f"],
                    "course_aliases": {
                        "完整课程": {"course_id": "c-full", "project_id": "course-req",
                                     "requirement_path": str(tmp_path / "req.txt")},
                        "缺要求课程": {"course_id": "c-partial", "project_id": "course-req-x"},
                    },
                },
            }
            (data_dir / "settings.json").write_text(_json.dumps(settings), encoding="utf-8")
            import builtins
            builtins.open = audited_open
            try:
                chat = LocalChat(data_dir, settings)
            finally:
                builtins.open = real_open
            try:
                # Point the plugin storage at the pre-seeded task DB.
                chat.plugin.storage = st
                adapter = chat.everos_adapter
                assert adapter is not None, "standalone entry must build the adapter"
                adapter.client = ComboEverOSClient()
                adapter.config.cyrene_db = str(db_path)
                adapter.config.requirement_path = str(tmp_path / "req.txt")

                tasks_before = st.get_all_tasks(USER)

                # Every message: model called exactly once, full text once.
                for name, text in COMBO_MESSAGES.items():
                    session = _combo_session(name)
                    model_stub.calls.clear()
                    adapter_state["calls"].clear()
                    reply = run(chat.chat(session, text))
                    assert reply == "合成回复", name
                    assert len(model_stub.calls) == 1, (name, model_stub.calls)
                    received = model_stub.calls[0]
                    assert received.count(text) == 1, name  # full original once
                    if name in NO_EXPERIENCE_INJECTION:
                        # 任务书/代码/引用/技术词/明确跳过/短指令：零经历检索零注入。
                        assert not any(p == "/api/v2/memory/search"
                                       for _, p, _ in adapter_state["calls"]), name
                        assert "合成经历" not in received, name
                        assert "everos episode" not in received, name
                    elif name in ("small_talk", "natural_experience"):
                        # 自然交流（含闲聊）在 opt-in fallback 下允许经历召回。
                        assert any(p == "/api/v2/memory/search"
                                   for _, p, _ in adapter_state["calls"]), name
                # Natural experience conversation: exactly one memory search,
                # targeted at the experience project, content injected.
                session = _combo_session("natural_experience")
                model_stub.calls.clear()
                adapter_state["calls"].clear()
                run(chat.chat(session, COMBO_MESSAGES["natural_experience"]))
                searches = [p for _, p, pl in adapter_state["calls"]
                            if p == "/api/v2/memory/search"]
                assert len(searches) == 1
                assert all(pl.get("project_id") == "shared-experience"
                           for _, p, pl in adapter_state["calls"]
                           if p == "/api/v2/memory/search")
                assert "合成经历" in model_stub.calls[0]

                # Partial course binding: refused, zero calls, zero file reads.
                session = _combo_session("partial_course")
                adapter_state["calls"].clear()
                adapter_state["reads"].clear()
                run(chat.chat(session, "缺要求课程的要求是什么？"))
                assert adapter_state["calls"] == []
                assert adapter_state["reads"] == []

                # Complete unique binding: retrieves from exactly that project.
                session = _combo_session("full_course")
                adapter_state["calls"].clear()
                run(chat.chat(session, "完整课程的要求是什么？"))
                ksearches = [(p, pl) for _, p, pl in adapter_state["calls"]
                             if p == "/api/v2/knowledge/search"]
                assert ksearches and all(pl.get("project_id") == "course-req"
                                         for _, pl in ksearches)

                # Read-only path never writes tasks: content unchanged.
                assert st.get_all_tasks(USER) == tasks_before
                assert adapter.metrics["everos_writes"] == 0
            finally:
                run(chat.close())
        finally:
            server.shutdown()
            worker.join()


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
                                                 "project_id": "course-req",
                                                 "requirement_path": "nonexistent-req.txt"}})
    ad.client.episodes = [{"id": "ep_1", "episode": "合成经历"}]
    ad.client.hits = [{"document": {"doc_id": "d1", "title": "00_要求"},
                       "topic_id": "t1", "content": "课程要求原文"}]
    for msg in ("课程甲的要求是什么？", "课程现在做到哪？", "以前旧统计怎么写的？",
                "上次那个类似的情况后来怎么着来着？", "普通任务书，要求写清楚。"):
        ad.answer_context(SESSION, msg)
    # Read-only path: zero writes, and the task DB is byte-identical.
    assert ad.metrics["everos_writes"] == 0
    assert db.read_bytes() == db_before
    # Every retrieval call went to the read APIs only.
    assert all(path in ("/api/v2/memory/search", "/api/v2/knowledge/search",
                        "/api/v2/memory/get")
               for _, path, _ in ad.client.calls)

def test_photo_repeat_and_prior_tech_phrases_do_not_recall(tmp_path):
    """含照片/重复或「之前…处理」但明显是技术任务的句子不得触发经历检索。"""
    ad = make_adapter(tmp_path, natural_experience_fallback=True,
                      keyword_routing_enabled=False)
    ad.client.episodes = [{"id": "ep_x", "episode": "合成经历"}]
    for msg in (
        "这段代码里照片模块重复，怎么处理？",
        "帮我看下这张照片为什么重复了",
        "检查一下之前的配置文件怎么处理的，并计算 SHA256",
    ):
        r = ad.answer_context(SESSION, msg)
        assert r["route"] in ("none", "skipped"), msg
        assert r["everos_calls"] == 0 and r["context"] == "", msg
    assert ad.client.calls == []

    # 自然回忆正控仍保留。
    r = ad.answer_context(SESSION, "上次那个类似的情况后来怎么着来着？")
    assert r["route"] == "experience" and r["everos_calls"] == 1


def test_task_id_normalizes_title_and_create_new_skips_section_guard(tmp_path):
    """按 ID 更新消除历史标题空白；明确新建不被既有任务分段保护误拦。"""
    plugin = make_plugin(tmp_path)
    try:
        st = plugin.storage
        # 模拟历史未规范化标题 + 分段摘要。
        st.upsert_task(USER, "旧任务", "active", "进度：旧；下一步：等确认")
        conn = sqlite3.connect(st.db_path)
        conn.execute("UPDATE tasks SET title = ? WHERE user_id = ?", ("  旧   任务  ", USER))
        conn.commit()
        conn.close()
        task_id = st.get_all_tasks(USER)[0]["id"]

        async def write(title, summary, **kw):
            return "".join([p async for p in plugin.cyrene_update_task(
                event("写任务"), title=title, summary=summary, **kw)])

        # task_id 路径以目标规范化标题落库，不留下双重空格。
        text = run(write("不同标题", "进度：新；下一步：继续", task_id=task_id))
        assert "已更新任务" in text and "旧 任务" in text
        row = st.get_task_by_id(USER, task_id)
        assert row["title"] == "旧 任务"
        assert "旧 任务" in row["title"] and "  " not in row["title"]

        # create_new=true 时，既有任务有分段摘要也不拦新建无标签摘要的新任务。
        before = len(st.get_all_tasks(USER))
        text2 = run(write("旧 任务", "这是新任务的无标签摘要", create_new=True))
        assert "已更新任务" in text2
        assert len(st.get_all_tasks(USER)) == before + 1
    finally:
        run(plugin.terminate())


def test_task_id_guard_checks_real_target_and_normal_update_still_works(tmp_path):
    """按 ID 更新必须对真实目标执行受管项目保护；普通任务仍可正常更新。"""
    plugin = make_plugin(tmp_path)
    try:
        st = plugin.storage
        st.upsert_task(USER, "受管项目", "active", "进度：受管旧值")
        st.upsert_task(USER, "普通任务", "active", "进度：普通旧值")
        tasks = st.get_all_tasks(USER)
        managed_id = [r["id"] for r in tasks if r["title"] == "受管项目"][0]
        normal_id = [r["id"] for r in tasks if r["title"] == "普通任务"][0]

        class GuardPilot:
            def legacy_denied(self, sid, title):
                return title == "受管项目"

        plugin.pilot = GuardPilot()

        async def write(title, summary, **kw):
            return "".join([p async for p in plugin.cyrene_update_task(
                event("写任务"), title=title, summary=summary, **kw)])

        # 传入不同标题试图绕过保护：仍必须按真实目标「受管项目」拒绝，零写入。
        before = st.get_task_by_id(USER, managed_id)
        text = run(write("随便写的标题", "进度：绕过尝试", task_id=managed_id))
        assert "已拒绝" in text
        after = st.get_task_by_id(USER, managed_id)
        assert after == before

        # 普通目标按 ID 正常更新。
        text2 = run(write("普通任务", "进度：普通新值", task_id=normal_id))
        assert "已更新任务" in text2 and f"#{normal_id}" in text2
        updated = st.get_task_by_id(USER, normal_id)
        assert "普通新值" in updated["summary"]
    finally:
        run(plugin.terminate())


def test_real_remote_memory_to_standalone_prepare_taskbook(tmp_path):
    """真实 RemoteMemory → 独立服务 astrbot_memory(prepare) 的组合回归：
    普通任务书不产生错误 direct、不误注入经历，原始消息完整保留；同一桥接
    配置下自然经历正控证明检索链路确实可用。"""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from standalone import LocalChat  # type: ignore

    token = "r1remote" + "a" * 40
    old_token = os.environ.get("CYRENE_ASTRBOT_BRIDGE_TOKEN")
    os.environ["CYRENE_ASTRBOT_BRIDGE_TOKEN"] = token  # 必须在 LocalChat 之前设置
    server = None
    chat = None
    try:
        data_dir = tmp_path / "remote-local"
        data_dir.mkdir(parents=True)
        settings = {
            "owner_user_id": USER,
            "models": {"default": {"model": "stub", "base_url": "http://127.0.0.1:1/v1"}},
            "memory": {
                "livingmemory_compat": {"enabled": False},
                "memory_injection": {"enabled": False},
                "embedding": {"enabled": False},
                "reflection": {"enabled": False},
                "core_shadow_enable": False,
                "core_recall_pilot_enable": False,
            },
            "astrbot_bridge": {
                "enabled": True,
                "platform_id": "synthetic-instance",
                "sender_id": USER,
            },
            "everos_adapter": {
                "enabled": True,
                "writes_enabled": False,
                "natural_experience_fallback": True,
                "keyword_routing_enabled": False,
                "allowed_prefixes": ["session-"],
                "experience_project": "shared-experience",
            },
        }
        (data_dir / "settings.json").write_text(_json.dumps(settings), encoding="utf-8")
        chat = LocalChat(data_dir, settings)
        assert chat.bridge_token == token, "bridge token must come from env before LocalChat"
        assert chat.bridge_platform == "synthetic-instance"
        adapter = chat.everos_adapter
        assert adapter is not None, "standalone entry must build the adapter"
        client = FakeClient()
        client.episodes = [{"id": "ep_remote", "episode": "合成经历：远程正控命中"}]
        adapter.client = client
        seen_queries = []
        original_answer = adapter.answer_context

        def spy_answer(session, query):
            seen_queries.append((session, query))
            return original_answer(session, query)

        adapter.answer_context = spy_answer

        bridge_requests = []
        bridge_responses = []

        class BridgeHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                if self.path != "/api/v1/astrbot/memory":
                    self.send_error(404)
                    return
                if self.headers.get("Authorization") != "Bearer " + token:
                    self.send_error(403)
                    return
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                payload = _json.loads(raw)
                bridge_requests.append(payload)
                result = run(chat.astrbot_memory(payload))
                bridge_responses.append(result)
                data = _json.dumps(result, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        plugin = make_plugin(tmp_path)
        try:
            plugin.remote_memory = plugin_mod.RemoteMemory({
                "endpoint": f"http://127.0.0.1:{server.server_port}",
                "platform_id": "synthetic-instance",
                "sender_id": USER,
            })

            # 1) 普通任务书：HTTP 成功、prepare 实际执行、适配器实际收到原文。
            text = MESSAGES["long_brief"]
            item = event(text)
            req = types.SimpleNamespace(prompt="ORIGINAL-TASKBOOK")
            run(plugin.on_llm_request(item, req))
            assert len(bridge_requests) == 1, bridge_requests
            assert bridge_requests[0]["action"] == "prepare"
            assert bridge_requests[0]["text"] == text
            assert len(bridge_responses) == 1
            assert bridge_responses[0].get("direct") is None, bridge_responses[0]
            assert "prefix" in bridge_responses[0]
            assert seen_queries and seen_queries[-1][1] == text, seen_queries
            assert not item.stopped, "prepare returned an erroneous direct reply"
            assert item.sent == [], item.sent
            assert req.prompt == "ORIGINAL-TASKBOOK", req.prompt
            assert client.calls == [], "task brief must not trigger experience retrieval"

            # 2) 自然经历正控：同一桥接配置下检索确实发生并注入上下文。
            exp_text = "上次那个类似的情况后来怎么着来着？"
            item2 = event(exp_text)
            req2 = types.SimpleNamespace(prompt="ORIGINAL-EXPERIENCE")
            run(plugin.on_llm_request(item2, req2))
            assert len(bridge_requests) == 2
            assert bridge_requests[1]["action"] == "prepare"
            assert bridge_requests[1]["text"] == exp_text
            assert len(bridge_responses) == 2
            assert bridge_responses[1].get("direct") is None
            assert "合成经历：远程正控命中" in bridge_responses[1].get("prefix", "")
            assert [p for _, p, _ in client.calls].count("/api/v2/memory/search") == 1
            assert seen_queries[-1][1] == exp_text
            assert not item2.stopped and item2.sent == []
            assert "合成经历：远程正控命中" in req2.prompt
            assert "ORIGINAL-EXPERIENCE" in req2.prompt
        finally:
            run(plugin.terminate())
    finally:
        if server is not None:
            server.shutdown()
        if chat is not None:
            run(chat.close())
        if old_token is None:
            os.environ.pop("CYRENE_ASTRBOT_BRIDGE_TOKEN", None)
        else:
            os.environ["CYRENE_ASTRBOT_BRIDGE_TOKEN"] = old_token


def test_astrbot_4304_tool_doc_types():
    """Check the argument types parsed by AstrBot 4.30.4 before activation."""
    import ast
    import re

    aliases = {"int": "number", "float": "number", "str": "string", "bool": "boolean",
               "list": "array", "tuple": "array", "set": "array", "dict": "object"}
    supported = {"string", "number", "object", "array", "boolean"}
    tools = {}
    for node in ast.walk(ast.parse((REPO / "main.py").read_text(encoding="utf-8"))):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if not any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                   and d.func.attr == "llm_tool" for d in node.decorator_list):
            continue
        doc = ast.get_docstring(node) or ""
        params = dict(re.findall(r"(?m)^\s*(\w+) \((\w+)\):", doc.partition("Args:")[2]))
        tools[node.name] = params
        for key, kind in params.items():
            assert aliases.get(kind, kind) in supported, (node.name, key, kind)
    assert tools["cyrene_update_task"]["task_id"] == "number"
    assert tools["cyrene_update_task"]["create_new"] == "boolean"


def test_task_id_rejects_invalid_numbers_without_writes(tmp_path):
    plugin = make_plugin(tmp_path)
    try:
        storage = plugin.storage
        storage.upsert_task(USER, "合成任务", "active", "进度：旧")
        before = storage.get_all_tasks(USER)
        tid = before[0]["id"]

        async def write(value):
            return "".join([p async for p in plugin.cyrene_update_task(
                event("更新"), title="合成任务", summary="进度：新", task_id=value)])

        for value in (tid + 0.5, True, False, None, -1, 2**63, "1", 0.0):
            assert "未写入" in run(write(value))
            assert storage.get_all_tasks(USER) == before
        assert "已更新任务" in run(write(tid))
    finally:
        run(plugin.terminate())
