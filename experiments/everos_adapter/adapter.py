"""Closable EverOS adapter for isolated Cyrene experiment sessions.

Default OFF. It only activates for explicit allowed session prefixes, and only
writes when writes are explicitly enabled for an isolated test root.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

DEFAULT_REQUIREMENT = "course/requirements.txt"
DEFAULT_OLD_STATS = "samples/historical_stats.txt"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(raw.encode("utf-8"))


@dataclass
class AdapterConfig:
    enabled: bool = False
    writes_enabled: bool = False
    allowed_prefixes: tuple[str, ...] = ("everos-test-",)
    base_url: str = "http://127.0.0.1:18975"
    app_id: str = "cyrene-adapter"
    user_id: str = "demo-user"
    cyrene_db: str = "cyrene_test.db"
    workspace_root: str = "."
    source_map_path: str = "source_map.json"
    requirement_path: str = DEFAULT_REQUIREMENT
    historical_stats_path: str = DEFAULT_OLD_STATS
    task_id: int = 0
    project_scopes: dict[str, str] = field(default_factory=lambda: {
        "course_requirement": "course-req",
        "historical_stats": "course-stats",
    })
    experience_project: str = "shared-experience"
    course_aliases: dict[str, dict[str, Any]] = field(default_factory=dict)
    session_routes: dict[str, list[str] | str] = field(default_factory=dict)
    trace_path: str = ""
    observe_path: str = ""
    max_injection_chars: int = 3500
    natural_experience_fallback: bool = False
    query_timeout_seconds: float = 2.0
    # Experimental full-text keyword routing.  Default OFF: keyword routing on
    # the whole message misfires on ordinary task briefs (Issue #16).  When
    # disabled, free-form messages stay "none" and only explicit experience
    # intent still reaches the experience route.
    keyword_routing_enabled: bool = False

    @classmethod
    def from_env(cls) -> "AdapterConfig":
        cfg = cls()
        cfg.enabled = os.environ.get("EVEROS_ADAPTER_ENABLED", "0") == "1"
        cfg.writes_enabled = os.environ.get("EVEROS_ADAPTER_WRITES", "0") == "1"
        prefixes = os.environ.get("EVEROS_ADAPTER_SESSIONS", "")
        if prefixes:
            cfg.allowed_prefixes = tuple(x.strip() for x in prefixes.split(",") if x.strip())
        mapping = {
            "EVEROS_ADAPTER_URL": "base_url",
            "EVEROS_ADAPTER_APP": "app_id",
            "EVEROS_ADAPTER_DB": "cyrene_db",
            "EVEROS_ADAPTER_MAP": "source_map_path",
            "EVEROS_ADAPTER_WORKSPACE": "workspace_root",
        }
        for env, attr in mapping.items():
            if os.environ.get(env):
                setattr(cfg, attr, os.environ[env])
        if os.environ.get("EVEROS_ADAPTER_REQ"):
            cfg.requirement_path = os.environ["EVEROS_ADAPTER_REQ"]
        if os.environ.get("EVEROS_ADAPTER_OLD"):
            cfg.historical_stats_path = os.environ["EVEROS_ADAPTER_OLD"]
        if os.environ.get("EVEROS_ADAPTER_TIMEOUT"):
            try:
                cfg.query_timeout_seconds = float(os.environ["EVEROS_ADAPTER_TIMEOUT"])
            except ValueError:
                pass
        return cfg


def build_config_from_settings(settings: dict[str, Any] | None, *, actor: str,
                               data_dir: str | Path, cyrene_db: str | Path | None = None,
                               source_map_path: str | Path | None = None) -> AdapterConfig:
    """Build standalone config: explicit JSON values, then env, then defaults."""
    adapter_settings = settings or {}
    defaults = AdapterConfig.from_env()
    data = Path(data_dir)
    timeout = adapter_settings.get("query_timeout_seconds")
    if timeout is None:
        timeout = defaults.query_timeout_seconds
    resolved_cyrene_db = adapter_settings.get("cyrene_db")
    if not resolved_cyrene_db:
        resolved_cyrene_db = cyrene_db if cyrene_db is not None else data / "cyrene_memory.db"
    resolved_map = adapter_settings.get("source_map_path")
    if not resolved_map:
        resolved_map = source_map_path if source_map_path is not None else data / "everos_source_map.json"
    return AdapterConfig(
        enabled=True,
        writes_enabled=bool(adapter_settings.get("writes_enabled", False)),
        allowed_prefixes=tuple(adapter_settings.get("allowed_prefixes") or defaults.allowed_prefixes),
        base_url=adapter_settings.get("base_url", defaults.base_url),
        app_id=adapter_settings.get("app_id", defaults.app_id),
        user_id=adapter_settings.get("user_id", actor),
        cyrene_db=str(resolved_cyrene_db),
        workspace_root=adapter_settings.get("workspace_root", defaults.workspace_root),
        source_map_path=str(resolved_map),
        requirement_path=adapter_settings.get("requirement_path", defaults.requirement_path),
        historical_stats_path=adapter_settings.get("historical_stats_path", defaults.historical_stats_path),
        task_id=int(adapter_settings.get("task_id", defaults.task_id)),
        project_scopes=adapter_settings.get("project_scopes") or defaults.project_scopes,
        experience_project=adapter_settings.get("experience_project", defaults.experience_project),
        course_aliases=adapter_settings.get("course_aliases") or {},
        session_routes=adapter_settings.get("session_routes") or {},
        trace_path=adapter_settings.get("trace_path", ""),
        observe_path=adapter_settings.get("observe_path", "") or defaults.observe_path,
        max_injection_chars=int(adapter_settings.get("max_injection_chars", defaults.max_injection_chars)),
        natural_experience_fallback=bool(adapter_settings.get("natural_experience_fallback", defaults.natural_experience_fallback)),
        query_timeout_seconds=float(timeout),
        keyword_routing_enabled=bool(adapter_settings.get("keyword_routing_enabled", defaults.keyword_routing_enabled)),
    )


class SourceMap:
    """Tiny persistent map: Cyrene source id + hash -> EverOS record id."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data: dict[str, Any] = {"docs": {}, "events": {}}
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, ValueError):
                pass

    def reload(self) -> None:
        self.data = {"docs": {}, "events": {}}
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, ValueError):
                pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    def find_doc(self, kind: str, sha: str) -> dict[str, Any] | None:
        for rec in self.data.get("docs", {}).values():
            if rec.get("kind") == kind and rec.get("sha256") == sha:
                return rec
        return None

    def put_doc(self, key: str, rec: dict[str, Any]) -> None:
        self.data.setdefault("docs", {})[key] = rec
        self._save()

    def find_event(self, key: str, event_hash: str) -> dict[str, Any] | None:
        rec = self.data.get("events", {}).get(key)
        if rec and rec.get("event_hash") == event_hash:
            return rec
        return None

    def put_event(self, key: str, rec: dict[str, Any]) -> None:
        self.data.setdefault("events", {})[key] = rec
        self._save()


