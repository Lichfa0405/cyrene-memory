"""授权私聊的 Core 回忆回复接线（Stage 3 pilot）。

定位
----
这是回复接线，不是影子对照。开关默认关闭；开启后只有**唯一一条**已明确授权
的私聊入口会改用 Core 策略，其余事件——群聊、未知身份、缺映射、多入口、
构件或策略不可用——全部原样走老回复链路。

策略契约
--------
插件不直接依赖 Core 私有仓库。Core 适配器（或测试里的合成对象）只需提供
一个策略对象，字段如下（``Mapping`` 或同名属性均可）::

    {
      "decision": "answer" | "partial" | "clarify" | "blank",
      "evidence": [
        {"evidence_id": "ev-1", "text": "证据正文", "source_ref": "core:mem:1"},
      ],
      "missing": [
        {"slot": "时间", "options": ["周三", "周四"]},
      ],
      "render": {"clarify": "请确认……", "blank": "我暂时没有相关记忆。"},
    }

* ``answer`` / ``partial``：只用 ``evidence`` 里选定的证据回答，并保留
  ``source_ref`` 可回查引用；``partial`` 额外携带缺项与选项。
* ``clarify`` / ``blank``：直接采用 ``render`` 的澄清 / 留白文案，不再扩展。

安全默认
--------
门禁与影子共用 :func:`core_shadow.precheck_reason`；另外要求授权映射里
**恰好只有一个** ``(命名空间, 发送者)`` 入口。任何策略异常都只记账并回退，
不改变原回复链路。日志只记固定原因、计数与不可逆短摘要。

文件不读写真实日志、账号、配置或数据库；合成策略对象即可独立测试。
"""

from __future__ import annotations

import inspect
import os
import re
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Callable

try:
    from . import answer_policy, core_shadow
except ImportError:  # 单文件加载时退化为顶层导入
    import answer_policy
    import core_shadow

try:
    from astrbot.api import logger
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    try:
        from .standalone_host import logger
    except ImportError:
        from standalone_host import logger

DEFAULT_BLANK_TEXT = answer_policy.DEFAULT_BLANK_TEXT

# 澄清选项只在本轮之后很短的时间内有效，避免过期上下文被误用。
CLARIFY_TTL_SECONDS = 120.0

ANSWER = "answer"
PARTIAL = "partial"
CLARIFY = "clarify"
BLANK = "blank"

_ORDINAL_RE = re.compile(
    r"第\s*([一二两三四五六七八九十\d]{1,3})\s*(?:场|个|条)"
)
_BARE_ORDINAL_RE = re.compile(
    r"^\s*(\d{1,2})\s*(?:场|个|条)?\s*(?=[,，、；;]|\s|$)"
)
_DATE_RE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_REFERENCE_WORDS_RE = re.compile(r"那(?:一)?场")
_ORDINAL_VALUES = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

_DECISION_ALIASES = {
    "answer": ANSWER,
    "sufficient": ANSWER,
    "evidence": ANSWER,
    "partial": PARTIAL,
    "partially_supported": PARTIAL,
    "clarify": CLARIFY,
    "clarification": CLARIFY,
    "blank": BLANK,
    "empty": BLANK,
    "no_evidence": BLANK,
}

_MISSING = object()


