"""首版回答策略：把 Core 策略收敛成只用选定证据的可回查回复。

策略规则
--------
1. 只保留有证据 ID 与可回查引用的条目，按 ID 去重并限流；
2. ``answer`` / ``partial`` 没有任何可用证据时，不硬答：
   有澄清文案就转 ``clarify``，否则留白；
3. ``partial`` 没有缺项时降级为 ``answer``；
4. ``clarify`` 缺渲染文案时留白；``blank`` 缺文案时用安全默认值；
5. ``answer`` / ``partial`` 的最终回复由选定证据直接渲染，保留
   ``[source_ref]`` 引用；不引入未列出的记忆、推测或常识补全。

本模块不做 I/O，也不依赖 Core 私有仓库；合成策略对象即可测试。
"""

from __future__ import annotations

from typing import Any

DEFAULT_BLANK_TEXT = "我暂时没有可回查的相关记忆。"
MAX_EVIDENCE = 8


def _recall_types() -> Any:
    """延迟导入，避免与 ``private_recall`` 形成模块级循环。"""
    try:
        from . import private_recall as module
    except ImportError:  # 单文件加载时退化为顶层导入
        import private_recall as module
    return module


class AnswerPolicy:
    """首版决策与渲染：证据不足就澄清或留白，绝不外扩。"""

    def __init__(
        self,
        *,
        max_evidence: int = MAX_EVIDENCE,
        default_blank: str = DEFAULT_BLANK_TEXT,
    ) -> None:
        self.max_evidence = max(1, int(max_evidence))
        self.default_blank = default_blank or DEFAULT_BLANK_TEXT

    def _dedupe(self, evidence: Any) -> tuple[Any, ...]:
        seen: set[str] = set()
        kept = []
        for item in evidence or ():
            evidence_id = getattr(item, "evidence_id", "")
            if not evidence_id or evidence_id in seen:
                continue
            seen.add(evidence_id)
            kept.append(item)
            if len(kept) >= self.max_evidence:
                break
        return tuple(kept)

    def decide(self, policy: Any) -> Any:
        """返回收敛后的策略；结构问题由调用方按固定原因码回退。"""
        pr = _recall_types()
        evidence = self._dedupe(getattr(policy, "evidence", ()))
        decision = policy.decision
        clarify = getattr(policy, "clarify_text", "") or ""
        blank = getattr(policy, "blank_text", "") or self.default_blank
        missing = tuple(getattr(policy, "missing", ()) or ())

        if decision in (pr.ANSWER, pr.PARTIAL):
            if not evidence:
                decision = pr.CLARIFY if clarify else pr.BLANK
            elif decision == pr.PARTIAL and not missing:
                decision = pr.ANSWER
        if decision == pr.CLARIFY and not clarify:
            decision = pr.BLANK
        if decision == pr.BLANK:
            blank = blank or self.default_blank
        return pr.RecallPolicy(
            decision=decision,
            evidence=evidence,
            missing=missing,
            clarify_text=clarify,
            blank_text=blank,
            options=tuple(getattr(policy, "options", ()) or ()),
        )


def render_answer(policy: Any) -> str:
    """按策略渲染最终回复；证据模式只输出选定证据与引用。"""
    pr = _recall_types()
    if policy.decision in (pr.ANSWER, pr.PARTIAL):
        label = "证据充分" if policy.decision == pr.ANSWER else "部分支持"
        lines = [
            "【Core 回忆策略 · 授权私聊】",
            f"策略结论：{label}",
            "只允许使用下列已选定证据回答；不要引入未列出的记忆、推测或常识补全。",
        ]
        for item in policy.evidence:
            lines.append(
                f"- {item.text} [{item.source_ref}]（证据 {item.evidence_id}）"
            )
        if policy.decision == pr.PARTIAL:
            lines.append("还需要确认：")
            for slot in policy.missing:
                options = " / ".join(slot.options) if slot.options else "（未提供选项）"
                lines.append(f"- {slot.slot}：{options}")
        lines.append("引用要求：回答中保留方括号引用，便于回查。")
        lines.append("【Core 回忆策略结束】")
        return "\n".join(lines)
    if policy.decision == pr.CLARIFY:
        return policy.clarify_text
    return policy.blank_text or DEFAULT_BLANK_TEXT