def _keyword_route(query: str) -> str:
    """Experimental full-text keyword routing (opt-in via config flag).

    Technical/material words (示例案例/示例经历/照片/重复/去重/sha256/像素指纹)
    are removed from the experience keyword set (R1 rework / Issue #16): they
    fire on ordinary technical task briefs such as 「检查项目中重复的依赖，并
    计算安装包 SHA256」 and must never pull in experience retrieval.
    """
    q = query or ""
    if re.search(r"(原题|要求|通知|模拟考试|00_要求|oral\s*report|展示要求|课程要求)", q, re.I):
        return "course_requirement"
    if re.search(r"(现在做到哪|现在进度|当前进度|进展|做到哪|还差什么|还剩什么)", q):
        return "current_progress"
    if re.search(r"(历史|旧统计|过去|以前|上次.*统计|旧表|旧状态)", q):
        return "historical_stats"
    return "none"


# Explicit experience-recall intent only (R1 rework: bare technical/material
# words such as 重复/去重/sha256/像素指纹/照片 no longer count; they fire on
# ordinary technical briefs and must never trigger experience retrieval).
# 示例案例/示例经历 still count when the message is phrased as a recall
# question (示例案例怎么处理的？), not as a bare material reference.
_EXPLICIT_EXPERIENCE_RE = re.compile(
    r"((上次|上个|前阵子|之前|从前|曾经).{0,12}(情况|例子|案例|经历|事|类似|碰过|遇到|处理|发生|做过|见过)"
    r"|(以后|后来|之后).{0,8}(怎么|如何|结果|怎样|咋样)"
    r"|(回忆|想起).{0,6}(一下|起)?.{0,10}(那|类似|之前|上次|示例)"
    r"|(经历|往事|那次).{0,8}(怎么|如何|怎样|还记得|记得)"
    r"|示例(案例|经历)(怎么|如何|咋样|怎样|后来|还记得)"
    r")"
)

# Explicit "do not retrieve" requests.  These must never be pulled back into
# natural-experience fallback or any other retrieval route.
_SKIP_RETRIEVAL_RE = re.compile(
    r"(不用|不要|无需|不需要|别)(查|检索|搜索|回忆|翻|找).{0,8}(记忆|经历|资料|知识库|课程|任务库|历史)"
)

