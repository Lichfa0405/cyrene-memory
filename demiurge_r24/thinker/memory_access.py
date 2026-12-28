"""R2.0-03 bounded read-only access to the existing business database.

Only the authenticated host supplies ``owner``, ``path`` and configured scope.
Legacy tables do not have dependable project IDs or summary-to-event foreign
keys. A new scope therefore grants explicit, owner-maintained source IDs per
stable project ID; it never infers access or provenance from text. The model's
query can only narrow that grant. No storage API that writes is imported here.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from . import evidence
from .privacy import sanitize_text

SOURCES = ("event", "l0", "l1", "l2", "task", "relationship")
_MAX_EPOCH = 253402300800
_MAX_GRANTS = 100_000
_MAX_PROJECTS = 256
_MAX_LINKS = 100_000
_MAX_REFS = 1000
_LEGACY = {"event_ids", "task_ids", "since", "until"}
_REQUIRED = {"sources", "since", "until", "projects"}
_REQUEST = {"keyword", "sources", "since", "until", "project", "refs", "from_ref", "subject"}
_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}\Z")
_REF = re.compile(r"(event|l0|l1|l2|task):([1-9][0-9]{0,18})\Z")

# All SQL identifiers and expressions below are fixed source definitions. Text
# columns are not interpreted as paths, SQL, project membership, or provenance.
# Time uses current row revision for current state, and actual event_time for L2
# when available. A NULL timestamp is deliberately outside all time scopes.
_TABLES = {
    "event": ("event_stream", "id", "created_at", "role || ': ' || content"),
    "l0": ("l0_profile", "id", "updated_at", "category || ' / ' || key || ': ' || value"),
    "l1": ("l1_working", "id", "updated_at", "key || ': ' || value"),
    "l2": ("l2_events", "id", "coalesce(event_time, created_at)", "content"),
    "task": ("tasks", "id", "updated_at", "title || ' [' || coalesce(status,'') || ']' || char(10) || coalesce(summary,'')"),
    "relationship": ("relationship_state", "NULL", "updated_at",
                     "coalesce(stage,'') || ' / recent_mood: ' || coalesce(recent_mood,'')"),
}


def _ref_kind(ref):
    if ref == "relationship:self":
        return "relationship"
    if not isinstance(ref, str):
        raise ValueError("invalid source reference")
    m = _REF.fullmatch(ref)
    if not m or int(m.group(2)) >= 2**63:
        raise ValueError("invalid source reference")
    return m.group(1)


def _strings(values, maximum, what):
    if not isinstance(values, list) or len(values) > maximum:
        raise ValueError(f"invalid {what}")
    if any(not isinstance(value, str) for value in values) or len(set(values)) != len(values):
        raise ValueError(f"invalid {what}")
    return values


def _sources(values):
    _strings(values, len(SOURCES), "sources")
    if not values or not set(values) <= set(SOURCES):
        raise ValueError("invalid sources")
    return values


def _time(value):
    # This rejects bool, NaN, +/- infinity and out-of-range values.
    if type(value) not in (int, float) or not 0 <= value < _MAX_EPOCH:
        raise ValueError("invalid epoch bounds")
    return value


def _interval(since, until):
    if _time(since) > _time(until):
        raise ValueError("invalid epoch interval")


def is_legacy_scope(scope):
    return isinstance(scope, dict) and set(scope) == _LEGACY


def validate_scope(scope):
    """Validate configuration, not a model-created grant."""
    if is_legacy_scope(scope):
        evidence.validate_scope(scope)
        return
    if not isinstance(scope, dict) or not _REQUIRED <= set(scope) <= _REQUIRED | {"links"}:
        raise ValueError("invalid memory scope fields")
    kinds = set(_sources(scope["sources"]))
    _interval(scope["since"], scope["until"])
    projects = scope["projects"]
    if not isinstance(projects, dict) or not 0 < len(projects) <= _MAX_PROJECTS:
        raise ValueError("explicit project grants required")
    total = 0
    all_refs = set()
    for project, refs in projects.items():
        if not isinstance(project, str) or not _ID.fullmatch(project):
            raise ValueError("invalid project ID")
        _strings(refs, _MAX_GRANTS, "project grant refs")
        total += len(refs)
        if total > _MAX_GRANTS or any(_ref_kind(ref) not in kinds for ref in refs):
            raise ValueError("invalid project grant refs")
        all_refs.update(refs)
    links = scope.get("links", {})
    if not isinstance(links, dict) or len(links) > _MAX_LINKS:
        raise ValueError("invalid source links")
    total = 0
    for summary, raw_refs in links.items():
        _strings(raw_refs, _MAX_LINKS, "raw links")
        total += len(raw_refs)
        if (summary not in all_refs or _ref_kind(summary) == "event" or total > _MAX_LINKS
                or any(ref not in all_refs or _ref_kind(ref) != "event" for ref in raw_refs)):
            raise ValueError("invalid source links")
    # No project membership is derived from links. A link can only be used when
    # its two endpoints are in a common granted project in the effective scope.


def scope_ui(scope):
    """Metadata for authorized host UI; never exposes granted record IDs."""
    validate_scope(scope)
    if is_legacy_scope(scope):
        kinds = [name for name in ("event", "task") if scope[name + "_ids"]]
        return {"sources": kinds, "since": scope["since"], "until": scope["until"], "projects": []}
    return {"sources": list(scope["sources"]), "since": scope["since"],
            "until": scope["until"], "projects": sorted(scope["projects"])}


def _selection(scope, request):
    """Apply only narrowing. Any broadened value is an error, not a clamp."""
    validate_scope(scope)
    if not isinstance(request, dict) or not set(request) <= _REQUEST:
        raise ValueError("invalid query fields")
    requested_sources = request.get("sources")
    kinds = scope_ui(scope)["sources"]
    if "sources" in request:
        _sources(requested_sources)
        if not set(requested_sources) <= set(kinds):
            raise ValueError("source outside authorized scope")
        kinds = requested_sources
    since = request.get("since", scope["since"])
    until = request.get("until", scope["until"])
    _interval(since, until)
    if since < scope["since"] or until > scope["until"]:
        raise ValueError("time outside authorized scope")
    project = request.get("project")
    if "project" in request and (not isinstance(project, str)
            or is_legacy_scope(scope) or project not in scope["projects"]):
        raise ValueError("project outside authorized scope")
    return kinds, since, until, project


def narrow_scope(scope, selection):
    """Freeze dashboard restrictions before iterative model queries."""
    if not isinstance(selection, dict) or not set(selection) <= {"sources", "since", "until", "project"}:
        raise ValueError("invalid run selection")
    kinds, since, until, project = _selection(scope, selection)
    if is_legacy_scope(scope):
        return {"event_ids": list(scope["event_ids"]) if "event" in kinds else [],
                "task_ids": list(scope["task_ids"]) if "task" in kinds else [],
                "since": since, "until": until}
    projects = {p: [ref for ref in refs if _ref_kind(ref) in kinds]
                for p, refs in scope["projects"].items() if project is None or p == project}
    all_refs = {ref for refs in projects.values() for ref in refs}
    links = {ref: [raw for raw in targets if raw in all_refs]
             for ref, targets in scope.get("links", {}).items() if ref in all_refs}
    result = {"sources": list(kinds), "since": since, "until": until,
              "projects": projects, "links": links}
    validate_scope(result)
    return result


def validate_request(owner, scope, request):
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("missing owner")
    _selection(scope, request)
    if "subject" in request and (not isinstance(request["subject"], str) or request["subject"] != owner):
        raise ValueError("subject outside authorized scope")
    if "keyword" in request:
        word = request["keyword"]
        if not isinstance(word, str) or len(word) > 2000 or "\x00" in word:
            raise ValueError("invalid keyword")
    if "refs" in request:
        for ref in _strings(request["refs"], _MAX_REFS, "query refs"):
            _ref_kind(ref)
    if "from_ref" in request:
        _ref_kind(request["from_ref"])
        if _ref_kind(request["from_ref"]) == "event":
            raise ValueError("raw event has no summary links")


def _project_grants(scope, project):
    if is_legacy_scope(scope):
        return {"legacy": {f"{kind}:{i}" for kind in ("event", "task") for i in scope[kind+"_ids"]}}
    return {p: set(refs) for p, refs in scope["projects"].items() if project is None or p == project}


def _test_exists(db, owner, ref, since, until):
    kind = _ref_kind(ref)
    table, id_col, time_col, _ = _TABLES[kind]
    params = [owner, since, until]
    where = f"typeof(user_id) = 'text' AND user_id COLLATE BINARY = ? AND ({time_col}) BETWEEN ? AND ?"
    if kind != "relationship":
        where += f" AND {id_col} = ?"
        params.append(int(ref.split(":", 1)[1]))
    return db.execute(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1", params).fetchone() is not None


def _linked_candidates(db, owner, scope, grants, anchor, allowed, since, until):
    if anchor not in allowed or not _test_exists(db, owner, anchor, since, until):
        return set()
    same_project = {ref for refs in grants.values() if anchor in refs for ref in refs}
    return set(scope.get("links", {}).get(anchor, [])) & same_project & allowed


def _select_sql(kind, refs, owner, since, until, keyword, max_quote):
    table, id_col, time_col, text_col = _TABLES[kind]
    # Bound all dynamic arguments; the SQL fragments are fixed definitions above.
    id_expr = "'relationship:self'" if kind == "relationship" else f"'{kind}:' || {id_col}"
    quote_expr = f"'[' || ({time_col}) || ' · {kind}] ' || ({text_col})"
    # Reject NUL before substr/length: SQLite masks text after NUL. Filter
    # individually oversized records before LIMIT, preserving smaller eligible
    # older rows without pulling unbounded amounts of text into Python.
    where = (f"typeof(user_id) = 'text' AND user_id COLLATE BINARY = ? AND ({time_col}) BETWEEN ? AND ? "
             f"AND instr({text_col}, char(0)) = 0 AND trim({text_col}) <> '' "
             f"AND length({quote_expr}) <= ?")
    args = [kind, max_quote, owner, since, until, max_quote]
    if kind != "relationship":
        where += f" AND {id_col} IN (SELECT value FROM json_each(?))"
        args.append(json.dumps([int(ref.split(":", 1)[1]) for ref in sorted(refs)]))
    if keyword:
        where += f" AND instr(lower({text_col}), lower(?)) > 0"
        args.append(keyword)
    return (f"SELECT ? AS kind, {id_expr} AS ref, ({time_col}) AS ts, "
            f"substr({quote_expr},1,?) AS quote FROM {table} WHERE {where}", args)


def _visible_link_refs(db, owner, refs, since, until, max_chars):
    """Archive only authorized, admissible link IDs, never raw text here."""
    if not refs:
        return []
    sql, args = _select_sql("event", refs, owner, since, until, "", max_chars)
    return [ref for ref, quote in db.execute(
        f"SELECT ref, quote FROM ({sql}) ORDER BY ts DESC, ref ASC LIMIT 30", args
    ) if _fits_redacted_quote(quote, max_chars)]


def _fits_redacted_quote(quote, max_chars):
    return (isinstance(quote, str) and bool(quote.strip()) and "\x00" not in quote
            and len(sanitize_text(quote)) <= max_chars)


def link_availability(path: Path, owner: str, scope: dict, refs, *,
                      max_chars, max_items=30, exclude_refs=()) -> dict[str, bool]:
    """Tell the model only whether each already-read anchor can be followed.

    The caller supplies the *delivered* anchors and remaining evidence budget,
    never an arbitrary model query. Recompute inside one read-only snapshot of
    the effective run scope, not the narrower filters used to find the anchor.
    A false value intentionally conflates missing, invalid, excluded, hidden,
    and over-budget targets. No target ID, count, or reason escapes this API.

    Simulate the same row limit, raw character admission, and redacted budget
    used when following this anchor alone. Stop at the first usable new row.
    Future changes to the DB can invalidate the hint; the actual followback
    query rechecks authorization and uses any additional requested filters.
    """
    validate_request(owner, scope, {})
    if not isinstance(refs, (list, tuple, set, frozenset)) or len(refs) > _MAX_REFS:
        raise ValueError("invalid anchor list")
    if not isinstance(exclude_refs, (list, tuple, set, frozenset)) or len(exclude_refs) > _MAX_GRANTS:
        raise ValueError("invalid exclusion list")
    for ref in (*refs, *exclude_refs):
        _ref_kind(ref)
    if type(max_chars) is not int or not 0 <= max_chars <= 1_000_000:
        raise ValueError("invalid character budget")
    if type(max_items) is not int or not 0 <= max_items <= _MAX_REFS:
        raise ValueError("invalid query limit")
    available = {ref: False for ref in refs}
    if not max_chars or not max_items or not refs or is_legacy_scope(scope) or "event" not in scope["sources"]:
        return available
    kinds, since, until, project = _selection(scope, {})
    grants = _project_grants(scope, project)
    allowed = {ref for granted in grants.values() for ref in granted if _ref_kind(ref) in kinds}
    excluded = set(exclude_refs)
    anchors = [ref for ref in available if ref in allowed and ref in scope.get("links", {})]
    if not anchors:
        return available
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        for anchor in anchors:
            targets = _linked_candidates(db, owner, scope, grants, anchor, allowed, since, until) - excluded
            if not targets:
                continue
            sql, args = _select_sql("event", targets, owner, since, until, "", max_chars)
            remaining = max_chars
            for _, _, _, quote in db.execute(
                sql + " ORDER BY ts DESC, ref ASC LIMIT ?", [*args, max_items]
            ):
                if not isinstance(quote, str) or not quote.strip() or "\x00" in quote or len(quote) > remaining:
                    continue
                remaining -= len(quote)  # same admission as query()
                # No previous row has been added to the model's evidence.
                if _fits_redacted_quote(quote, max_chars):
                    available[anchor] = True
                    break
        db.rollback()
    return available


def query(path: Path, owner: str, scope: dict, request: dict, *, limit=30,
          max_chars=12000, exclude_refs=()) -> list[dict]:
    """Return at most ``limit`` scoped material rows, newest first.

    ``max_chars`` counts quote characters; long rows that would exceed the
    remaining budget are omitted whole, not silently truncated. The count is
    material returned, not the total database match count. Oversized records
    are excluded before the row limit; further rows may be omitted by the
    cumulative budget. A caller may narrow or report insufficient evidence. Raw-source links are explicit
    server mappings; no links are inferred from a summary's words. Owner/time
    checks also apply to link endpoints. No live SQLite handles escape.
    """
    validate_request(owner, scope, request)
    if type(limit) is not int or not 0 <= limit <= _MAX_REFS:
        raise ValueError("invalid query limit")
    if type(max_chars) is not int or not 0 <= max_chars <= 1_000_000:
        raise ValueError("invalid character budget")
    if not isinstance(exclude_refs, (list, tuple, set, frozenset)) or len(exclude_refs) > _MAX_GRANTS:
        raise ValueError("invalid exclusion list")
    for ref in exclude_refs:
        _ref_kind(ref)
    excluded = set(exclude_refs)
    if not limit or not max_chars:
        return []
    kinds, since, until, project = _selection(scope, request)
    grants = _project_grants(scope, project)
    allowed = {ref for refs in grants.values() for ref in refs if _ref_kind(ref) in kinds}
    refs = allowed - excluded
    if "refs" in request:
        refs &= set(request["refs"])
    if not refs:
        return []
    keyword = request.get("keyword", "").strip()
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        if "from_ref" in request:
            # An explicitly requested target source (e.g. event) does not hide
            # the anchor summary from the authorization check. Both still obey
            # the run scope, project, owner, time and source grants.
            link_allowed = {ref for records in grants.values() for ref in records}
            refs &= _linked_candidates(db, owner, scope, grants, request["from_ref"], link_allowed, since, until)
        clauses, params = [], []
        for kind in SOURCES:
            selected = {ref for ref in refs if _ref_kind(ref) == kind}
            if selected:
                sql, args = _select_sql(kind, selected, owner, since, until, keyword, max_chars)
                clauses.append(sql)
                params.extend(args)
        if not clauses:
            return []
        sql = " UNION ALL ".join(clauses) + " ORDER BY ts DESC, ref ASC LIMIT ?"
        records = db.execute(sql, [*params, limit]).fetchall()
        result = []
        remaining = max_chars
        for kind, ref, timestamp, quote in records:
            if not isinstance(quote, str) or not quote.strip() or "\x00" in quote or len(quote) > remaining:
                continue
            version = hashlib.sha256(json.dumps([ref, timestamp, quote], ensure_ascii=False).encode("utf-8")).hexdigest()
            related = []
            if ref in scope.get("links", {}):
                targets = _linked_candidates(db, owner, scope, grants, ref, allowed, since, until)
                related = _visible_link_refs(db, owner, targets, since, until, max_chars)
            result.append({"ref": ref, "quote": quote, "version": version, "kind": kind,
                           "timestamp": timestamp, "related_refs": related})
            remaining -= len(quote)
        db.rollback()
    return result