class PolicyError(RuntimeError):
    """策略对象不可用时的固定原因码。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _field(obj: Any, *names: str) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj[name]
        return _MISSING
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return _MISSING


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


@dataclass(frozen=True)
class EvidenceItem:
    evidence_id: str
    text: str
    source_ref: str


@dataclass(frozen=True)
class MissingSlot:
    slot: str
    options: tuple[str, ...]


@dataclass(frozen=True)
class ClarifyOption:
    """本轮澄清实际展示的候选，顺序即用户看到的场次顺序。"""

    evidence_id: str
    event_time: str = ""
    summary: str = ""


@dataclass(frozen=True)
class RecallPolicy:
    decision: str
    evidence: tuple[EvidenceItem, ...]
    missing: tuple[MissingSlot, ...]
    clarify_text: str
    blank_text: str
    options: tuple[ClarifyOption, ...] = ()


@dataclass(frozen=True)
class RecallPlan:
    """已经可以应用到回复路径的结果。"""

    decision: str
    mode: str  # "evidence" | "direct"
    block: str = ""
    text: str = ""
    evidence_ids: tuple[str, ...] = ()
    citations: tuple[str, ...] = ()
    missing_slots: tuple[str, ...] = ()
    options: tuple[ClarifyOption, ...] = ()
    query: str = ""


def _parse_decision(raw: Any) -> str:
    decision = _text(raw).lower()
    mapped = _DECISION_ALIASES.get(decision)
    if mapped is None:
        raise PolicyError("policy_decision_invalid")
    return mapped


def _parse_evidence_item(item: Any) -> EvidenceItem:
    evidence_id = _text(_field(item, "evidence_id", "id", "evidence"))
    text = _text(_field(item, "text", "content", "body"))
    source_ref = _text(_field(item, "source_ref", "ref", "citation", "source"))
    if not evidence_id or not text:
        raise PolicyError("policy_evidence_invalid")
    return EvidenceItem(
        evidence_id=evidence_id,
        text=text,
        source_ref=source_ref or evidence_id,
    )


def _parse_missing_item(item: Any) -> MissingSlot:
    slot = _text(_field(item, "slot", "name", "key"))
    if not slot:
        raise PolicyError("policy_missing_invalid")
    options_raw = _field(item, "options", "choices")
    if options_raw is _MISSING or options_raw is None:
        options: tuple[str, ...] = ()
    else:
        if not isinstance(options_raw, (list, tuple)):
            raise PolicyError("policy_missing_invalid")
        options = tuple(opt for opt in (_text(o) for o in options_raw) if opt)
    return MissingSlot(slot=slot, options=options)


def _parse_option_item(item: Any) -> ClarifyOption:
    evidence_id = _text(_field(item, "evidence_id", "id"))
    if not evidence_id:
        raise PolicyError("policy_options_invalid")
    return ClarifyOption(
        evidence_id=evidence_id,
        event_time=_text(_field(item, "event_time", "time", "date")),
        summary=_text(_field(item, "summary", "text")),
    )


def _parse_rendering(raw: Any) -> tuple[str, str]:
    if raw is _MISSING or raw is None:
        return "", ""
    if isinstance(raw, str):
        text = raw.strip()
        return text, text
    clarify = _text(
        _field(raw, "clarify", "clarify_text", "clarification")
    )
    blank = _text(_field(raw, "blank", "blank_text", "empty", "no_evidence"))
    return clarify, blank


def parse_policy(raw: Any) -> RecallPolicy:
    """把 Core 策略对象解析成插件内部结构；结构不对就抛固定原因码。"""
    if raw is None:
        raise PolicyError("policy_invalid")
    decision = _parse_decision(_field(raw, "decision", "mode", "status"))

    evidence_raw = _field(raw, "evidence", "selected_evidence")
    if evidence_raw is _MISSING or evidence_raw is None:
        evidence_raw = ()
    if not isinstance(evidence_raw, (list, tuple)):
        raise PolicyError("policy_evidence_invalid")
    evidence = tuple(_parse_evidence_item(item) for item in evidence_raw)

    missing_raw = _field(raw, "missing", "missing_slots", "gaps")
    if missing_raw is _MISSING or missing_raw is None:
        missing_raw = ()
    if not isinstance(missing_raw, (list, tuple)):
        raise PolicyError("policy_missing_invalid")
    missing = tuple(_parse_missing_item(item) for item in missing_raw)

    options_raw = _field(raw, "options", "candidates", "clarify_options")
    if options_raw is _MISSING or options_raw is None:
        options_raw = ()
    if not isinstance(options_raw, (list, tuple)):
        raise PolicyError("policy_options_invalid")
    options = tuple(_parse_option_item(item) for item in options_raw)

    clarify_text, blank_text = _parse_rendering(
        _field(raw, "render", "rendering")
    )
    if not clarify_text:
        clarify_text = _text(
            _field(raw, "clarify_text", "clarification_text")
        )
    if not blank_text:
        blank_text = _text(
            _field(raw, "blank_text", "empty_text", "no_evidence_text")
        )

    return RecallPolicy(
        decision=decision,
        evidence=evidence,
        missing=missing,
        clarify_text=clarify_text,
        blank_text=blank_text,
        options=options,
    )


def _clean_reference_words(text: str) -> str:
    """去掉「那场」这类指代词，避免 Core 的对象匹配被额外二元组拖偏。"""
    return re.sub(r"\s+", " ", _REFERENCE_WORDS_RE.sub("", text)).strip()


def _ordinal_value(raw: str) -> int | None:
    if raw.isdigit():
        return int(raw)
    return _ORDINAL_VALUES.get(raw)


def _parse_selection(text: str) -> tuple[int | None, tuple[int, int] | None]:
    """解析短回复里的场次序号与日期；两者都可能缺省。"""
    ordinal = None
    match = _ORDINAL_RE.search(text)
    if match:
        ordinal = _ordinal_value(match.group(1))
    else:
        bare = _BARE_ORDINAL_RE.match(text)
        if bare:
            ordinal = int(bare.group(1))
    date = None
    date_match = _DATE_RE.search(text)
    if date_match:
        date = (int(date_match.group(1)), int(date_match.group(2)))
    return ordinal, date


def _option_date(option: ClarifyOption) -> tuple[int, int] | None:
    try:
        parsed = datetime.fromisoformat(option.event_time.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.month, parsed.day


def _date_label(option: ClarifyOption, *, include_time: bool = False) -> str:
    date = _option_date(option)
    if date is None:
        return option.event_time[:10] or option.evidence_id
    label = f"{date[0]}月{date[1]}日"
    if include_time:
        try:
            parsed = datetime.fromisoformat(
                option.event_time.replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            return label
        label += parsed.strftime("%H:%M")
    return label


def _strip_selection_tokens(text: str) -> str:
    text = _ORDINAL_RE.sub("", text)
    text = _BARE_ORDINAL_RE.sub("", text)
    text = _DATE_RE.sub("", text)
    text = re.sub(r"[，,、；;：:]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _option_display_label(option: ClarifyOption) -> str:
    """按候选实际时间生成带日期与时刻的可区分标签。"""
    date = _option_date(option)
    if date is None:
        return option.summary or option.event_time[:16] or option.evidence_id
    label = f"{date[0]} 月 {date[1]} 日"
    if "T" not in option.event_time and " " not in option.event_time:
        return label
    try:
        parsed = datetime.fromisoformat(
            option.event_time.replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return label
    return f"{label} {parsed.strftime('%H:%M')}"


def _numbered_options_text(options: Sequence[ClarifyOption]) -> str:
    """编号顺序严格等于本轮保存的候选顺序。"""
    return "；".join(
        f"第 {index} 场：{_option_display_label(option)}"
        for index, option in enumerate(options, 1)
    )


@dataclass
class _PendingClarification:
    query: str
    clarify_text: str
    options: tuple[ClarifyOption, ...]
    created_at: float


class PrivateRecallPilot:
    """授权私聊的 Core 策略消费器；任何失败都返回 ``None`` 交给老链路。"""

    def __init__(
        self,
        enabled: bool,
        *,
        subject_map: Mapping[str, Mapping[str, str]] | None = None,
        provider: Callable[[dict[str, Any]], Any] | None = None,
        answers: answer_policy.AnswerPolicy | None = None,
        log: Any = None,
        now: Callable[[], float] | None = None,
        clarify_ttl: float = CLARIFY_TTL_SECONDS,
    ) -> None:
        self.enabled = bool(enabled)
        self.subject_map = subject_map
        self.provider = provider
        self._answers = answers if answers is not None else answer_policy.AnswerPolicy()
        self._log = log if log is not None else logger
        self._now = now if now is not None else time.monotonic
        self.clarify_ttl = max(1.0, float(clarify_ttl))
        self._clarify: dict[tuple[str, str, str], _PendingClarification] = {}
        self.skips: dict[str, int] = {}
        self.failures: dict[str, int] = {}

    def record_skip(self, reason: str) -> None:
        self.skips[reason] = self.skips.get(reason, 0) + 1

    def stats(self) -> dict[str, dict[str, int]]:
        return {
            "skips": dict(self.skips),
            "failures": dict(self.failures),
        }

    def close(self) -> None:
        closer = getattr(self.provider, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001 - 关库失败不值得惊动用户
                pass

    def _single_entry(self) -> tuple[str, str, str] | None:
        """授权映射必须恰好只有一条私聊入口，否则整条 pilot 不启用。"""
        if not self.subject_map:
            return None
        entries = [
            (namespace, actor, subject)
            for namespace, actors in self.subject_map.items()
            for actor, subject in actors.items()
        ]
        return entries[0] if len(entries) == 1 else None

    def pending_clarifications(self) -> int:
        """当前仍在有效期内的澄清上下文数量（测试与运维只读）。"""
        now = self._now()
        for key, item in list(self._clarify.items()):
            if now - item.created_at > self.clarify_ttl:
                self._clarify.pop(key, None)
        return len(self._clarify)

    def _clarify_key(
        self, message: Mapping[str, Any], subject: str
    ) -> tuple[str, str, str] | None:
        namespace = _text(message.get("host_namespace"))
        session_id = _text(message.get("session_id"))
        if not namespace or not session_id:
            return None
        return (subject, namespace, session_id)

    def _pending_for(
        self, message: Mapping[str, Any], subject: str
    ) -> tuple[tuple[str, str, str] | None, _PendingClarification | None]:
        key = self._clarify_key(message, subject)
        if key is None:
            return None, None
        item = self._clarify.get(key)
        if item is None:
            return key, None
        if self._now() - item.created_at > self.clarify_ttl:
            self._clarify.pop(key, None)
            return key, None
        return key, item

    def remember_clarification(
        self, message: Mapping[str, Any] | None, plan: RecallPlan | None
    ) -> bool:
        """仅在澄清文案直发成功后登记本轮候选，供下一条短回复使用。"""
        if plan is None or plan.decision != CLARIFY or not plan.options:
            return False
        if not isinstance(message, Mapping):
            return False
        entry = self._single_entry()
        if entry is None:
            return False
        key = self._clarify_key(message, entry[2])
        if key is None:
            return False
        query = _text(plan.query) or _clean_reference_words(
            _text(message.get("content"))
        )
        self._clarify[key] = _PendingClarification(
            query=query,
            clarify_text=plan.text,
            options=plan.options,
            created_at=self._now(),
        )
        return True

    @staticmethod
    def _clarify_plan(
        text: str, options: Sequence[ClarifyOption], *, query: str = ""
    ) -> RecallPlan:
        numbered = _numbered_options_text(options)
        if numbered:
            text = f"{text}\n{numbered}" if text else numbered
        return RecallPlan(
            decision=CLARIFY,
            mode="direct",
            text=text,
            options=tuple(options),
            query=query,
        )

    def _log_skip(self, reason: str) -> None:
        self._log.info(
            "[Cyrene Memory] Core 回忆接线跳过 reason=%s count=%d",
            reason,
            self.skips.get(reason, 0),
        )

    async def plan(self, message: Mapping[str, Any] | None) -> RecallPlan | None:
        reason = core_shadow.precheck_reason(
            self.enabled, self.subject_map, message
        )
        if reason is None:
            entry = self._single_entry()
            if entry is None:
                reason = "pilot_entry_not_unique"
        if reason is not None:
            self.record_skip(reason)
            self._log_skip(reason)
            return None

        assert message is not None  # precheck 已确认是 Mapping
        namespace, actor, subject = self._single_entry()  # type: ignore[misc]
        if self.provider is None:
            self.record_skip("policy_source_missing")
            self._log_skip("policy_source_missing")
            return None

        text = _clean_reference_words(_text(message.get("content")))
        key, pending = self._pending_for(message, subject)
        consumed_key = None
        selected_option: ClarifyOption | None = None
        ordinal, date = _parse_selection(text)
        if pending is None and ordinal is not None:
            # 没有可消费的候选（从未建立、已过期、换主体/会话或切话题）时，
            # 不把孤立序号交给 Core，也不猜测旧记录，而是请用户重述。
            return self._clarify_plan(
                "请重述具体日期或活动名（例如：5 月 20 日那场）。",
                (),
                query=text,
            )
        if pending is not None:
            ordinal, date = _parse_selection(text)
            if ordinal is None:
                # 完整日期或新话题：本轮独立提问，不消费上一轮候选。
                if key is not None:
                    self._clarify.pop(key, None)
            elif ordinal < 1 or ordinal > len(pending.options):
                return self._clarify_plan(
                    "只找到 "
                    f"{len(pending.options)} 场，请确认是哪一场：",
                    pending.options,
                    query=pending.query,
                )
            else:
                option = pending.options[ordinal - 1]
                if date is not None and _option_date(option) != date:
                    return self._clarify_plan(
                        "序号和日期不一致，请确认是哪一场：",
                        pending.options,
                        query=pending.query,
                    )
                remainder = _strip_selection_tokens(text)
                base = remainder or pending.query
                option_date = _option_date(option)
                same_day = (
                    sum(
                        1
                        for item in pending.options
                        if _option_date(item) == option_date
                    )
                    > 1
                )
                label = _date_label(option, include_time=same_day)
                text = f"{label}{base}" if base else label
                selected_option = option
                consumed_key = key

        request = dict(message)
        request["subject_id"] = subject
        if text:
            request["content"] = text
        try:
            raw = self.provider(request)
            if inspect.isawaitable(raw):
                raw = await raw
        except Exception as exc:  # noqa: BLE001 - 策略失败不能拖垮回复
            stage = str(getattr(exc, "code", "") or type(exc).__name__)
            self.failures[stage] = self.failures.get(stage, 0) + 1
            self._log.warning(
                "[Cyrene Memory] Core 回忆接线失败 stage=%s count=%d"
                " ns_ref=%s actor_ref=%s",
                stage,
                self.failures[stage],
                core_shadow._redacted_ref(namespace),
                core_shadow._redacted_ref(actor),
            )
            return None

        try:
            policy = parse_policy(raw)
            policy = self._answers.decide(policy)
        except PolicyError as exc:
            self.record_skip(exc.code)
            self._log_skip(exc.code)
            return None

        if selected_option is not None and policy.decision in (ANSWER, PARTIAL):
            chosen_id = selected_option.evidence_id
            evidence_ids = [item.evidence_id for item in policy.evidence]
            if chosen_id not in evidence_ids:
                assert pending is not None  # 选中项必然来自待选候选
                return self._clarify_plan(
                    "没能取到所选场次的原记录，请确认是哪一场：",
                    pending.options,
                    query=pending.query,
                )
            if len(evidence_ids) > 1:
                # 同日两场只能按证据 ID 绑定，绝不把另一场的记录带进引用。
                policy = replace(
                    policy,
                    evidence=tuple(
                        item
                        for item in policy.evidence
                        if item.evidence_id == chosen_id
                    ),
                )

        if policy.decision == CLARIFY and policy.options:
            policy = replace(
                policy,
                clarify_text=_numbered_options_text(policy.options),
            )

        plan = RecallPlan(
            decision=policy.decision,
            mode="direct",
            text=answer_policy.render_answer(policy),
            evidence_ids=tuple(item.evidence_id for item in policy.evidence),
            citations=tuple(item.source_ref for item in policy.evidence),
            missing_slots=tuple(slot.slot for slot in policy.missing),
            options=policy.options,
            query=text,
        )

        if (
            consumed_key is not None
            and plan.decision in (ANSWER, PARTIAL)
            and plan.evidence_ids
        ):
            self._clarify.pop(consumed_key, None)

        self._log.info(
            "[Cyrene Memory] Core 回忆接线 decision=%s mode=%s evidence=%d citations=%d",
            plan.decision,
            plan.mode,
            len(plan.evidence_ids),
            len(plan.citations),
        )
        return plan


def _source_ref_text(ref: Any) -> str:
    if isinstance(ref, str):
        return ref.strip()
    system = _text(getattr(ref, "source_system", ""))
    source_id = _text(getattr(ref, "source_id", ""))
    if system and source_id:
        return f"{system}:{source_id}"
    return source_id or system


def _decision_kind(decision: Any) -> str:
    kind = getattr(decision, "kind", "")
    return _text(getattr(kind, "value", kind)).lower()


def _selected_evidence(
    decision: Any, hits: Sequence[Any]
) -> tuple[list[dict[str, str]], int]:
    """只保留 ``decide_answer`` 选中的证据，并绑定可回查来源。

    命中按 ``record_id`` 索引；未被选中的命中即使召回分数更高也不进入回复。
    选中项缺正文或 ``source_refs`` 时丢弃并计数，绝不输出不可回查的内容。
    """
    by_id: dict[str, Any] = {}
    for hit in hits:
        memory = getattr(hit, "memory", None)
        record_id = _text(getattr(memory, "record_id", ""))
        if record_id:
            by_id[record_id] = hit

    evidence: list[dict[str, str]] = []
    dropped = 0
    seen: set[str] = set()
    for raw_id in getattr(decision, "evidence_ids", ()) or ():
        evidence_id = _text(raw_id)
        if not evidence_id or evidence_id in seen:
            continue
        seen.add(evidence_id)
        hit = by_id.get(evidence_id)
        if hit is None:
            dropped += 1
            continue
        memory = getattr(hit, "memory", None)
        content = _text(getattr(memory, "content", ""))
        refs = tuple(getattr(hit, "source_refs", ()) or ())
        if not content or not refs:
            dropped += 1
            continue
        evidence.append(
            {
                "evidence_id": evidence_id,
                "text": content,
                "source_ref": _source_ref_text(refs[0]),
            }
        )
    return evidence, dropped


def _missing_from_decision(
    decision: Any, dropped: int, *, include_constraints: bool
) -> list[dict[str, Any]]:
    missing: list[dict[str, Any]] = []
    for item in getattr(decision, "must_state", ()) or ():
        text = _text(item)
        if not text:
            continue
        if "缺少：" in text:
            slot = text.split("缺少：", 1)[1]
        elif include_constraints:
            slot = text
        else:
            continue
        missing.append({"slot": slot, "options": []})
    if dropped:
        missing.append({"slot": "来源引用缺失", "options": []})
    return missing


def _decision_to_policy(
    decision: Any, hits: Sequence[Any], *, blank_text: str
) -> dict[str, Any]:
    """把 Core ``decide_answer`` 的四种结果映射成插件策略契约。"""
    kind = _decision_kind(decision)
    evidence, dropped = _selected_evidence(decision, hits)
    missing = _missing_from_decision(
        decision, dropped, include_constraints=kind == PARTIAL
    )

    if kind in (ANSWER, PARTIAL):
        if not evidence:
            kind = BLANK
        elif dropped:
            kind = PARTIAL
        elif kind == PARTIAL and not missing:
            kind = ANSWER

    clarify = _text(getattr(decision, "ask", None) or "")
    options = []
    for item in getattr(decision, "options", ()) or ():
        evidence_id = _text(getattr(item, "evidence_id", ""))
        if not evidence_id:
            continue
        options.append(
            {
                "evidence_id": evidence_id,
                "event_time": _text(getattr(item, "event_time", "")),
                "summary": _text(getattr(item, "summary", "")),
            }
        )
    return {
        "decision": kind,
        "evidence": evidence,
        "missing": missing,
        "render": {"clarify": clarify, "blank": blank_text},
        "options": options,
    }


class CoreRecallProvider:
    """真实 Core provider：懒加载固定 wheel，只调用 ``service.recall``。

    构造时不导入 ``cyrene_mind``，也不打开数据库；第一次请求才校验安装
    来源、版本、wheel 摘要与 API，然后建 Runtime。任何失败都由 pilot 记账
    并回退老链路，不在这里吞掉。
    """

    def __init__(
        self,
        db_path: str,
        *,
        limit: int = 10,
        blank_text: str = DEFAULT_BLANK_TEXT,
        log: Any = None,
        decide: Callable[[str, Sequence[Any], datetime], Any] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._db_path = db_path
        self._limit = max(1, int(limit))
        self._blank_text = blank_text
        self._log = log if log is not None else logger
        self._decide = decide
        self._now = now if now is not None else (lambda: datetime.now(UTC))
        self._runtime: Any = None
        self._service: Any = None
        self._error: str | None = None
        self._lock = threading.Lock()

    def _resolve_decide(self) -> Callable[[str, Sequence[Any], datetime], Any]:
        if self._decide is not None:
            return self._decide
        from cyrene_mind.policy import decide_answer

        self._decide = decide_answer
        return decide_answer

    def _ensure(self) -> Any:
        if self._service is not None:
            return self._service
        with self._lock:
            if self._service is not None:
                return self._service
            if self._error is not None:
                raise PolicyError(self._error)
            runtime = None
            try:
                import cyrene_mind

                from cyrene_mind.runtime import build_runtime, legacy_pipeline

                core_shadow._verify_provenance(cyrene_mind)
                if not callable(build_runtime) or not callable(legacy_pipeline):
                    raise PolicyError("core_api_incompatible")
                if self._decide is None:
                    from cyrene_mind.policy import decide_answer

                    if not callable(decide_answer):
                        raise PolicyError("core_api_incompatible")
                if not self._db_path or not os.path.isfile(self._db_path):
                    raise FileNotFoundError("core db missing")
                runtime = build_runtime(self._db_path, legacy_pipeline())
                service = runtime.service
                if not callable(getattr(service, "recall", None)):
                    raise PolicyError("core_api_incompatible")
                self._runtime = runtime
                self._service = service
                self._log.info("[Cyrene Memory] Core 回忆 provider 就绪 limit=%d", self._limit)
                return service
            except Exception as exc:
                if runtime is not None:
                    try:
                        runtime.close()
                    except Exception:
                        pass
                self._error = str(
                    getattr(exc, "code", "") or type(exc).__name__
                )
                raise PolicyError(self._error) from exc

    def close(self) -> None:
        with self._lock:
            if self._runtime is not None:
                try:
                    self._runtime.close()
                except Exception:  # noqa: BLE001 - 关库失败不惊动用户
                    pass
            self._runtime = None
            self._service = None
            self._error = None

    def __call__(self, request: Mapping[str, Any]) -> dict[str, Any]:
        service = self._ensure()
        subject_id = _text(request.get("subject_id"))
        query = _text(request.get("content"))
        if not subject_id or not query:
            raise PolicyError("policy_request_invalid")

        from cyrene_mind.domain.models import RecallQuery

        hits = list(
            service.recall(
                RecallQuery(subject_id=subject_id, query=query, limit=self._limit)
            )
        )
        decision = self._resolve_decide()(query, hits, self._now())
        return _decision_to_policy(
            decision, hits, blank_text=self._blank_text
        )


def build_from_config(
    config: Mapping[str, Any],
    log: Any = None,
    *,
    provider: Callable[[dict[str, Any]], Any] | None = None,
) -> PrivateRecallPilot:
    """默认关闭；授权映射沿用影子那条 ``core_shadow_subject_map``。

    开启且未注入 provider 时接真实 Core：复用 ``core_shadow_db`` 指向的
    固定 wheel 数据库。构件缺失或来源不符会在首次请求时回退。
    """
    enabled = bool(config.get("core_recall_pilot_enable", False))
    if provider is None and enabled:
        try:
            limit = int(config.get("core_shadow_limit", 10))
        except (TypeError, ValueError):
            limit = 10
        provider = CoreRecallProvider(
            db_path=str(config.get("core_shadow_db", core_shadow._DEFAULT_DB)),
            limit=limit,
            log=log,
        )
    return PrivateRecallPilot(
        enabled=enabled,
        subject_map=core_shadow._parse_subject_map(
            config.get("core_shadow_subject_map")
        ),
        provider=provider,
        log=log,
    )
