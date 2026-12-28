"""Thin, read-only adapter to the existing Thinker evidence readers.

The host must construct the adapter from trusted configuration and a trusted
filesystem. Existing reader transactions are per call, not a run-wide snapshot.
No database connection or writable storage interface is exposed.
"""

from __future__ import annotations

import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

if "." in __package__:
    from ..thinker import evidence, memory_access
else:
    from thinker import evidence, memory_access

from .contracts import (
    BoundScope,
    MaterialInvalid,
    MemoryUnavailable,
    QueryResult,
    filter_rows,
    project_rows,
)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class SqliteMemoryPort:
    """A capability bound to an owner, database path and run scope."""

    _path: Path
    _binding: BoundScope

    def __init__(self, path: Path | str, owner: str, scope: dict) -> None:
        binding = BoundScope(owner, scope)
        # Resolve once so a later chdir or repointed configuration symlink
        # cannot silently rebind an existing capability.
        try:
            resolved = Path(path).resolve()
        except (OSError, RuntimeError, ValueError, TypeError):
            raise MemoryUnavailable() from None
        object.__setattr__(self, "_path", resolved)
        object.__setattr__(self, "_binding", binding)

    def _read_path(self) -> Path:
        # Check even for the existing reader's empty-result fast paths, which
        # otherwise could mask a missing store. Do not create directories,
        # database files, schema or a fallback database on errors.
        try:
            actual = self._path.resolve(strict=True)
            if actual != self._path or not stat.S_ISREG(actual.stat().st_mode):
                raise MemoryUnavailable()
        except (OSError, RuntimeError):
            raise MemoryUnavailable() from None
        return actual

    def query(
        self, request: dict, *, limit: int = 30, max_chars: int = 12000,
        exclude_refs=(),
    ) -> list[dict]:
        return list(self.query_with_stats(
            request, limit=limit, max_chars=max_chars, exclude_refs=exclude_refs,
        ).rows)

    def query_with_stats(
        self, request: dict, *, limit: int = 30, max_chars: int = 12000,
        exclude_refs=(),
    ) -> QueryResult:
        """One bounded read; retain safe admission count before redaction."""
        safe_request, excludes = self._binding.prepare_query(
            request, limit, max_chars, exclude_refs
        )
        path = self._read_path()
        try:
            rows = memory_access.query(
                path, self._binding.owner, self._binding.scope(), safe_request,
                limit=limit, max_chars=max_chars, exclude_refs=excludes,
            )
            return project_rows(rows, limit=limit, max_chars=max_chars)
        except (OSError, sqlite3.Error):
            # Original errors can include database paths or raw values.
            raise MemoryUnavailable() from None
        except (ValueError, TypeError, RecursionError):
            raise MaterialInvalid() from None

    def link_availability(
        self, refs, *, max_chars: int, max_items: int = 30, exclude_refs=(),
    ) -> dict[str, bool]:
        anchors, excludes = self._binding.prepare_links(
            refs, max_chars, max_items, exclude_refs
        )
        path = self._read_path()
        try:
            return memory_access.link_availability(
                path, self._binding.owner, self._binding.scope(), anchors,
                max_chars=max_chars, max_items=max_items, exclude_refs=excludes,
            )
        except (OSError, sqlite3.Error):
            raise MemoryUnavailable() from None
        except (ValueError, TypeError, RecursionError):
            raise MaterialInvalid() from None

    def snapshot(self, selection: dict | None = None) -> list[dict]:
        scope = self._binding.prepare_snapshot(selection)
        path = self._read_path()
        try:
            # The legacy reader owns chronological ordering, formatting and
            # version calculation. Do not substitute query() for snapshot().
            return filter_rows(evidence.snapshot(path, self._binding.owner, scope))
        except (OSError, sqlite3.Error):
            raise MemoryUnavailable() from None
        except (ValueError, TypeError, RecursionError):
            raise MaterialInvalid() from None
