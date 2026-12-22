"""Synthetic regression coverage for the optional EverOS adapter.

All records, documents, sessions and task titles in this file are synthetic.
"""

import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "experiments" / "everos_adapter"))

import adapter as adapter_mod  # noqa: E402
from adapter import (  # noqa: E402
    AdapterConfig,
    EverOSAdapter,
    build_config_from_settings,
)


class FakeClient:
    def __init__(self):
        self.docs = {}
        self.episodes = []
        self.uploads = 0
        self.calls = 0
        self.adds = 0
        self.flushes = 0
        self.searches = []
        self.fail_paths = {}

    def request(self, method, path, payload=None, multipart=None):
        self.calls += 1
        base_path = path.split("?", 1)[0]
        if base_path in self.fail_paths:
            return self.fail_paths[base_path], {}
        if method == "POST" and base_path == "/api/v2/knowledge/documents":
            self.uploads += 1
            did = f"d_{self.uploads}"
            self.docs[did] = {
                "title": multipart.get("title"),
                "project_id": multipart.get("project_id"),
            }
            return 201, {"data": {"doc_id": did}}
        if method == "GET" and path.startswith("/api/v2/knowledge/documents/"):
            did = base_path.rsplit("/", 1)[-1]
            return (200, {"data": self.docs[did]}) if did in self.docs else (404, {})
        if method == "GET" and path.startswith("/api/v2/knowledge/documents?"):
            from urllib.parse import parse_qs, urlparse

            proj = parse_qs(urlparse(path).query).get("project_id", [""])[0]
            items = [
                {"doc_id": k, **v}
                for k, v in self.docs.items()
                if v["project_id"] == proj
            ]
            return 200, {"data": {"items": items}}
        if method == "POST" and base_path == "/api/v2/knowledge/search":
            self.searches.append((base_path, payload))
            return 200, {"data": {"hits": []}}
        if method == "POST" and base_path == "/api/v2/memory/search":
            return 200, {"data": {"episodes": []}}
        if method == "POST" and base_path == "/api/v2/memory/get":
            proj = (payload or {}).get("project_id")
            episodes = [
                e for e in self.episodes
                if proj is None or e.get("project_id", proj) == proj
            ]
            return 200, {"data": {"episodes": episodes}}
        if method == "POST" and base_path == "/api/v2/memory/add":
            self.adds += 1
            self.episodes.append({
                "id": f"ep_{self.adds}",
                "session_id": (payload or {}).get("session_id"),
                "episode": "合成经历原文",
                "project_id": (payload or {}).get("project_id"),
            })
            return 200, {"data": {}}
        if method == "POST" and base_path == "/api/v2/memory/flush":
            self.flushes += 1
            return 200, {"data": {"status": "extracted"}}
        return 404, {}


def _adapter(tmp_path, **kw):
    opts = dict(
        enabled=True,
        writes_enabled=True,
        base_url="http://unused",
        source_map_path=str(tmp_path / "map.json"),
        project_scopes={
            "course_requirement": "course-req",
            "course_requirement_alt": "course-req-2",
            "historical_stats": "course-stats",
        },
        experience_project="shared-experience",
    )
    opts.update(kw)
    cfg = AdapterConfig(**opts)
    ad = EverOSAdapter(cfg)
    ad.client = FakeClient()
    return ad


def test_standalone_settings_env_timeout_and_json_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("EVEROS_ADAPTER_TIMEOUT", "1.25")
    cfg = build_config_from_settings(
        {"enabled": True, "writes_enabled": False, "base_url": "http://unused"},
        actor="synthetic-actor",
        data_dir=tmp_path,
    )
    assert cfg.enabled is True
    assert cfg.writes_enabled is False
    assert cfg.user_id == "synthetic-actor"
    assert cfg.query_timeout_seconds == 1.25
    assert cfg.source_map_path == str(tmp_path / "everos_source_map.json")

    cfg_json = build_config_from_settings(
        {"enabled": True, "query_timeout_seconds": 0.4},
        actor="synthetic-actor",
        data_dir=tmp_path,
        cyrene_db=tmp_path / "explicit.db",
        source_map_path=tmp_path / "explicit_map.json",
    )
    assert cfg_json.query_timeout_seconds == 0.4
    assert cfg_json.cyrene_db == str(tmp_path / "explicit.db")
    assert cfg_json.source_map_path == str(tmp_path / "explicit_map.json")

    cfg_json_paths = build_config_from_settings(
        {
            "enabled": True,
            "cyrene_db": str(tmp_path / "json_custom.db"),
            "source_map_path": str(tmp_path / "json_custom_map.json"),
        },
        actor="synthetic-actor",
        data_dir=tmp_path,
        cyrene_db=tmp_path / "fallback.db",
        source_map_path=tmp_path / "fallback_map.json",
    )
    assert cfg_json_paths.cyrene_db == str(tmp_path / "json_custom.db")
    assert cfg_json_paths.source_map_path == str(tmp_path / "json_custom_map.json")