# Material/task-bound messages: a task brief, an explicit skip, a code block,
# or quoted reference material.  These must skip the experience fallback even
# when natural_experience_fallback is on (R1 rework / Issue #16).  This is a
# content-structure check, not a message-length heuristic.
_CODE_BLOCK_RE = re.compile(r"(```|~~~|`[^`\n]+`|(?:^|\n)\s{4}\S)")
_QUOTED_MATERIAL_RE = re.compile(r"[「」『』“”\"]")
_TASK_MATERIAL_RE = re.compile(
    r"(任务书|需求文档|验收要求|提交评审|附件|引用(原文|材料|如下|一段)|按如下要求|"
    r"要求如下|资料如下|原文如下|请基于这段|不要检索|不用检索|无需检索)"
)

# Technical task briefs (e.g. 「检查项目中重复的依赖，并计算安装包 SHA256」) are
# material, not experience recall.  The word list lives here; it never feeds
# the retrieval routes above.
_TECH_MATERIAL_RE = re.compile(
    r"(sha\s*-?\s*256|sha1|md5|哈希|hash|像素指纹|去重|重复(的)?(依赖|文件|图片|数据|记录|包)|"
    r"(依赖|文件|图片|数据|记录|包).{0,4}重复|查重|指纹|校验和|checksum|"
    r"(照片|图片|相册).{0,12}(重复|去重|查重|指纹|哈希)|"
    r"(重复|去重|查重).{0,12}(照片|图片|相册)|"
    r"代码|脚本|配置|模块|函数|接口|依赖|安装包|日志|数据库|仓库|报错|编译|构建|commit|git|"
    r"(检查|扫描|核对|统计|清理|计算).{0,12}(依赖|脚本|配置|文件|代码|目录|日志|数据库))"
)

# Bare technical/material tokens must not pull an otherwise unclassified
# message into natural-experience fallback.  Kept separate from the stronger
# material regex so an explicit natural recall sentence (e.g. 「示例案例怎么
# 处理的？」) can still be recognized as experience intent.
_BARE_TECH_WORD_RE = re.compile(
    r"(照片|图片|去重|重复|sha\s*-?\s*256|sha1|md5|像素指纹|示例案例|示例经历|校验和|checksum)",
    re.I,
)

# Directive/instruction messages (「帮我把这段说明整理成三条要点」): the user is
# asking for work to be done on supplied material, not recalling a shared
# experience.  These also skip the natural-experience fallback (R1 rework).
_DIRECTIVE_RE = re.compile(
    r"((帮我|请|麻烦|能不能|可否|可以|你来|先|再).{0,8}"
    r"(整理|列出|列举|写出|写一个|生成|总结|归纳|翻译|改写|重写|排版|格式化|"
    r"检查|计算|统计|分析|排查|配置|部署|构建|修复|优化|对比|汇总|提炼|缩写|扩写)"
    r"|把.{1,20}(整理|列|写|改|译|排版|格式化|归纳|总结|成|为|出来|好|掉)"
    r"|(整理|列出|总结|归纳|翻译|检查|计算|统计|分析|排查|配置|部署|构建|修复).{0,10}(一下|出来|好|成))"
)


def _is_instruction_message(query: str) -> bool:
    """True for directive/instruction messages that are not experience recall."""
    return bool(_DIRECTIVE_RE.search(query or ""))


# Course queries (「课程甲的要求是什么？」): a course question must be answered
# through the course-binding gate, never through experience fallback.  When no
# explicit binding is present the gate refuses; it must not be pulled back into
# experience retrieval (R1 rework / Issue #16).
_COURSE_QUERY_RE = re.compile(
    r"(课程|课程要求|课程资料|课程作业|课程安排|syllabus|course)"
)


def _is_course_query(query: str) -> bool:
    return bool(_COURSE_QUERY_RE.search(query or ""))


def classify_query(query: str, *, keyword_routing: bool = False) -> str:
    """Route a query for the read-only adapter.

    With keyword_routing=False (the default) only two things fire:
    - ambiguous_update: an explicit task/course/progress write whose target is
      unclear; the real write entry must confirm before writing.
    - experience: an explicit experience-recall intent (natural language about
      a past similar situation).
    Everything else stays "none", so ordinary task briefs that merely mention
    要求/修改/任务 no longer pull in course material or get intercepted
    (Issue #16).  Technical words (重复/去重/sha256/照片/像素指纹/示例案例/
    示例经历) never route to experience any more, even with keyword_routing
    enabled.  keyword_routing=True restores the other experimental full-text
    keyword routes for isolated drills.
    """
    q = (query or "").strip()
    if not q:
        return "none"
    if (
        re.search(r"(更新|改|写|修改).*(课程|任务|进度)", q)
        or re.search(r"(课程|任务|进度).*(更新|改|写|修改)", q)
    ) and not re.search(r"(现在|当前|做到哪|多少|是什么|哪些|原题|要求)", q):
        return "ambiguous_update"
    if _EXPLICIT_EXPERIENCE_RE.search(q):
        # Explicit experience intent outranks the experimental keyword routes.
        return "experience"
    if keyword_routing:
        return _keyword_route(q)
    return "none"


