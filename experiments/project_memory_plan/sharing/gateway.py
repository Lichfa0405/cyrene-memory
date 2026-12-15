"""Ticket 02: offline, single-owner, single-publication QQ progress relay.

The fixture host, not a request or a model, vouches for the exact ChatUI owner
and designated QQ main private session when constructing the gateway. Only
issue(), rotate() and set_enabled() change host routing. No login, transport,
source lookup, history injection or credential persistence is implemented.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from time import monotonic
from typing import NamedTuple

from ..binding.adapter import ChatUI
from ..policy.share_policy import safe_sample
from ..schema.project_store import Project, PublicationStamp, Session, Snapshot

_ABSENT = object()
_UNAVAILABLE = (sqlite3.Error, OSError, ValueError)


class Preview(NamedTuple):
    """Owner-only, immutable display. Reconstructing these fields grants nothing."""

    project_id: str
    revision: int
    progress: str
    recipient: Session
    expires_at: float

    def __repr__(self):
        return "<owner preview>"


@dataclass(frozen=True, repr=False)
class _Review:
    handle: object
    preview: Preview
    snapshot: Snapshot


@dataclass(frozen=True, repr=False)
class _Grant:
    source_handle: object
    project: Project
    stamp: PublicationStamp
    expires_at: float


def _provider(namespace: str, provider: str) -> bool:
    parts = namespace.split(":")
    return (len(parts) == 4 and parts[0] == provider
            and all(s and s == s.strip() for s in parts))


class Gateway:
    """One synthetic link. All operations share the #01 host's route lock.

    After a restart, even a newly verified QQ route needs a fresh owner
    preview and approval. A durable event cannot restore host credentials.
    """

    def __init__(self, ui: ChatUI, qq_main: Session, *, enabled=False, clock=monotonic):
        if (type(ui) is not ChatUI or not _provider(ui._owner.namespace, "chatui")
                or type(qq_main) is not Session or not qq_main.private
                or not _provider(qq_main.actor.namespace, "qq")
                or type(enabled) is not bool or not callable(clock)):
            raise ValueError("expected a verified ChatUI to QQ main private fixture")
        self._ui, self._store = ui, ui._store
        self._main, self._enabled, self._clock = qq_main, enabled, clock
        self._qq: object | None = None
        self._review: _Review | None = None
        self._grant: _Grant | None = None
        # Local pointers only: never put progress, a draft or a response here.
        self._cache: int | None = None
        self._pending: dict[object, int] = {}

    def _clear_requests(self):
        self._review = None
        self._cache = None
        self._pending.clear()

    def set_enabled(self, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise ValueError("expected a boolean switch")
        with self._ui._lock:
            self._enabled = enabled
            if not enabled:
                self._qq = self._grant = None
                self._clear_requests()

    def rotate(self, session: Session) -> bool:
        """Host advances this exact route. No downgrade or account substitution."""
        with self._ui._lock:
            if (type(session) is not Session or not session.private
                    or session.actor != self._main.actor or session.session_id != self._main.session_id
                    or session.generation <= self._main.generation):
                return False
            self._main = session
            self._qq = self._grant = None
            self._clear_requests()
            return True

    def issue(self, session: Session) -> object | None:
        """Host control: reissuing the same verified route retires old requests."""
        with self._ui._lock:
            if not self._enabled or type(session) is not Session or session != self._main:
                return None
            if self._qq is not None:
                self._clear_requests()
            self._qq = object()
            return self._qq

    def preview(self, handle: object, approved_progress: str, *, ttl=300) -> Preview | None:
        """Review an independent public sentence, never an automatic summary."""
        with self._ui._lock:
            session = self._ui._session(handle)
            if (not self._enabled or not session or not safe_sample(approved_progress)
                    or type(ttl) is not int or not 1 <= ttl <= 86400):
                return None
            try:
                details = self._store._bound_details(session)
            except _UNAVAILABLE:
                return None
            if not details:
                return None
            project_id, label, snapshot, _ = details
            if (not snapshot.progress or (self._grant and project_id != self._grant.project.project_id)
                    or any(v.casefold() in approved_progress.casefold() for v in (label, project_id))):
                return None
            view = Preview(project_id, snapshot.revision, approved_progress,
                           self._main, self._clock() + ttl)
            self._review = _Review(handle, view, snapshot)
            return view

    def approve(self, handle: object, preview: Preview) -> str:
        """Consume the exact preview; the store compares binding, revision and event."""
        with self._ui._lock:
            session, review = self._ui._session(handle), self._review
            if not self._enabled or not session:
                return "not_found"
            if not review or review.handle is not handle or review.preview is not preview:
                return "conflict"
            self._review = None
            if preview.recipient != self._main or not self._clock() < preview.expires_at:
                return "conflict"
            project = Project(self._ui._owner, preview.project_id)
            try:
                status, stamp = self._store._publish(
                    session, review.snapshot, self._main, preview.progress
                )
            except _UNAVAILABLE:
                return "unavailable"
            if status == "updated" and stamp is not None:
                self._clear_requests()
                self._grant = _Grant(handle, project, stamp, preview.expires_at)
            return status

    def revoke(self, handle: object) -> str:
        """Any owner window bound to the same project may revoke, even if off."""
        with self._ui._lock:
            session = self._ui._session(handle)
            if not session:
                return "not_found"
            try:
                details = self._store._bound_details(session)
                if not details:
                    return "not_found"
                project = Project(self._ui._owner, details[0])
                if self._grant and self._grant.project != project:
                    return "not_found"
                if self._review and self._review.preview.project_id != project.project_id:
                    return "not_found"
                status = self._store.revoke(session, self._main, expected_project=project)
                if status in ("updated", "unchanged"):
                    self._grant = None
                    self._clear_requests()
                return status
            except _UNAVAILABLE:
                # Never claim durable revocation on an outage. Retire local access.
                self._grant = None
                self._clear_requests()
                return "unavailable"

    def _live(self, qq: object) -> _Grant | None:
        grant = self._grant
        if (not self._enabled or qq is None or qq is not self._qq or not grant
                or not self._ui._session(grant.source_handle)
                or not self._clock() < grant.expires_at):
            return None
        return grant

    def begin(self, qq: object) -> object | None:
        """A one-shot queue handle. No body is loaded or captured."""
        with self._ui._lock:
            grant = self._live(qq)
            if not grant or len(self._pending) >= 256:
                return None
            try:
                current = self._store._prepare_shared(self._main, grant.project)
            except _UNAVAILABLE:
                return None
            if current != grant.stamp or self._live(qq) is None:
                return None
            token = object()
            self._pending[token] = grant.stamp.event_id
            return token

    def _deliver(self, qq: object, grant: _Grant | None, event_id: int | None) -> dict[str, str] | None:
        """Called under the route lock. Revalidate even on cache hits and retries."""
        if not grant or event_id != grant.stamp.event_id:
            return None

        def emit(text):
            # The database write lock may have waited past expiry. This local
            # dict construction is the simulated handoff, not a queue for later.
            if self._live(qq) is not grant or not safe_sample(text):
                return None
            return {"progress": text}

        try:
            result = self._store._deliver_shared(self._main, grant.project, grant.stamp, emit)
        except _UNAVAILABLE:
            return None
        if result is not None:
            self._cache = event_id
        return result

    def read(self, qq: object, *, ref_id=_ABSENT, inject=False) -> dict[str, str] | None:
        """The only QQ tool result. Reject all selectors and injection requests."""
        if ref_id is not _ABSENT or inject is not False:
            return None
        with self._ui._lock:
            grant = self._live(qq)
            return self._deliver(qq, grant, grant.stamp.event_id if grant else None)

    def cached(self, qq: object) -> dict[str, str] | None:
        with self._ui._lock:
            return self._deliver(qq, self._live(qq), self._cache)

    def finish(self, qq: object, token: object) -> dict[str, str] | None:
        with self._ui._lock:
            grant = self._live(qq)
            if not grant or type(token) is not object:
                return None
            # A wrong route cannot consume another caller's request. A valid
            # attempt consumes it even on a storage failure or stale event.
            return self._deliver(qq, grant, self._pending.pop(token, None))