def test_default_off_and_normal_session_zero_calls(tmp_path):
    assert AdapterConfig().enabled is False
    assert AdapterConfig().writes_enabled is False
    ad = _adapter(tmp_path, enabled=False, writes_enabled=True)
    assert ad.should_handle("everos-test-a") is False
    result = ad.answer_context("everos-test-a", "课程要求是什么？")
    assert (
        result["enabled"], result["route"], result["everos_calls"],
        result["injection_chars"], result["writes"],
    ) == (False, "disabled", 0, 0, 0)
    assert ad.client.calls == 0

    ad2 = _adapter(tmp_path / "normal", enabled=True)
    assert ad2.should_handle("prod-chat-001") is False
    result2 = ad2.answer_context("prod-chat-001", "课程要求是什么？")
    assert result2["enabled"] is False
    assert result2["everos_calls"] == 0
    assert ad2.client.calls == 0


def test_same_name_files_in_two_courses_do_not_collide(tmp_path):
    first = tmp_path / "course_a" / "00_要求.txt"
    second = tmp_path / "course_b" / "00_要求.txt"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("课程甲的要求", encoding="utf-8")
    second.write_text("课程乙的要求", encoding="utf-8")
    ad = _adapter(tmp_path)
    r1 = ad.ensure_document(
        "course_requirement", "req-a", first, "00_要求", "course_requirement"
    )
    r2 = ad.ensure_document(
        "course_requirement", "req-b", second, "00_要求", "course_requirement_alt"
    )
    r1b = ad.ensure_document(
        "course_requirement", "req-a", first, "00_要求", "course_requirement"
    )
    r2b = ad.ensure_document(
        "course_requirement", "req-b", second, "00_要求", "course_requirement_alt"
    )
    assert r1["action"] == "uploaded" and r2["action"] == "uploaded"
    assert r1["doc_id"] != r2["doc_id"] and ad.client.uploads == 2
    assert r1b["action"] == "reused" and r1b["doc_id"] == r1["doc_id"]
    assert r2b["action"] == "reused" and r2b["doc_id"] == r2["doc_id"]
    assert len(ad.source_map.data["docs"]) == 2


def test_adapter_client_timeout_uses_configured_limit(tmp_path):
    cfg = AdapterConfig(
        enabled=True,
        base_url="http://unused",
        source_map_path=str(tmp_path / "map.json"),
        query_timeout_seconds=0.75,
    )
    ad = EverOSAdapter(cfg)
    assert ad.query_timeout_seconds == 0.75
    assert ad.client.timeout == 0.75


def test_writes_disabled_skips_document_upload(tmp_path):
    doc = tmp_path / "00_要求.txt"
    doc.write_text("课程要求", encoding="utf-8")
    ad = _adapter(tmp_path, writes_enabled=False)
    result = ad.ensure_document(
        "course_requirement", "req-a", doc, "00_要求", "course_requirement"
    )
    assert result["action"] == "skipped"
    assert result["writes"] == 0
    assert ad.client.uploads == 0


