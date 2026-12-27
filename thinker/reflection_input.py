"""Fixed, host-authorized event batches for reflection."""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .memory_access import is_legacy_scope, validate_scope
from .privacy import sanitize_text
from .retrieval import limits

_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_ROW_CHARS = 2000


def _identifier(value):
    return isinstance(value, str) and _ID.fullmatch(value) and sanitize_text(value) == value


def _spec(value, scope):
    if not isinstance(value, dict) or set(value) != {"scope_id", "project", "refs"}:
        raise ValueError("invalid reflection batch")
    name, project, refs = value["scope_id"], value["project"], value["refs"]
    if not _identifier(name):
        raise ValueError("invalid reflection scope")
    if is_legacy_scope(scope):
        raise ValueError("reflection requires project grants")
    validate_scope(scope)
    if ("event" not in scope["sources"] or not isinstance(project, str)
            or project not in scope["projects"] or sanitize_text(project) != project):
        raise ValueError("invalid reflection project")
    # validate_scope ensures granted refs are canonical, positive SQLite IDs.
    if (not isinstance(refs, list) or not 1 <= len(refs) <= 20
            or any(not isinstance(ref, str) or not ref.startswith("event:") for ref in refs)
            or len(set(refs)) != len(refs) or not set(refs).issubset(scope["projects"][project])):
        raise ValueError("invalid reflection refs")
    return {"scope_id": name, "project": project, "refs": list(refs)}


def configure(raw, scopes):
    """Validate all batches together so a source cannot be processed twice."""
    if (not isinstance(raw, dict) or set(raw) - {"enabled", "batches"}
            or type(raw.get("enabled", False)) is not bool):
        raise ValueError("invalid reflection configuration")
    if not raw.get("enabled"):
        return {}
    batches = raw.get("batches")
    if not isinstance(batches, dict) or not 1 <= len(batches) <= 100:
        raise ValueError("invalid reflection batches")
    if not isinstance(scopes, dict):
        raise ValueError("invalid reflection scopes")
    result, seen = {}, set()
    for key, batch in batches.items():
        if not _identifier(key):
            raise ValueError("invalid reflection batch ID")
        if not isinstance(batch, dict) or not _identifier(batch.get("scope_id")):
            raise ValueError("invalid reflection scope")
        spec = _spec(batch, scopes.get(batch["scope_id"]))
        if seen.intersection(spec["refs"]):
            raise ValueError("overlapping reflection batches")
        seen.update(spec["refs"])
        result[key] = spec
    return result


def authorized_rows(owner, scope, spec, budget, event_rows):
    """Filter the exact event records returned with an authoritative raw claim.

    No second database lookup or text/ID/time inference. The Memory authority
    has already verified ingress links and the underlying raw/event digests
    in one snapshot; this is only the independent project/host grant check.
    """
    if not isinstance(owner, str) or not owner.strip() or "\x00" in owner:
        raise ValueError("invalid reflection owner")
    refs = _spec(spec, scope)["refs"]
    cap = limits(budget)
    if not isinstance(event_rows, list) or len(refs) > cap["max_items"]:
        raise ValueError("reflection item limit exceeded")
    allowed = set(refs)
    rows = []
    raw_chars = safe_chars = 0
    for event in event_rows:
        if not isinstance(event, dict):
            raise ValueError("invalid reflection event")
        event_id = event.get("id")
        created_at = event.get("created_at")
        role, content = event.get("role"), event.get("content")
        if (type(event_id) is not int or event_id <= 0 or f"event:{event_id}" not in allowed
                or event.get("user_id") != owner or type(created_at) not in (int, float)
                or not scope["since"] <= created_at <= scope["until"]
                or role not in ("user", "assistant") or not isinstance(content, str)
                or "\x00" in content or not 1 <= len(content) <= _ROW_CHARS):
            raise ValueError("invalid reflection event")
        text = sanitize_text(content)
        raw_chars += len(content)
        safe_chars += len(text)
        if (not text.strip() or len(text) > _ROW_CHARS
                or max(raw_chars, safe_chars) > min(12000, cap["max_chars"])):
            raise ValueError("invalid reflection text or budget")
        rows.append({"ref": f"event:{event_id}", "role": role, "text": text,
                     "created_at": float(created_at)})
    if len(rows) != len(refs) or {row["ref"] for row in rows} != allowed:
        raise ValueError("incomplete reflection batch")
    rows.sort(key=lambda row: (row["created_at"], int(row["ref"].split(":")[1])))
    return rows


def read(path, owner, scope, spec, budget):
    """Read one complete snapshot. Never trim, skip or substitute events."""
    if not isinstance(owner, str) or not owner.strip() or "\x00" in owner:
        raise ValueError("invalid reflection owner")
    refs = _spec(spec, scope)["refs"]
    cap = limits(budget)
    if len(refs) > cap["max_items"]:
        raise ValueError("reflection item limit exceeded")
    ids = [int(ref.split(":")[1]) for ref in refs]
    placeholders = ",".join("?" for _ in ids)
    sql = f"""SELECT id, role, content, created_at FROM event_stream
              WHERE user_id = ? AND created_at BETWEEN ? AND ?
                AND id IN ({placeholders})
                AND typeof(created_at) IN ('real', 'integer')
                AND role IN ('user', 'assistant') AND typeof(content) = 'text'
                AND instr(content, char(0)) = 0 AND length(content) BETWEEN 1 AND ?
              ORDER BY created_at, id"""
    rows = []
    raw_chars = safe_chars = 0
    try:
        uri = Path(path).resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            db.execute("PRAGMA query_only = ON")
            args = (owner, scope["since"], scope["until"], *ids, _ROW_CHARS)
            for event_id, role, content, created_at in db.execute(sql, args):
                text = sanitize_text(content)
                raw_chars += len(content)
                safe_chars += len(text)
                if (not text.strip() or len(text) > _ROW_CHARS
                        or max(raw_chars, safe_chars) > min(12000, cap["max_chars"])):
                    raise ValueError("invalid reflection text or budget")
                rows.append({"ref": f"event:{event_id}", "role": role,
                             "text": text, "created_at": float(created_at)})
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("reflection input unavailable") from exc
    if len(rows) != len(refs) or {row["ref"] for row in rows} != set(refs):
        raise ValueError("incomplete reflection batch")
    return rows