def _explicit_skip_retrieval(query: str) -> bool:
    return bool(_SKIP_RETRIEVAL_RE.search(query or ""))


def _is_material_message(query: str) -> bool:
    """True for task briefs / explicit skips / code blocks / quoted material.

    Such messages must never be pulled into the natural-experience fallback,
    regardless of message length (R1 rework / Issue #16).
    """
    q = query or ""
    return bool(
        _CODE_BLOCK_RE.search(q)
        or _QUOTED_MATERIAL_RE.search(q)
        or _TASK_MATERIAL_RE.search(q)
        or _TECH_MATERIAL_RE.search(q)
        or _BARE_TECH_WORD_RE.search(q)
        or _explicit_skip_retrieval(q)
    )


class EverOSClient:
    def __init__(self, base_url: str, timeout: int = 90):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                multipart: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        headers: dict[str, str] = {}
        data: bytes | None = None
        if multipart is not None:
            boundary = "----cyrene" + uuid.uuid4().hex
            parts: list[bytes] = []
            for name, value in multipart.items():
                if name == "file":
                    filename, raw, ctype = value
                    parts.append(
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
                        f"Content-Type: {ctype}\r\n\r\n".encode("utf-8") + raw + b"\r\n"
                    )
                else:
                    parts.append(
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
                    )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            data = b"".join(parts)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:500]
            return exc.code, {"http_error": exc.code, "body": body}
        except Exception as exc:  # timeout/connection error: caller reconciles on retry
            return -1, {"error": repr(exc)}