def test_stale_mapping_relocates_then_reuploads(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda _seconds: None)
    doc = tmp_path / "00_要求.txt"
    doc.write_text("课程要求", encoding="utf-8")
    ad = _adapter(tmp_path)
    first = ad.ensure_document(
        "course_requirement", "req-a", doc, "00_要求", "course_requirement"
    )
    old_doc_id = first["doc_id"]

    # The remote document still exists under a new id; reconcile without a write.
    ad.client.docs.clear()
    ad.client.docs["d_relocated"] = {
        "title": "00_要求",
        "project_id": "course-req",
    }
    relocated = ad.ensure_document(
        "course_requirement", "req-a", doc, "00_要求", "course_requirement"
    )
    assert relocated["action"] == "relocated"
    assert relocated["doc_id"] == "d_relocated"
    assert relocated["replaced_stale_id"] == old_doc_id
    assert relocated["writes"] == 0
    assert ad.client.uploads == 1

    # The document is gone remotely; re-import only with explicit write permission.
    ad.client.docs.clear()
    reuploaded = ad.ensure_document(
        "course_requirement", "req-a", doc, "00_要求", "course_requirement"
    )
    assert reuploaded["action"] == "reuploaded"
    assert reuploaded["doc_id"] != "d_relocated"
    assert reuploaded["writes"] == 1
    assert ad.client.uploads == 2
    assert len(ad.source_map.data["docs"]) == 1


def test_ambiguous_update_never_blocks_and_never_queries_fixed_task_ids(tmp_path):
    """R1 / Issue #16: the read-only adapter must not intercept ambiguous
    writes, must not return a blocking clarify, and must not query fixed
    task ids 1/2.  Confirmation happens at the real write entry only."""
    db = tmp_path / "cyrene.db"
    conn = sqlite3.connect(db)
    conn.execute("create table tasks (id integer primary key, title text)")
    conn.executemany(
        "insert into tasks(id,title) values (?,?)",
        [(1, "示例任务一"), (2, "示例任务二")],
    )
    conn.commit()
    conn.close()
    before = db.read_bytes()
    ad = _adapter(tmp_path, cyrene_db=str(db))
    result = ad.answer_context(
        "everos-test-unbound", "帮我把示例任务的进度更新一下"
    )
    assert result["route"] == "ambiguous_update" and result["enabled"] is True
    # No blocking clarify any more; at most an explicit "ignored" marker.
    assert not result.get("clarify")
    assert result.get("clarify_ignored") is True
    assert result["context"] == "" and result["sources"] == []
    assert "candidates" not in result.get("meta", {})
    assert (
        result["everos_calls"], result["injection_chars"], result["writes"]
    ) == (0, 0, 0)
    assert ad.client.calls == 0 and db.read_bytes() == before


def test_experience_reconciles_reuses_and_blocks_duplicate_writes(tmp_path):
    ad = _adapter(tmp_path)
    messages = [
        {"role": "user", "content": "合成问题"},
        {"role": "assistant", "content": "合成回答"},
    ]

    ad.client.episodes = [{
        "id": "ep_existing",
        "session_id": "session-experience",
        "episode": "合成经历原文",
        "project_id": "shared-experience",
    }]
    reconciled = ad.ensure_experience(
        "event-demo", ["source-1"], "session-experience",
        "shared-experience", messages,
    )
    assert reconciled["action"] == "reconciled_existing"
    assert reconciled["episode_id"] == "ep_existing"
    assert reconciled["writes"] == 0 and ad.client.adds == 0

    reused = ad.ensure_experience(
        "event-demo", ["source-1"], "session-experience",
        "shared-experience", messages,
    )
    assert reused["action"] == "reused"
    assert reused["episode_id"] == "ep_existing"
    assert reused["writes"] == 0 and ad.client.adds == 0

    ad.client.episodes = [{
        "id": "ep_empty",
        "session_id": "session-empty",
        "episode": "",
        "project_id": "shared-experience",
    }]
    blocked = ad.ensure_experience(
        "event-empty", ["source-2"], "session-empty",
        "shared-experience", messages,
    )
    assert blocked["action"] == "blocked_existing_empty"
    assert blocked["writes"] == 0 and ad.client.adds == 0

    ad.client.episodes = []
    written = ad.ensure_experience(
        "event-new", ["source-3"], "session-new",
        "shared-experience", messages,
    )
    assert written["action"] == "written"
    assert written["writes"] == 1 and ad.client.adds == 1
    assert ad.client.flushes == 1

    retry = ad.ensure_experience(
        "event-new", ["source-3"], "session-new",
        "shared-experience", messages,
    )
    assert retry["action"] == "reused"
    assert retry["writes"] == 0 and ad.client.adds == 1


