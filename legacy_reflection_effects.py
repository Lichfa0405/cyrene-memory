"""Memory-side legacy reflection result validation and atomic effects.

All database writes use the authority's existing transaction. This module does
not open connections, commit, call providers or schedule background mutations.
"""
from __future__ import annotations

import json
import math
import re
import time

from .embedding_engine import blob_to_vector, cosine_similarity, vector_to_blob


_CATEGORY_ALIASES = {
    "environment": "environment",
    "env": "environment",
    "preference": "preference",
    "pref": "preference",
    "preference/quality": "preference",
    "identity": "identity",
    "ident": "identity",
    "relationship": "relationship",
    "relat": "relationship",
}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def _string(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid_field")
    return value.strip()


def parse_legacy_result(text):
    """Strictly validate the *whole* result before preparing any effects.

    Explicit {"l0":[],"l2":[]} is a legal legacy no-change response. Empty,
    partial, malformed, fenced/explanatory prose or unknown fields are not.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty_result")
    data = json.loads(text, object_pairs_hook=_unique_object)
    if not isinstance(data, dict) or set(data) != {"l0", "l2"}:
        raise ValueError("invalid_result")
    if not isinstance(data["l0"], list) or not isinstance(data["l2"], list):
        raise ValueError("invalid_lists")
    # Retain the historical hard upper bounds; reject oversize rather than
    # silently consuming input on a partially processed model response.
    if len(data["l0"]) > 3 or len(data["l2"]) > 5:
        raise ValueError("too_many_items")
    plan = {"l0": [], "l1": [], "l2": []}
    seen = set()
    for item in data["l0"]:
        if not isinstance(item, dict) or set(item) != {"key", "value", "category"}:
            raise ValueError("invalid_l0")
        k, v, c = (_string(item[name]) for name in ("key", "value", "category"))
        # Historical shorthand and the documented preference/quality alias
        # are legal spellings. A substring match is not a category: unrelated,
        # confidential, envelope, and prefabricated must not become facts.
        # Unknown or ambiguous values reject the entire result before effects.
        c = _CATEGORY_ALIASES.get(c.lower())
        if c is None:
            raise ValueError("invalid_category")
        if re.search(r'(结果|本次|这次|进度|覆盖率|总结|完成情况)', k) or re.search(r'覆盖率\s*\d+\s*%|\d+\s*条\s*/?\s*\d+\s*字', v):
            raise ValueError("operational_log_in_l0")
        lim = {"environment": 120, "identity": 300, "preference": 300, "relationship": 300}[c]
        level = "l1" if len(v) > lim or v.count("\n") >= 2 else "l0"
        if (level, k, c if level == "l0" else "") in seen:
            raise ValueError("duplicate_effect")
        seen.add((level, k, c if level == "l0" else ""))
        plan[level].append({"key": k, "value": v, "category": c})
    for item in data["l2"]:
        if not isinstance(item, dict) or set(item) != {"content", "importance", "sentiment"}:
            raise ValueError("invalid_l2")
        c = _string(item["content"])
        imp = item["importance"]
        if isinstance(imp, bool) or not isinstance(imp, (int, float)) or not math.isfinite(imp) or not 0 <= imp <= 1:
            raise ValueError("invalid_importance")
        s = item["sentiment"]
        if s not in ("positive", "negative", "neutral"):
            raise ValueError("invalid_sentiment")
        if ("l2", c) in seen:
            raise ValueError("duplicate_effect")
        seen.add(("l2", c))
        plan["l2"].append({"content": c, "importance": float(imp), "sentiment": s})
    return plan


def embedding_inputs(plan):
    return [(("l1", i), f"{item['key']}: {item['value']}")
            for i, item in enumerate(plan["l1"])] + [
               (("l2", i), item["content"]) for i, item in enumerate(plan["l2"])]


def _save_vec(conn, rid, kind, vec, now):
    if vec:
        conn.execute("INSERT OR REPLACE INTO embeddings (record_id, record_type, vector, updated_at) VALUES (?, ?, ?, ?)",
                     (rid, kind, vector_to_blob(vec), now))


def apply_legacy_effects(conn, owner, plan, vectors):
    """Call only from ReflectionAuthority.commit_legacy(..., apply_effects=...).

    L0/L1/L2 mutations and embeddings join flags and receipt in a single
    SQLite transaction. Vector comparisons use the current transaction rows,
    preserving the old .80 duplicate threshold (no external work under lock).
    """
    now = time.time()
    effects = []
    for item in plan["l0"]:
        conn.execute("""
            INSERT INTO l0_profile (user_id, category, key, value, confidence, created_at, updated_at)
            VALUES (?, ?, ?, ?, 0.8, ?, ?)
            ON CONFLICT(user_id, category, key) DO UPDATE SET
                value=excluded.value, confidence=excluded.confidence, updated_at=excluded.updated_at
        """, (owner, item["category"], item["key"], item["value"], now, now))
        rid = conn.execute("SELECT id FROM l0_profile WHERE user_id=? AND category=? AND key=?",
                           (owner, item["category"], item["key"])).fetchone()[0]
        effects.append({"kind": "l0_upsert", "record_id": rid})
    for i, item in enumerate(plan["l1"]):
        row = conn.execute("SELECT id FROM l1_working WHERE user_id=? AND key=? ORDER BY id LIMIT 1",
                           (owner, item["key"])).fetchone()
        if row:
            rid = row[0]
            conn.execute("UPDATE l1_working SET value=?,updated_at=? WHERE id=? AND user_id=?",
                         (item["value"], now, rid, owner))
            # an old vector must not describe a replaced value
            conn.execute("DELETE FROM embeddings WHERE record_type='l1' AND record_id=?", (rid,))
        else:
            rid = conn.execute("INSERT INTO l1_working(user_id,key,value,updated_at) VALUES(?,?,?,?)",
                               (owner, item["key"], item["value"], now)).lastrowid
        _save_vec(conn, rid, "l1", vectors.get(("l1", i)), now)
        effects.append({"kind": "l1_upsert", "record_id": rid})
    for i, item in enumerate(plan["l2"]):
        vec = vectors.get(("l2", i))
        dup = None
        if vec:
            best = 0.80
            rows = conn.execute("""SELECT e.record_id,e.vector FROM embeddings e
                JOIN l2_events l ON l.id=e.record_id WHERE e.record_type='l2' AND l.user_id=?""", (owner,))
            for row in rows:
                try:
                    score = cosine_similarity(blob_to_vector(row[1]), vec)
                except (ValueError, ArithmeticError):
                    # Invalid existing vector is unusable, never a reason to
                    # update an arbitrary different row.
                    continue
                if score >= best:
                    dup, best = row[0], score
        if dup is not None:
            res = conn.execute("""UPDATE l2_events SET importance=MAX(importance, ?),
                use_count=COALESCE(use_count,0)+1,last_used_at=? WHERE id=? AND user_id=?""",
                               (item["importance"], now, dup, owner))
            if res.rowcount != 1:
                raise RuntimeError("duplicate_target_changed")
            effects.append({"kind": "l2_merge", "record_id": dup})
        else:
            rid = conn.execute("""INSERT INTO l2_events
                (user_id,event_time,content,entities,sentiment,tags,importance,created_at,emotion_note)
                VALUES (?, ?, ?, '[]', ?, '[]', ?, ?, '')""",
                               (owner, now, item["content"], item["sentiment"], item["importance"], now)).lastrowid
            _save_vec(conn, rid, "l2", vec, now)
            effects.append({"kind": "l2_append", "record_id": rid})
    return effects
