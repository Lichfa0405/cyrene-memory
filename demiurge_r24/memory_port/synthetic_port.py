"""Database-free fixture adapter for the MemoryPort candidate.

This implementation exists for contract tests and examples only. It has no
means of authenticating a real owner, resolving a live path or obtaining a
production grant. Fixture rows describe the already-projected source text.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

if "." in __package__:
    from ..thinker import memory_access
    from ..thinker.privacy import sanitize_text
else:
    from thinker import memory_access
    from thinker.privacy import sanitize_text

from .contracts import BoundScope, MaterialInvalid, QueryResult, filter_rows, project_rows

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True, slots=True)
class FixtureRecord:
    """A synthetic row at the storage projection boundary.

    `text` excludes the leading timestamp / source-kind prefix. For legacy
    snapshot tests, provide the original event (role, content) or task
    (title, status, summary) fields in `legacy_fields` as well.
    """

    owner: str
    ref: str
    timestamp: int | float
    text: str
    legacy_fields: tuple[str, ...] = ()

    def __post_init__(self):
        if (type(self.owner) is not str or not self.owner.strip()
                or type(self.ref) is not str or type(self.text) is not str):
            raise MaterialInvalid()
        try:
            memory_access._ref_kind(self.ref)
            memory_access._time(self.timestamp)
        except ValueError:
            raise MaterialInvalid() from None
        fields = self.legacy_fields
        if (type(fields) is not tuple or any(type(value) is not str for value in fields)):
            raise MaterialInvalid()
        try:
            for value in (self.owner, self.ref, self.text, *fields):
                value.encode("utf-8")
        except UnicodeError:
            raise MaterialInvalid() from None

    @property
    def kind(self) -> str:
        return memory_access._ref_kind(self.ref)

    @property
    def quote(self) -> str:
        return f"[{self.timestamp} · {self.kind}] {self.text}"


def _version(values: list) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True, init=False, repr=False)
class SyntheticMemoryPort:
    """Immutable fake evidence source. Not an authorization service."""

    _bound: BoundScope
    _records: tuple[FixtureRecord, ...]

    def __init__(self, owner: str, scope: dict, records):
        bound = BoundScope(owner, scope)
        if type(records) not in (list, tuple):
            raise MaterialInvalid()
        rows = tuple(records)
        if any(type(row) is not FixtureRecord for row in rows):
            raise MaterialInvalid()
        keys = [(row.owner, row.ref) for row in rows]
        if len(set(keys)) != len(keys):
            raise MaterialInvalid()
        object.__setattr__(self, "_bound", bound)
        object.__setattr__(self, "_records", rows)

    def _select(self, refs, since, until, keyword="", max_chars=1_000_000):
        """Mimic legacy row admission/order for a small projected fixture.

        SQLite's default lower() is ASCII-only and trim() removes spaces,
        so the fake uses those semantics rather than Unicode casefold/strip.
        """
        keyword = keyword.translate(_ASCII_LOWER)
        rows = [
            row for row in self._records
            if row.owner == self._bound.owner and row.ref in refs
            and since <= row.timestamp <= until
            and row.text.strip(" ") and "\x00" not in row.text
            and len(row.quote) <= max_chars
            and keyword in row.text.translate(_ASCII_LOWER)
        ]
        return sorted(rows, key=lambda row: (-row.timestamp, row.ref))

    def _linked(self, scope, grants, anchor, allowed, since, until):
        """Fixture-only implementation of explicit, same-project source links."""
        if anchor not in allowed or not any(
            row.owner == self._bound.owner and row.ref == anchor
            and since <= row.timestamp <= until for row in self._records
        ):
            return set()
        same_project = {ref for refs in grants.values() if anchor in refs for ref in refs}
        return set(scope.get("links", {}).get(anchor, ())) & same_project & allowed

    def query(self, request: dict, *, limit=30, max_chars=12000, exclude_refs=()) -> list[dict]:
        return list(self.query_with_stats(
            request, limit=limit, max_chars=max_chars, exclude_refs=exclude_refs,
        ).rows)

    def query_with_stats(
        self, request: dict, *, limit=30, max_chars=12000, exclude_refs=(),
    ) -> QueryResult:
        request, excludes = self._bound.prepare_query(request, limit, max_chars, exclude_refs)
        if not limit or not max_chars:
            return QueryResult((), 0)
        scope = self._bound.scope()
        kinds, since, until, project = memory_access._selection(scope, request)
        grants = memory_access._project_grants(scope, project)
        allowed = {
            ref for refs in grants.values() for ref in refs
            if memory_access._ref_kind(ref) in kinds
        }
        selected = allowed - set(excludes)
        if "refs" in request:
            selected &= set(request["refs"])
        if "from_ref" in request:
            granted = {ref for refs in grants.values() for ref in refs}
            selected &= self._linked(
                scope, grants, request["from_ref"], granted, since, until,
            )
        rows = self._select(selected, since, until, request.get("keyword", "").strip(), max_chars)
        result = []
        remaining = max_chars
        for row in rows[:limit]:
            quote = row.quote
            if not quote.strip() or len(quote) > remaining:
                continue
            related = []
            if row.ref in scope.get("links", {}):
                targets = self._linked(scope, grants, row.ref, allowed, since, until)
                related = [
                    raw.ref for raw in self._select(targets, since, until, max_chars=max_chars)[:30]
                    if len(sanitize_text(raw.quote)) <= max_chars
                ]
            result.append({
                "ref": row.ref,
                "quote": quote,
                "version": _version([row.ref, row.timestamp, quote]),
                "kind": row.kind,
                "timestamp": row.timestamp,
                "related_refs": related,
            })
            remaining -= len(quote)
        return project_rows(result, limit=limit, max_chars=max_chars)

    def link_availability(
        self, refs, *, max_chars, max_items=30, exclude_refs=(),
    ) -> dict[str, bool]:
        refs, excludes = self._bound.prepare_links(refs, max_chars, max_items, exclude_refs)
        available = dict.fromkeys(refs, False)
        scope = self._bound.scope()
        if (not max_chars or not max_items or not refs
                or memory_access.is_legacy_scope(scope) or "event" not in scope["sources"]):
            return available
        kinds, since, until, project = memory_access._selection(scope, {})
        grants = memory_access._project_grants(scope, project)
        allowed = {
            ref for grant in grants.values() for ref in grant
            if memory_access._ref_kind(ref) in kinds
        }
        for anchor in refs:
            targets = self._linked(scope, grants, anchor, allowed, since, until) - set(excludes)
            remaining = max_chars
            for row in self._select(targets, since, until, max_chars=max_chars)[:max_items]:
                quote = row.quote
                if not quote.strip() or len(quote) > remaining:
                    continue
                remaining -= len(quote)
                if len(sanitize_text(quote)) <= max_chars:
                    available[anchor] = True
                    break
        return available

    def snapshot(self, selection: dict | None = None) -> list[dict]:
        scope = self._bound.prepare_snapshot(selection)
        selected = {
            f"{kind}:{number}" for kind in ("event", "task") for number in scope[kind + "_ids"]
        }
        result = []
        # Legacy snapshot preserves older chronological order, unlike query().
        rows = sorted(self._records, key=lambda row: (row.timestamp, row.ref))
        for row in rows:
            if (row.owner != self._bound.owner or row.ref not in selected
                    or not scope["since"] <= row.timestamp <= scope["until"]):
                continue
            fields = row.legacy_fields
            if row.kind == "event":
                if len(fields) != 2:
                    raise MaterialInvalid()
                label, content = fields
                if not content.strip():
                    continue
                quote = f"[{row.timestamp} · {label}] {content}"
            else:
                if len(fields) != 3:
                    raise MaterialInvalid()
                title, label, summary = fields
                quote = f"[{row.timestamp} · {label}] {title}\n{summary}"
            if len(quote) > 2000 or len(label) > 64:
                raise MaterialInvalid()
            result.append({
                "ref": row.ref,
                "quote": quote,
                "version": _version([row.ref, row.timestamp, *fields]),
            })
        return filter_rows(result)