def test_session_route_binding_is_per_session_and_default_deny(tmp_path):
    req = tmp_path / "req.txt"
    req.write_text("课程要求：示例课程说明。", encoding="utf-8")
    session_course = "session-course-demo"
    session_experience = "session-experience-demo"
    session_other = "session-other-demo"
    ad = _adapter(
        tmp_path,
        keyword_routing_enabled=True,
        session_routes={
            session_course: ["course_requirement"],
            session_experience: ["experience"],
        },
        allowed_prefixes=("session-",),
        requirement_path=str(req),
        course_aliases={
            "课程甲": {
                "course_id": "course-demo",
                "project_id": "course-req",
                "requirement_path": str(req),
            }
        },
    )

    course_ok = ad.answer_context(
        session_course, "课程「课程甲」的课程要求是什么？"
    )
    assert course_ok["enabled"] is True
    assert course_ok["route"] == "course_requirement"
    assert course_ok["everos_calls"] == 1 and course_ok["writes"] == 0
    assert course_ok["meta"]["course_id"] == "course-demo"
    assert course_ok["meta"]["alias"] == "课程甲"
    assert "cyrene://course/course-demo/00_要求" in course_ok["sources"]
    assert "示例课程说明" in course_ok["context"]
    assert any(
        path == "/api/v2/knowledge/search"
        and payload.get("project_id") == "course-req"
        for path, payload in ad.client.searches
    )

    seen = ad.client.calls
    course_cross = ad.answer_context(
        session_course, "上次那个类似的情况后来怎么着来着？"
    )
    assert course_cross["enabled"] is False
    assert course_cross["reason"] == "route_not_allowed"
    assert (
        course_cross["everos_calls"], course_cross["injection_chars"],
        course_cross["writes"],
    ) == (0, 0, 0)
    assert ad.client.calls == seen

    experience_ok = ad.answer_context(
        session_experience, "上次那个类似的情况后来怎么着来着？"
    )
    assert experience_ok["enabled"] is True
    assert experience_ok["route"] == "experience"
    assert experience_ok["everos_calls"] == 1 and experience_ok["writes"] == 0

    seen = ad.client.calls
    experience_cross = ad.answer_context(
        session_experience, "课程「课程甲」的课程要求是什么？"
    )
    assert experience_cross["enabled"] is False
    assert experience_cross["reason"] == "route_not_allowed"
    assert (
        experience_cross["everos_calls"], experience_cross["injection_chars"],
        experience_cross["writes"],
    ) == (0, 0, 0)
    assert ad.client.calls == seen

    # Other sessions never enter the adapter, even with a shared prefix.
    assert ad.should_handle(session_other) is False
    for query in ("课程「课程甲」的课程要求是什么？", "上次那个类似的情况后来怎么着来着？"):
        result = ad.answer_context(session_other, query)
        assert result["enabled"] is False
        assert result["everos_calls"] == 0 and result["writes"] == 0
    assert ad.client.calls == seen


def test_fallback_when_everos_unavailable(tmp_path):
    # Keyword-route drills need the experimental routing flag enabled, and
    # course retrieval needs an explicit unique course binding (Issue #16).
    req = tmp_path / "req.txt"
    req.write_text("课程要求：示例课程说明。", encoding="utf-8")
    ad = _adapter(
        tmp_path,
        keyword_routing_enabled=True,
        course_aliases={
            "课程甲": {
                "course_id": "course-demo",
                "project_id": "course-req",
                "requirement_path": str(req),
            }
        },
    )
    ad.client.fail_paths["/api/v2/knowledge/search"] = 503
    course_result = ad.answer_context("everos-test-a", "课程「课程甲」的要求是什么？")
    assert course_result["enabled"] is False
    assert course_result["route"] == "fallback_everos_unavailable"
    assert course_result["context"] == "" and course_result["sources"] == []
    assert course_result["everos_calls"] == 1 and course_result["writes"] == 0

    ad.client.fail_paths = {"/api/v2/memory/search": 503}
    experience_result = ad.answer_context(
        "everos-test-b", "上次那个类似的情况后来怎么着来着？"
    )
    assert experience_result["enabled"] is False
    assert experience_result["route"] == "fallback_everos_unavailable"
    assert experience_result["context"] == "" and experience_result["sources"] == []
    assert experience_result["everos_calls"] == 1 and experience_result["writes"] == 0