class EverOSAdapter:
    def __init__(self, config: AdapterConfig | None = None, source_map: SourceMap | None = None):
        self.config = config or AdapterConfig.from_env()
        self.client = EverOSClient(self.config.base_url, timeout=self.query_timeout_seconds)
        self.source_map = source_map or SourceMap(self.config.source_map_path)
        self.metrics: dict[str, int] = {"everos_calls": 0, "everos_writes": 0, "model_calls": 0}

    @property
    def query_timeout_seconds(self) -> float:
        return max(0.05, float(self.config.query_timeout_seconds))

    # ---------- feature flag ----------
    def _bound_routes(self, session: str) -> tuple[str, ...] | None:
        if not self.config.session_routes:
            return None
        bound = self.config.session_routes.get(session)
        if bound is None:
            return ()
        if isinstance(bound, str):
            return (bound,)
        return tuple(bound)

    def should_handle(self, session: str) -> bool:
        if not self.config.enabled or not session:
            return False
        if self.config.session_routes:
            # Explicit exact-session bindings supersede prefix allowlists.
            return bool(self._bound_routes(session))
        return any(session.startswith(p) for p in self.config.allowed_prefixes if p)

    def _request(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        self.metrics["everos_calls"] += 1
        return self.client.request(*args, **kwargs)

    # ---------- source map / dedupe ----------
    def _store_doc(self, rec: dict[str, Any]) -> None:
        docs = self.source_map.data.setdefault("docs", {})
        for key, old in list(docs.items()):
            if (old.get("kind") == rec.get("kind")
                    and old.get("project_id") == rec.get("project_id")
                    and old.get("cyrene_source_id") == rec.get("cyrene_source_id")):
                docs.pop(key, None)
        key = f"{rec.get('kind')}:{rec.get('project_id')}:{rec.get('cyrene_source_id')}"
        self.source_map.put_doc(key, rec)

    def _doc_exists(self, doc_id: str, project_id: str) -> bool:
        q = urllib.parse.urlencode({"app_id": self.config.app_id, "project_id": project_id})
        last = -1
        for attempt in range(12):
            last, _ = self._request("GET", f"/api/v2/knowledge/documents/{doc_id}?{q}")
            if last == 200:
                return True
            if last in (404, 410) and attempt >= 11:
                return False
            time.sleep(0.5)
        return False

    def _list_documents(self, project_id: str) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"app_id": self.config.app_id, "project_id": project_id,
                                    "page": 1, "page_size": 50})
        status, resp = self._request("GET", f"/api/v2/knowledge/documents?{q}")
        if status != 200:
            return []
        data = resp.get("data", {})
        return data.get("items", data.get("documents", [])) or []

    def ensure_document(self, kind: str, source_id: str, path: str | Path,
                        title: str, source_type: str) -> dict[str, Any]:
        self.source_map.reload()
        p = Path(path)
        raw = p.read_bytes()
        digest = sha256_bytes(raw)
        project = self.config.project_scopes[source_type]
        existing = self.source_map.find_doc(kind, digest)
        if existing and existing.get("everos_id"):
            if self._doc_exists(existing["everos_id"], existing["project_id"]):
                return {"action": "reused", "doc_id": existing["everos_id"],
                        "project_id": existing["project_id"], "sha256": digest, "writes": 0}
            # Stale mapping: try to relocate the document in its project before
            # ever re-uploading; never blindly return reused for a missing ID.
            docs = self._list_documents(existing["project_id"])
            match = next((d for d in docs if d.get("doc_id") and (
                d.get("title") == existing.get("title") or d.get("source_name") == p.name)), None)
            if match:
                old_id = existing["everos_id"]
                existing["everos_id"] = match["doc_id"]
                existing["state"] = "relocated"
                existing["updated_at"] = int(time.time())
                self._store_doc(existing)
                return {"action": "relocated", "doc_id": match["doc_id"],
                        "replaced_stale_id": old_id, "project_id": existing["project_id"],
                        "sha256": digest, "writes": 0}
            if not self.config.writes_enabled:
                return {"action": "stale_needs_reimport", "stale_doc_id": existing["everos_id"],
                        "sha256": digest, "writes": 0}
        elif not self.config.writes_enabled:
            return {"action": "skipped", "reason": "writes_disabled", "sha256": digest, "writes": 0}
        if not self.config.writes_enabled:
            return {"action": "skipped", "reason": "writes_disabled", "sha256": digest, "writes": 0}
        status, resp = self._request("POST", "/api/v2/knowledge/documents", multipart={
            "title": title, "source_type": source_type,
            "app_id": self.config.app_id, "project_id": project,
            "file": (p.name, raw, "text/plain"),
        })
        if status not in (200, 201):
            return {"action": "error", "status": status, "response": resp, "writes": 0}
        doc_id = resp.get("data", {}).get("doc_id")
        rec = {
            "kind": kind, "cyrene_source_id": source_id, "sha256": digest,
            "everos_id": doc_id, "project_id": project, "source_type": source_type,
            "title": title, "version": "sha256:" + digest[:16], "state": "active",
            "updated_at": int(time.time()),
        }
        self._store_doc(rec)
        self.metrics["everos_writes"] += 1
        action = "reuploaded" if existing else "uploaded"
        return {"action": action, "doc_id": doc_id, "project_id": project, "sha256": digest, "writes": 1}

    def get_episodes(self, project_id: str) -> list[dict[str, Any]]:
        status, resp = self._request("POST", "/api/v2/memory/get", {
            "user_id": self.config.user_id,
            "app_id": self.config.app_id,
            "project_id": project_id,
            "memory_type": "episode",
            "page": 1,
            "page_size": 100,
            "sort_by": "timestamp",
            "sort_order": "desc",
        })
        if status != 200:
            return []
        return resp.get("data", {}).get("episodes", []) or []

    @staticmethod
    def _episode_text(ep: dict[str, Any]) -> str:
        return (ep.get("episode") or ep.get("summary") or "").strip()

    def ensure_experience(self, event_key: str, source_ids: list[Any], session_id: str,
                          project_id: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
        canonical = [{"role": m.get("role"), "content": m.get("content")} for m in messages]
        event_hash = canonical_hash(canonical)
        existing = self.source_map.find_event(event_key, event_hash)
        if existing and existing.get("everos_episode_id"):
            episodes = self.get_episodes(project_id)
            found = next((e for e in episodes if e.get("id") == existing["everos_episode_id"]), None)
            if found is not None:
                return {"action": "reused", "episode_id": found.get("id"), "writes": 0,
                        "empty_episode_count": sum(1 for e in episodes if not self._episode_text(e))}
        # Reconcile by session before any write. This is the timeout-retry guard:
        # if a previous interrupted attempt already created a row, even an empty one,
        # never append another episode for the same event.
        episodes = self.get_episodes(project_id)
        same_session = [e for e in episodes if e.get("session_id") == session_id]
        non_empty = [e for e in same_session if self._episode_text(e)]
        if non_empty:
            picked = non_empty[0]
            rec = {
                "event_key": event_key,
                "cyrene_source_ids": source_ids,
                "event_hash": event_hash,
                "everos_session_id": session_id,
                "everos_episode_id": picked.get("id"),
                "project_id": project_id,
                "state": "reconciled_existing",
                "updated_at": int(time.time()),
            }
            self.source_map.put_event(event_key, rec)
            return {"action": "reconciled_existing", "episode_id": picked.get("id"), "writes": 0,
                    "empty_episode_count": sum(1 for e in episodes if not self._episode_text(e))}
        if same_session:
            # Only empty/incomplete rows exist. Do not make it worse by writing again.
            rec = {
                "event_key": event_key,
                "cyrene_source_ids": source_ids,
                "event_hash": event_hash,
                "everos_session_id": session_id,
                "everos_episode_id": same_session[0].get("id"),
                "project_id": project_id,
                "state": "existing_empty_only",
                "updated_at": int(time.time()),
            }
            self.source_map.put_event(event_key, rec)
            return {"action": "blocked_existing_empty", "episode_id": same_session[0].get("id"),
                    "writes": 0, "empty_episode_count": len(same_session)}
        if not self.config.writes_enabled:
            return {"action": "skipped", "reason": "writes_disabled", "writes": 0}
        status, resp = self._request("POST", "/api/v2/memory/add", {
            "session_id": session_id,
            "app_id": self.config.app_id,
            "project_id": project_id,
            "messages": messages,
            "async_mode": False,
        })
        if status != 200:
            return {"action": "add_error", "status": status, "response": resp, "writes": 0}
        self.metrics["everos_writes"] += 1
        status_f, resp_f = self._request("POST", "/api/v2/memory/flush", {
            "session_id": session_id,
            "app_id": self.config.app_id,
            "project_id": project_id,
        })
        if status_f != 200:
            # Unknown whether extraction completed; next call reconciles by session.
            return {"action": "flush_error", "status": status_f, "response": resp_f, "writes": 1}
        episodes = self.get_episodes(project_id)
        same_session = [e for e in episodes if e.get("session_id") == session_id]
        non_empty = [e for e in same_session if self._episode_text(e)]
        picked = non_empty[0] if non_empty else None
        rec = {
            "event_key": event_key,
            "cyrene_source_ids": source_ids,
            "event_hash": event_hash,
            "everos_session_id": session_id,
            "everos_episode_id": picked.get("id") if picked else None,
            "project_id": project_id,
            "state": "extracted" if picked else resp_f.get("data", {}).get("status", "unknown"),
            "updated_at": int(time.time()),
        }
        self.source_map.put_event(event_key, rec)
        return {"action": "written" if picked else "flush_" + str(resp_f.get("data", {}).get("status")),
                "episode_id": picked.get("id") if picked else None, "writes": 1,
                "empty_episode_count": sum(1 for e in same_session if not self._episode_text(e))}

    # ---------- routing / retrieval ----------
    def _task_context(self) -> tuple[str, list[str], dict[str, Any]]:
        uri = f"file:{self.config.cyrene_db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id,title,status,summary,updated_at FROM tasks WHERE id=? AND user_id=?",
                (self.config.task_id, self.config.user_id),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return "", [], {"task_id": self.config.task_id, "found": False}
        text = (f"当前任务库（权威，id={row['id']}）\n标题：{row['title']}\n状态：{row['status']}\n"
                f"摘要：{row['summary']}")
        return text, [f"cyrene://tasks/{row['id']}"], {"task_id": row["id"], "source": "cyrene_tasks"}

    def _match_course_alias(self, query: str) -> list[tuple[str, dict[str, Any]]]:
        """All explicitly bound course aliases appearing in the query."""
        matches = [
            (name, dict(alias))
            for name, alias in (self.config.course_aliases or {}).items()
            if name and name in query
        ]
        return matches

    def _knowledge_context(self, source_type: str, query: str,
                           project_override: str | None = None) -> tuple[str, list[str], dict[str, Any]]:
        project = project_override or self.config.project_scopes[source_type]
        status, resp = self._request("POST", "/api/v2/knowledge/search", {
            "query": query, "method": "hybrid", "top_k": 5,
            "include_content": True, "app_id": self.config.app_id, "project_id": project,
        })
        hits = resp.get("data", {}).get("hits", []) if status == 200 else []
        lines: list[str] = []
        refs: list[str] = []
        for hit in hits:
            doc = hit.get("document") or {}
            doc_id = doc.get("doc_id") or ""
            topic_id = hit.get("topic_id") or ""
            title = doc.get("title") or hit.get("topic_name") or "未命名文档"
            content = (hit.get("content") or "").strip()
            if not content:
                continue
            lines.append(f"[{title} / {hit.get('topic_name', '')}]\n{content}")
            refs.append(f"everos://knowledge/{doc_id}/{topic_id}")
        return "\n\n".join(lines), refs, {"project_id": project, "status": status,
                                          "hit_count": len(hits), "hits": refs,
                                          "query_scope": "knowledge:" + source_type}

    def _experience_context(self, query: str) -> tuple[str, list[str], dict[str, Any]]:
        project = self.config.experience_project
        status, resp = self._request("POST", "/api/v2/memory/search", {
            "user_id": self.config.user_id, "app_id": self.config.app_id,
            "project_id": project, "query": query, "method": "hybrid", "top_k": 5,
        })
        episodes = resp.get("data", {}).get("episodes", []) if status == 200 else []
        if not episodes:
            return "", [], {"project_id": project, "status": status, "hit_count": 0}
        ep = episodes[0]
        text_parts = [f"everos episode {ep.get('id')}（原文回查）\n{(ep.get('episode') or '').strip()}"]
        refs = [f"everos://episode/{ep.get('id')}"]
        facts = ep.get("atomic_facts") or []
        if facts:
            fact_lines = [f"- {f.get('content')}" for f in facts[:8] if f.get("content")]
            if fact_lines:
                text_parts.append("原子事实：\n" + "\n".join(fact_lines))
                refs.extend(f"everos://atomic_fact/{f.get('id')}" for f in facts[:8])
        return "\n\n".join(text_parts), refs, {"project_id": project, "status": status,
                                                "hit_count": len(episodes),
                                                "query_scope": "memory:shared-experience"}

    def _trace(self, session: str, query: str, result: dict[str, Any]) -> None:
        if not self.config.trace_path:
            return
        try:
            path = Path(self.config.trace_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            rec = {"ts": int(time.time()), "session": session, "query": query,
                   "route": result.get("route"), "enabled": result.get("enabled"),
                   "sources": result.get("sources", []),
                   "everos_calls": result.get("everos_calls", 0),
                   "injection_chars": result.get("injection_chars", 0),
                   "writes": result.get("writes", 0),
                   "course_id": (result.get("meta") or {}).get("course_id"),
                   "clarify": result.get("clarify"), "fallback": result.get("fallback", "")}
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def answer_context(self, session: str, query: str) -> dict[str, Any]:
        if not self.should_handle(session):
            return {"enabled": False, "route": "disabled", "context": "", "sources": [],
                    "everos_calls": 0, "injection_chars": 0, "writes": 0}
        skip_retrieval = _explicit_skip_retrieval(query)
        if skip_retrieval:
            # 明确跳过检索：不查经历、不查知识库、不捞回 fallback，原样放行。
            out = {"enabled": False, "route": "skipped", "reason": "explicit_skip_retrieval",
                   "context": "", "sources": [],
                   "everos_calls": 0, "injection_chars": 0, "writes": 0}
            self._trace(session, query, out)
            return out
        route = classify_query(
            query, keyword_routing=bool(self.config.keyword_routing_enabled)
        )
        # 明确任务书/代码/技术材料/指令不因回忆措辞进入经历检索（即使命中
        # 了较宽泛的「之前…处理」句式，也只按材料放行）。
        if route == "experience" and (
            _CODE_BLOCK_RE.search(query or "")
            or _QUOTED_MATERIAL_RE.search(query or "")
            or _TASK_MATERIAL_RE.search(query or "")
            or _TECH_MATERIAL_RE.search(query or "")
            or _is_instruction_message(query)
        ):
            route = "none"
        # When explicit course bindings are configured, a course question is
        # answered through the course-binding gate only (route
        # course_requirement above, or refusal); it must never be pulled into
        # experience fallback.  Unbound course messages stay at route "none"
        # instead of retrieving experiences.  With no bindings configured the
        # gate does not apply (R1 rework / Issue #16).
        course_intent = bool(
            self.config.course_aliases
            and _COURSE_QUERY_RE.search(query or "")
        )
        if (
            route == "none"
            and self.config.natural_experience_fallback
            and not _is_material_message(query)
            and not _is_instruction_message(query)
            and not course_intent
        ):
            # Trial of natural experience recall is limited to the experience
            # route.  Explicit skip requests and material messages (task
            # briefs, code blocks, quoted reference material) must never be
            # pulled back in — decided by content structure, not by length
            # (R1 rework / Issue #16).
            route = "experience"
        bound_routes = self._bound_routes(session)
        if bound_routes is not None and route not in bound_routes:
            out = {"enabled": False, "route": "disabled", "reason": "route_not_allowed",
                   "requested_route": route, "context": "", "sources": [],
                   "everos_calls": 0, "injection_chars": 0, "writes": 0}
            self._trace(session, query, out)
            return out
        before = self.metrics["everos_calls"]
        before_writes = self.metrics["everos_writes"]
        meta: dict[str, Any] = {"source": "none"}
        context = ""
        sources: list[str] = []
        if route == "ambiguous_update":
            # Read-only adapter: never block or terminate the conversation and
            # never guess a write target.  Ambiguous task writes must be
            # confirmed by the real write entry (cyrene_update_task) before any
            # DB write; this path only offers optional read context.  No fixed
            # task ids are queried any more (Issue #16).
            meta = {"source": "ambiguous_update_gate", "writes": 0}
            out = {"enabled": True, "route": route, "context": "", "sources": [],
                   "meta": meta, "clarify_ignored": True,
                   "everos_calls": 0, "injection_chars": 0,
                   "writes": self.metrics["everos_writes"] - before_writes}
            self._trace(session, query, out)
            return out
        fallback = False
        if route == "current_progress":
            context, sources, meta = self._task_context()
            meta["source"] = "cyrene_tasks"
        elif route == "historical_stats":
            context, sources, meta = self._knowledge_context("historical_stats", query)
            meta["source"] = "everos_knowledge:historical_stats"
            fallback = meta.get("status") in (-1, 500, 502, 503, 504)
        elif route == "course_requirement":
            aliases = self._match_course_alias(query)
            if len(aliases) != 1:
                # 课程检索需要明确的课程绑定且唯一对象：没有命中别名（0 个，
                # 含「要求」等关键词但无课程绑定的普通消息）或命中多个课程时，
                # 绝不按默认项目猜测检索（Issue #16）。
                meta = {
                    "source": "course_gate",
                    "reason": "course_binding_missing" if not aliases else "course_binding_ambiguous",
                    "matched_courses": [name for name, _ in aliases],
                    "writes": 0,
                }
                out = {"enabled": False, "route": "course_binding_required",
                       "reason": meta["reason"], "context": "", "sources": [],
                       "meta": meta,
                       "everos_calls": self.metrics["everos_calls"] - before,
                       "injection_chars": 0,
                       "writes": self.metrics["everos_writes"] - before_writes}
                self._trace(session, query, out)
                return out
            name, info = aliases[0]
            project = str(info.get("project_id") or "").strip()
            req_path = str(info.get("requirement_path") or "").strip()
            if not project or not req_path:
                # R1 rework: a course binding must carry BOTH project_id and
                # requirement_path.  A partial binding refuses retrieval with
                # an explicit reason and never silently falls back to the
                # default project or default file — zero API calls, zero file
                # reads (Issue #16).
                missing = [
                    field for field, value in
                    (("project_id", project), ("requirement_path", req_path))
                    if not value
                ]
                meta = {
                    "source": "course_gate",
                    "reason": "course_binding_incomplete",
                    "missing_fields": missing,
                    "alias": name,
                    "writes": 0,
                }
                out = {"enabled": False, "route": "course_binding_required",
                       "reason": "course_binding_incomplete",
                       "missing_fields": missing,
                       "context": "", "sources": [], "meta": meta,
                       "everos_calls": self.metrics["everos_calls"] - before,
                       "injection_chars": 0,
                       "writes": self.metrics["everos_writes"] - before_writes}
                self._trace(session, query, out)
                return out
            context, sources, meta = self._knowledge_context("course_requirement", query, project_override=project)
            meta["source"] = "everos_knowledge:course_requirement"
            course_id = info.get("course_id", "")
            # req_path is already validated above; never fall back to the
            # config default requirement file (R1 rework / Issue #16).
            p = Path(req_path)
            if p.is_file():
                raw = p.read_text(encoding="utf-8")[:4500]
                header = (f"课程定位：{name} → course_id={course_id}；以下资料只来自该课程的 00_要求 原文。"
                          "文件没有写到的课程名或具体要求，按未知处理，回答目前无法确认。")
                context = header + "\n\n文件原文（00_要求）：\n" + raw + (
                    "\n\nEverOS 主题命中：\n" + context if context else "")
                sources = [f"cyrene://course/{course_id}/00_要求"] + sources
                meta["course_id"] = course_id
                meta["alias"] = name
                fallback = False
            fallback = fallback or meta.get("status") in (-1, 500, 502, 503, 504)
        elif route == "experience":
            context, sources, meta = self._experience_context(query)
            meta["source"] = "everos_memory:shared-experience"
            fallback = meta.get("status") in (-1, 500, 502, 503, 504)
        if fallback:
            out = {"enabled": False, "route": "fallback_everos_unavailable", "context": "",
                   "sources": [], "meta": meta, "fallback": "everos_unavailable",
                   "everos_calls": self.metrics["everos_calls"] - before,
                   "injection_chars": 0,
                   "writes": self.metrics["everos_writes"] - before_writes}
            self._trace(session, query, out)
            return out
        out = {
            "enabled": True, "route": route, "context": context, "sources": sources,
            "meta": meta, "everos_calls": self.metrics["everos_calls"] - before,
            "injection_chars": len(context),
            "writes": self.metrics["everos_writes"] - before_writes,
        }
        self._trace(session, query, out)
        return out

    # ---------- helper used by A/B and tests ----------
    def route_summary(self, session: str, query: str) -> dict[str, Any]:
        run = self.answer_context(session, query)
        return {"session": session, "query": query, "route": run["route"],
                "sources": run["sources"], "everos_calls": run["everos_calls"],
                "injection_chars": run["injection_chars"], "writes": run["writes"]}
