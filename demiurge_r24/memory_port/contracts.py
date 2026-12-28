"""Candidate read-only application port; trusted host binds authority once.

The current thinker validators remain authoritative. This module adds a
narrowing-only entry boundary and a sanitized result/error contract; it has
no SQL, database paths, host SDKs, or write operations.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

if "." in __package__:
    from ..thinker import memory_access
    from ..thinker.privacy import sanitize_payload
else:
    from thinker import memory_access
    from thinker.privacy import sanitize_payload


class PortError(ValueError):
    """Stable public reason without raw data, path, or underlying exception text."""

    def __init__(self) -> None:
        super().__init__(self.code)

    code = "memory_error"


class AccessDenied(PortError):
    """Malformed input or attempted expansion of the bound grant."""

    code = "access_denied"


class MemoryUnavailable(PortError):
    """Storage cannot be accessed; no fallback or automatic domain expansion."""

    code = "memory_unavailable"


class MaterialInvalid(PortError):
    """Source evidence cannot be safely decoded or represented."""

    code = "material_invalid"


@dataclass(frozen=True, slots=True, init=False)
class QueryResult:
    """Safe evidence and pre-redaction admission count from the same read.

    ``matched`` is exactly the old ``len(memory_access.query(...))``. It is
    not a database-wide hit count and contains no rejected/hidden row detail.
    Stored rows are detached; each access returns a new tuple of dictionaries.
    """

    matched: int
    _rows_json: str = field(repr=False)

    def __init__(self, rows: list[dict] | tuple[dict, ...], matched: int) -> None:
        if type(matched) is not int or not len(rows) <= matched <= 1000:
            raise MaterialInvalid()
        try:
            payload = json.dumps(rows, ensure_ascii=False, allow_nan=False)
            payload.encode("utf-8")
        except (ValueError, TypeError, RecursionError):
            raise MaterialInvalid() from None
        object.__setattr__(self, "matched", matched)
        object.__setattr__(self, "_rows_json", payload)

    @property
    def rows(self) -> tuple[dict, ...]:
        return tuple(json.loads(self._rows_json))


@runtime_checkable
class MemoryPort(Protocol):
    """Synchronous reads; each call may have a distinct database snapshot.

    Empty rows are not proof of absence. The legacy store deliberately
    conflates filtered, absent and oversized material; link hints are not
    promises that a later lookup will succeed.
    """

    def query(
        self, request: dict, *, limit: int = 30, max_chars: int = 12000,
        exclude_refs: tuple[str, ...] = (),
    ) -> list[dict]: ...

    def query_with_stats(
        self, request: dict, *, limit: int = 30, max_chars: int = 12000,
        exclude_refs: tuple[str, ...] = (),
    ) -> QueryResult: ...

    def link_availability(
        self, refs: tuple[str, ...] | list[str], *, max_chars: int,
        max_items: int = 30, exclude_refs: tuple[str, ...] = (),
    ) -> dict[str, bool]: ...

    def snapshot(self, selection: dict | None = None) -> list[dict]: ...


def _plain_copy(value):
    """Detach JSON-shaped authority/request data without coercing invalid input."""
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise AccessDenied()
        for key in value:
            key.encode("utf-8")
        return {key: _plain_copy(item) for key, item in value.items()}
    if type(value) is list:
        return [_plain_copy(item) for item in value]
    if type(value) is str:
        value.encode("utf-8")  # Reject lone surrogates before SQLite work.
        return value
    if value is None or type(value) in (bool, int, float):
        return value
    raise AccessDenied()


def _checked_copy(value):
    try:
        return _plain_copy(value)
    except (RecursionError, RuntimeError, TypeError, ValueError):
        raise AccessDenied() from None


def _budgets(limit: int, max_chars: int) -> None:
    # Same bounds as the existing query/link_availability functions.
    if type(limit) is not int or not 0 <= limit <= 1000:
        raise AccessDenied()
    if type(max_chars) is not int or not 0 <= max_chars <= 1_000_000:
        raise AccessDenied()


def _refs(values, maximum: int) -> tuple[str, ...]:
    if type(values) not in (list, tuple, set, frozenset) or len(values) > maximum:
        raise AccessDenied()
    try:
        result = tuple(values)
        if len(result) > maximum:
            raise AccessDenied()
        for ref in result:
            if type(ref) is not str:
                raise AccessDenied()
            memory_access._ref_kind(ref)
        return result
    except (RuntimeError, ValueError, TypeError):
        raise AccessDenied() from None


def _granted(scope: dict, request: dict) -> tuple[set[str], set[str]]:
    """Reuse current selection and project grants, not a new source policy."""
    kinds, _, _, project = memory_access._selection(scope, request)
    grants = memory_access._project_grants(scope, project)
    all_refs = {ref for group in grants.values() for ref in group}
    selected = {ref for ref in all_refs if memory_access._ref_kind(ref) in kinds}
    # A followback may select event targets without removing its summary anchor.
    return selected, all_refs


@dataclass(frozen=True, slots=True, init=False)
class BoundScope:
    """Immutable, server-supplied authority shared by both port candidates.

    Every storage operation receives fresh decoded data, never the original
    mutable config or a reference that can mutate this binding.
    """

    owner: str = field(repr=False)
    _scope_json: str = field(repr=False)

    def __init__(self, owner: str, scope: dict) -> None:
        if type(owner) is not str or not owner.strip():
            raise AccessDenied()
        value = _checked_copy(scope)
        try:
            owner.encode("utf-8")
            memory_access.validate_scope(value)
            serialized = json.dumps(value, ensure_ascii=True, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            raise AccessDenied() from None
        object.__setattr__(self, "owner", owner)
        object.__setattr__(self, "_scope_json", serialized)

    def scope(self) -> dict:
        """Return a fresh local copy for trusted adapter delegation."""
        return json.loads(self._scope_json)

    def _validate_query(self, scope: dict, request: dict) -> None:
        memory_access.validate_request(self.owner, scope, request)
        selected, anchors = _granted(scope, request)
        # Old direct query silently filters explicit out-of-grant IDs. At the
        # application boundary match Retrieval's stricter request rejection.
        if "refs" in request and not set(request["refs"]).issubset(selected):
            raise AccessDenied()
        if "from_ref" in request and request["from_ref"] not in anchors:
            raise AccessDenied()

    def prepare_query(
        self, request: dict, limit: int, max_chars: int, exclude_refs,
    ) -> tuple[dict, tuple[str, ...]]:
        _budgets(limit, max_chars)
        excluded = _refs(exclude_refs, 100_000)
        copied = _checked_copy(request)
        scope = self.scope()
        try:
            self._validate_query(scope, copied)
            safe = sanitize_payload(copied)
            # Redaction may alter a credential-shaped identifier. Never
            # silently rebind the request to another authorized identity.
            if (set(safe) != set(copied)
                    or any(safe[key] != copied[key] for key in copied if key != "keyword")):
                raise AccessDenied()
            self._validate_query(scope, safe)
        except (ValueError, TypeError, RecursionError):
            raise AccessDenied() from None
        return safe, excluded

    def prepare_links(
        self, refs, max_chars: int, max_items: int, exclude_refs,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        _budgets(max_items, max_chars)
        anchors = _refs(refs, 1000)
        excluded = _refs(exclude_refs, 100_000)
        scope = self.scope()
        selected, _ = _granted(scope, {})
        if not set(anchors).issubset(selected):
            raise AccessDenied()
        return anchors, excluded

    def prepare_snapshot(self, selection: dict | None) -> dict:
        """Retain the legacy explicit-ID snapshot without a new SQL implementation.

        A modern grant uses query instead. A snapshot selection is either an
        existing narrow_scope filter or a fully explicit, smaller legacy scope.
        No caller can replace the binding with a different grant.
        """
        scope = self.scope()
        if not memory_access.is_legacy_scope(scope):
            raise AccessDenied()
        if selection is None:
            return scope
        copied = _checked_copy(selection)
        try:
            if memory_access.is_legacy_scope(copied):
                memory_access.validate_scope(copied)
                if (copied["since"] < scope["since"] or copied["until"] > scope["until"]
                        or any(not set(copied[key]).issubset(scope[key])
                               for key in ("event_ids", "task_ids"))):
                    raise AccessDenied()
                return copied
            return memory_access.narrow_scope(scope, copied)
        except (ValueError, TypeError, RecursionError):
            raise AccessDenied() from None


def filter_rows(
    rows: list[dict], *, limit: int | None = None, max_chars: int | None = None,
) -> list[dict]:
    """Detach and redact evidence, keeping existing ordered refs and versions.

    The legacy query first charges the raw character budget; like Retrieval,
    we also charge the resulting redacted quote (replacement can grow). No
    additional data is loaded to replace skipped rows. Snapshot has its own
    historic count and per-quote validation, so it passes neither budget.
    """
    output = []
    seen = set()
    remaining = max_chars
    try:
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("quote"), str):
                raise MaterialInvalid()
            ref = row["ref"]
            version = row["version"]
            memory_access._ref_kind(ref)
            if not isinstance(version, str) or not version:
                raise MaterialInvalid()
            safe = sanitize_payload(row)
            _plain_copy(safe)  # Reject malformed Unicode before delivery.
            # Identity/version metadata is provenance, never a redaction target.
            # Reject rather than silently rewrite a reference or version.
            if safe["ref"] != ref or safe["version"] != version:
                raise MaterialInvalid()
            if ref in seen:
                continue
            size = len(safe["quote"])
            if remaining is not None and size > remaining:
                continue
            if limit is not None and len(output) >= limit:
                break
            output.append(safe)
            seen.add(ref)
            if remaining is not None:
                remaining -= size
    except (ValueError, TypeError, KeyError, RecursionError):
        raise MaterialInvalid() from None
    return output


def project_rows(
    rows: list[dict], *, limit: int, max_chars: int,
) -> QueryResult:
    """Project one scoped reader result; no second query or raw text escapes.

    Consumers that replicate Retrieval's decisions must use ``matched`` for
    its old match metric and zero-hit recovery predicate, and use ``rows``
    only for evidence delivery. A redaction-budget omission is not a miss.
    """
    matched = len(rows)
    safe = filter_rows(rows, limit=limit, max_chars=max_chars)
    return QueryResult(safe, matched)
