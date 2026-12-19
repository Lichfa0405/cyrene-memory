"""承诺录入入口：把 AstrBot 消息入口接到 Core 的 :class:`CommitmentIntake`。

本模块只做三件事，全部走 Core 已有的公开 API，不复制业务规则：

1. :meth:`CommitmentEntry.record` —— 把一句用户输入记成事件，并据此推一条
   **待确认**候选（候选只存在进程内，不落库）；
2. :meth:`CommitmentEntry.confirm` —— 显式确认一条候选，确认后才写承诺；
3. :meth:`CommitmentEntry.find` —— 按主体找回已确认的承诺。

身份一律取自 AstrBot 事件对象，并且必须命中 ``core_shadow_subject_map`` 里
授权过的 ``{namespace: {actor: subject}}``。未授权的身份既不能登记，也不能
确认，更不能查到别人的承诺。

确认入口额外守住一条：**候选属于谁，只有谁能确认**。候选归属在登记时记在
本进程内，确认时按调用者自己的 subject 比对，不依赖调用方传来的任何字符串。
"""

from __future__ import annotations

import hashlib
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

try:
    from astrbot.api import logger
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    try:
        from .standalone_host import logger
    except ImportError:
        from standalone_host import logger
_DEFAULT_LOGGER = logger

__all__ = ["CommitmentEntry", "CommitmentEntryError", "CandidateTicket"]


class CommitmentEntryError(RuntimeError):
    """入口层可预期的失败：未授权身份、未知候选、越权确认、Core 不可用。"""


@dataclass(frozen=True, slots=True)
class CandidateTicket:
    """一条待确认候选在插件侧的凭据。"""

    candidate_id: str
    subject_id: str
    text: str


class CommitmentEntry:
    """把 Core 的承诺用例包成插件可调用的入口。"""

    def __init__(
        self,
        db_path: str,
        subject_map: Mapping[str, Mapping[str, str]] | None,
        *,
        logger: Any = None,
        limit: int = 10,
    ) -> None:
        self._db_path = db_path
        self._subject_map = subject_map or {}
        self._logger = logger or _DEFAULT_LOGGER
        self._limit = limit
        self._lock = threading.RLock()
        self._runtime: Any = None
        self._intake: Any = None
        # candidate_id -> subject_id，只在本进程内存在；重启后候选本就作废。
        self._candidates: dict[str, str] = {}

    # --- 构装 -------------------------------------------------------------

    def _ensure_runtime(self) -> Any:
        with self._lock:
            if self._intake is not None:
                return self._intake
            if not self._db_path or not os.path.isfile(self._db_path):
                raise CommitmentEntryError("core db missing")
            try:
                from cyrene_mind.application.commitment import CommitmentIntake
                from cyrene_mind.runtime import build_runtime, legacy_pipeline
            except Exception as exc:  # pragma: no cover - 宿主未装 Core
                raise CommitmentEntryError(f"cyrene_mind unavailable: {exc}") from exc
            runtime = build_runtime(self._db_path, legacy_pipeline())
            intake = CommitmentIntake(runtime.service, runtime.store)
            self._runtime = runtime
            self._intake = intake
            self._logger.info("[Cyrene Memory] 承诺入口就绪 db=%s", os.path.basename(self._db_path))
            return intake

    def close(self) -> None:
        with self._lock:
            runtime, self._runtime, self._intake = self._runtime, None, None
            self._candidates.clear()
        if runtime is not None:
            try:
                runtime.close()
            except Exception:  # pragma: no cover - 关闭失败不阻塞
                self._logger.warning("[Cyrene Memory] 关闭承诺 Runtime 失败", exc_info=True)

    # --- 身份 -------------------------------------------------------------

    def resolve_subject(self, namespace: str, actor: str) -> str | None:
        """按授权映射把 ``(命名空间, 说话人)`` 解析成 Core 主体。"""

        if not namespace or not actor:
            return None
        actors = self._subject_map.get(namespace)
        if not actors:
            return None
        subject = actors.get(actor)
        if not subject:
            return None
        return subject

    # --- 三步入口 ---------------------------------------------------------

    def record(
        self,
        *,
        subject_id: str,
        participant_id: str,
        session_id: str,
        message_id: str,
        text: str,
        occurred_at: datetime,
        namespace_id: str | None = None,
    ) -> CandidateTicket:
        intake = self._ensure_runtime()
        event = intake.record_input(
            subject_id=subject_id,
            participant_id=participant_id,
            session_id=session_id,
            message_id=message_id,
            text=text,
            occurred_at=occurred_at,
            idempotency_key=message_id,
        )
        candidate = intake.propose(event.event_id)
        with self._lock:
            # 候选归属记成 (主体, 平台, 账号)：同平台同账号换会话可确认；
            # 换账号或换平台都不行——不同平台的数字 ID 可能撞号。
            self._candidates[candidate.candidate_id] = (
                candidate.subject_id,
                str(namespace_id or ""),
                str(participant_id),
            )
        return CandidateTicket(
            candidate_id=candidate.candidate_id,
            subject_id=candidate.subject_id,
            text=candidate.text,
        )

    def confirm(
        self,
        *,
        subject_id: str,
        candidate_id: str,
        participant_id: str | None = None,
        namespace_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            owner = self._candidates.get(candidate_id)
        if owner is None:
            raise CommitmentEntryError("未知候选：可能已重启，请重新登记")
        owner_subject, owner_namespace, owner_participant = owner
        if owner_subject != subject_id:
            raise CommitmentEntryError("候选不属于当前身份，拒绝确认")
        if participant_id is not None and owner_participant != str(participant_id):
            raise CommitmentEntryError("候选由其他账号登记，拒绝代确认")
        if namespace_id is not None and owner_namespace != str(namespace_id):
            raise CommitmentEntryError("候选在其他平台登记，拒绝跨平台代确认")
        intake = self._ensure_runtime()
        confirmed = intake.confirm(candidate_id)
        with self._lock:
            self._candidates.pop(candidate_id, None)
        record = getattr(confirmed, "record", None)
        return {
            "commitment_id": getattr(record, "record_id", None) or confirmed.candidate_id,
            "text": getattr(record, "content", "") or "",
            "already_confirmed": bool(getattr(confirmed, "already_confirmed", False)),
        }

    def find(
        self, *, subject_id: str, query: str, limit: int | None = None
    ) -> list[dict[str, Any]]:
        intake = self._ensure_runtime()
        hits = intake.find_commitments(
            subject_id, query, limit=self._limit if limit is None else limit
        )
        out: list[dict[str, Any]] = []
        for hit in hits:
            memory = getattr(hit, "memory", None)
            refs: list[dict[str, str]] = []
            seen: set[tuple[str, str]] = set()
            for ref in getattr(hit, "source_refs", ()) or getattr(memory, "source_refs", ()) or ():
                item = (
                    str(getattr(ref, "message_id", "")),
                    str(getattr(ref, "session_id", "")),
                )
                if item in seen:
                    continue
                seen.add(item)
                refs.append({"message_id": item[0], "session_id": item[1]})
            out.append(
                {
                    "text": getattr(memory, "content", "") or "",
                    "source_refs": refs,
                }
            )
        return out


def message_id_for(session_id: str, timestamp: float, text: str) -> str:
    """生成稳定且不含原话的消息标识：同一会话同秒同句视为同一条投递。"""

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"{session_id}:{int(timestamp)}:{digest}"


def occurred_at_for(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc)
