"""Deterministic triage after citation validation. Never grants approval."""

import re

VERSION = 1
# This limited vocabulary only adds caution. It cannot establish entailment.
_TENTATIVE = re.compile(
    r"[?？]|建议|打算|考虑|也许|可能|假如|如果|是否|待定|再说|暂未决定|还没决定|要不要|不确定|比如|例如"
    r"|\b(?:maybe|if|perhaps|suggest|consider|might|could|should|example)\b", re.I)
_EXECUTED = re.compile(
    r"已(?:经)?(?:成功|完成|执行|实施|部署|上线|应用|合并|发布|发送|购买|提交|修改|修复|生效|验证|重启|安装|备份|删除)"
    r"|(?:执行|部署|上线|合并|发送|提交|安装|验证|修改|备份|重启)(?:了|完成|成功|通过)"
    r"|\b(?:deployed|implemented|completed|executed|shipped|purchased|sent|merged|installed|verified)\b", re.I)


def _surface(text):
    # Preserve numbers, case, internal whitespace, word order and negations.
    return text.strip().removesuffix("。").strip()


def _matches(claim, citation, row):
    original = _surface(row["text"])
    if not original or _surface(citation["quote"]) != original:
        return False
    statement = _surface(claim["statement"])
    if statement == original:
        return True
    # A short bare answer can be restated as a choice, but remains pending.
    return (claim["kind"] == "decision" and original.isalnum() and len(original) <= 32
            and not original.startswith(("不", "没", "未", "暂", "别", "取消", "不要"))
            and statement in ("choose " + original, "选择" + original, "用户选择" + original))


def _review(claim, timeline):
    flags = []

    def flag(code, refs):
        flags.append({"code": code, "refs": list(refs)})

    if claim["counter"]:
        flag("explicit_counter", [c["ref"] for c in claim["counter"]])
    support = {c["ref"]: c for c in claim["support"]}
    requires_user = claim["kind"] in {"decision", "reversal", "user_report"}
    anchors = [i for i, row in enumerate(timeline)
               if row["ref"] in support and (not requires_user or row["role"] == "user")
               and _matches(claim, support[row["ref"]], row)]
    if not anchors:
        flag("needs_interpretation", sorted(support))
    elif claim["kind"] in {"decision", "reversal"}:
        # A later message may be unrelated. Ask for review without treating it
        # as a confirmed reversal or using an arbitrary last citation as anchor.
        anchor = timeline[anchors[-1]]
        later = [r["ref"] for r in timeline[anchors[-1]+1:] if r["role"] == "user"
                 and _surface(r["text"]) != _surface(anchor["text"])]
        if later:
            flag("later_user_context", later)
        if _TENTATIVE.search(anchor["text"]):
            flag("intent_uncertain", [anchor["ref"]])
    if _EXECUTED.search(claim["statement"]):
        flag("execution_unverified", sorted(support))
    return {"version": VERSION, "flags": flags,
            "matched_refs": [timeline[i]["ref"] for i in anchors]}


def triage(parsed, rows):
    """Only narrow a validated candidate's status, retaining its original ID."""
    timeline = sorted(rows, key=lambda row: (row["created_at"], int(row["ref"].split(":")[1])))
    for claim in parsed["claims"]:
        claim["review"] = _review(claim, timeline)
        if claim["review"]["flags"]:
            claim["review_status"] = parsed["review_status"] = "hold"
