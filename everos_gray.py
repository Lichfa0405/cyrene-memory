"""Read-only gray guard for QQ main-conversation EverOS recall.

Generic, public-safe helpers only: no personal data, no network calls and no
write path. Gated by the existing EverOS adapter configuration.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

LATEST_DECISION_RULE = "同一件事，以用户最后明确确认的决定为当前结论。旧方案留给历史回顾。"


def identity_key(event):
    """Prefer the canonical UMO so QQ private and bridged ChatUI share one key."""
    umo = getattr(event, "unified_msg_origin", "")
    if isinstance(umo, str) and umo.strip():
        return umo.strip()
    platform = event.get_platform_id() if hasattr(event, "get_platform_id") else ""
    session = event.get_session_id() if hasattr(event, "get_session_id") else ""
    return f"{platform}:FriendMessage:{session}"


def route_allowed(allowed, key):
    """Exact UMO entries (contain ':') match exactly; legacy entries are prefixes."""
    if not isinstance(key, str) or not key:
        return False
    for item in allowed or ():
        if not isinstance(item, str) or not item:
            continue
        if ":" in item:
            if key == item:
                return True
        elif key.startswith(item):
            return True
    return False


def resolve_route_key(allowed, umo_key, session_key="", session_routes=None):
    """Resolve the adapter route key.

    Explicit session_routes keep their original contract (exact binding wins
    over prefix allowlists, default deny).  Without session_routes, exact UMO
    entries match the canonical key; legacy short prefixes match the legacy
    session id.  Empty result means the caller must not touch the adapter.
    """
    routes = session_routes or {}
    if routes:
        if umo_key and umo_key in routes:
            return umo_key
        if session_key and session_key in routes:
            return session_key
        return ""
    if route_allowed(allowed, umo_key):
        return umo_key
    if session_key and route_allowed(allowed, session_key):
        return session_key
    return ""


def prepare_context(raw, *, max_chars=3500, latest_rule=LATEST_DECISION_RULE):
    """Prepend the latest-decision rule, dedupe repeated lines and cap budget."""
    text = (raw or "").strip()
    if not text:
        return ""
    rule = f"【当前结论规则】{latest_rule}\n"
    budget = max(0, int(max_chars))
    if len(rule) >= budget:
        return rule[:budget]
    seen = set()
    kept = []
    for line in text.splitlines():
        key = line.strip()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        kept.append(line)
    body = "\n".join(kept).strip()
    room = max(0, budget - len(rule))
    if len(body) > room:
        body = body[:room].rstrip()
    return rule + body


def observe(path, record):
    """Append one JSONL observation row; observation failure never affects chat."""
    if not path:
        return
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": int(time.time()), **(record or {})}
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def merge_contexts(first, second, *, max_chars=3500):
    """Combine EverOS and Cyrene blocks, dedupe exact lines, share budget fairly.

    When both sides still have unique content, the second (Cyrene) block keeps
    at least one third of the total budget (up to its own length), so a long
    EverOS block can never squeeze the original memory out completely.
    """
    budget = max(0, int(max_chars))
    if budget == 0:
        return ""
    seen = set()
    blocks = []
    for block in (first, second):
        lines = []
        for line in (block or "").splitlines():
            key = line.strip()
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            lines.append(line)
        blocks.append("\n".join(lines).strip())
    a, b = blocks
    if not a:
        return b[:budget].rstrip()
    if not b:
        return a[:budget].rstrip()
    if len(a) + 1 + len(b) <= budget:
        return a + "\n" + b
    if budget == 1:
        return a[:1]
    if budget == 2:
        return (a[:1] + b[:1])[:2]
    b_keep = min(len(b), max(1, budget // 3))
    a_keep = min(len(a), max(1, budget - 1 - b_keep))
    remaining = max(1, budget - a_keep - 1)
    b_keep = min(len(b), remaining)
    return (a[:a_keep].rstrip() + "\n" + b[:b_keep].rstrip())[:budget].rstrip()
