"""Offline host seam for tickets 01–03. No plugin, network or real legacy tools.

The fixture host, never a tool request, verifies the current Session (including
its generation) before calling verify(). This is an authentication *assumption*.
On restart the host repeats this step: bindings are durable, credentials, source
permissions and QQ publication grants are not. Only dispatch/begin/finish are
tool operations. owner_action requires a separate explicit owner UI action.
Arguments are already decoded local Python values, not a transport.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from threading import Lock
from time import monotonic

from ..binding.adapter import ChatUI
from ..schema.project_store import Actor, Session, Store
from ..sharing.gateway import Gateway
from ..writeback.service import LEGACY, PATCH, REVIEW, WriteService
from .legacy import LegacyService

CREATE = "cyrene_create_project"
BIND = "cyrene_bind_project"
UNBIND = "cyrene_unbind_project"
READ = "cyrene_read_project"
RENAME = "cyrene_rename_project"
REGISTER_REF = "cyrene_register_ref"
RESOLVE_REF = "cyrene_resolve_ref"
PREVIEW = "cyrene_preview_progress"
APPROVE = "cyrene_approve_progress"
REVOKE = "cyrene_revoke_progress"
PROGRESS = "cyrene_read_progress"
CACHED = "cyrene_cached_progress"


class VerifiedContext:
    """An opaque local capability. Only this host's registered instances work."""

    __slots__ = ()


@dataclass(frozen=True, repr=False)
class _Route:
    session: Session
    handle: object


class Wiring:
    """One synthetic owner and one exact QQ private route; disabled by default.

    The outer lock serializes context changes with the complete operation.
    Components are private and use their own inner ChatUI lock. After fork,
    reject inherited credentials *before* acquiring a possibly inherited lock.
    """

    def __init__(self, store: Store, owner: Actor, qq_main: Session, *, enabled=False,
                 trace: list[dict[str, str]] | None = None, clock=monotonic,
                 legacy: LegacyService | None = None):
        if type(store) is not Store:
            raise ValueError("expected the isolated project fixture")
        self._ui = ChatUI(store, owner)
        self._gateway = Gateway(self._ui, qq_main, enabled=enabled, clock=clock)
        self._trace = [] if trace is None else trace
        self._writer = WriteService(self._ui, trace=self._trace, enabled=enabled)
        if legacy is None:
            legacy = LegacyService(store, owner)  # no ordinary fixture: deny all
        if (type(legacy) is not LegacyService or legacy.store is not store
                or legacy.owner != owner):
            raise ValueError("legacy guard must cover the same fixture and owner")
        self._legacy = legacy
        self._owner, self._main, self._enabled = owner, qq_main, enabled
        self._routes: dict[VerifiedContext, _Route] = {}
        self._lock = Lock()
        self._pid = os.getpid()

    # Host controls. None of these names is resolved through tool dispatch.
    def _retire(self, session: Session) -> None:
        for context, route in tuple(self._routes.items()):
            if (route.session.actor == session.actor
                    and route.session.session_id == session.session_id):
                del self._routes[context]

    def verify(self, session: Session) -> VerifiedContext | None:
        """Accept exact, trusted host metadata, not a request identity or mapping."""
        if self._pid != os.getpid() or type(session) is not Session or not session.private:
            return None
        with self._lock:
            if session.actor == self._owner:
                handle = self._ui.issue(session)  # also checks the generation floor
            elif self._enabled and session == self._main:
                handle = self._gateway.issue(session)
            else:
                return None
            if handle is None:
                return None
            self._retire(session)
            context = VerifiedContext()
            self._routes[context] = _Route(session, handle)
            return context

    def rotate(self, session: Session) -> bool:
        """Advance only the designated QQ session. No grant transfers."""
        if self._pid != os.getpid():
            return False
        with self._lock:
            if not self._gateway.rotate(session):
                return False
            self._retire(self._main)
            self._main = session
            return True

    def set_enabled(self, enabled: bool) -> None:
        if self._pid != os.getpid() or type(enabled) is not bool:
            raise ValueError("expected a local boolean host switch")
        with self._lock:
            if enabled == self._enabled:
                return
            self._routes.clear()
            self._gateway.set_enabled(enabled)
            # Drop pending reviews and origin permissions, but retain the
            # ChatUI host's per-window generation floor across the switch.
            self._writer = WriteService(self._ui, trace=self._trace, enabled=enabled)
            with self._ui._lock:
                self._ui._sources.clear()
            self._enabled = enabled

    def set_source(self, project_id: str, source_ref: str, allowed: bool = True) -> bool:
        """Host-only independent permission for an exact synthetic source version."""
        if self._pid != os.getpid():
            return False
        with self._lock:
            if not self._enabled:
                return False
            self._ui.set_source(project_id, source_ref, allowed)
            return True

    def _route(self, context: VerifiedContext) -> _Route | None:
        return self._routes.get(context) if type(context) is VerifiedContext else None

    def dispatch(self, context: VerifiedContext, tool: str, /, **fields):
        """Closed allowlists: no dynamic method resolution or fallback route."""
        if (self._pid != os.getpid() or type(tool) is not str
                or any(type(key) is not str for key in fields)):
            return None
        with self._lock:
            route = self._route(context)
            if not route:
                return None
            if route.session == self._main:
                if not self._enabled or fields:
                    return None
                if tool == PROGRESS:
                    return self._gateway.read(route.handle)
                if tool == CACHED:
                    return self._gateway.cached(route.handle)
                return None
            if route.session.actor != self._owner:
                return None
            try:
                return self._owner_tool(route, tool, fields)
            except (sqlite3.Error, OSError, ValueError):
                return None  # never echo exception text, reload old data or retry

    def _owner_tool(self, route: _Route, tool: str, fields: dict):
        handle = route.handle
        # Turning off the pilot never restores the unguarded writer.
        if tool == LEGACY:
            event = {"tool": LEGACY, "handler": "reject", "decision": "unavailable"}
            try:
                self._trace.append(event)  # reserve evidence before the guard
                return self._legacy.dispatch(route.session, fields, event)
            except (MemoryError, sqlite3.Error, OSError, ValueError):
                return {"status": "unavailable"}
        if not self._enabled:
            return None
        if tool in (REVIEW, PATCH):
            return self._writer.dispatch(handle, tool, **fields)
        if tool == READ and not fields:
            return self._ui.read(handle)
        if tool == RESOLVE_REF and fields.keys() == {"ref_id"}:
            return self._ui.resolve(handle, fields["ref_id"])
        return None

    def owner_action(self, context: VerifiedContext, tool: str, /, **fields):
        """Host-only UI seam, never a tool, chat command or request flag.

        The host verifies an explicit human choice for this exact action. A
        verified owner route alone is insufficient on the tool-facing surface.
        """
        if (self._pid != os.getpid() or type(tool) is not str
                or any(type(key) is not str for key in fields)):
            return None
        with self._lock:
            route = self._route(context)
            if not route or route.session.actor != self._owner:
                return None
            try:
                return self._explicit_action(route.handle, tool, fields)
            except (sqlite3.Error, OSError, ValueError):
                return None

    def _explicit_action(self, handle: object, tool: str, fields: dict):
        # Durable revocation remains available even when the pilot is off.
        if tool == REVOKE and not fields:
            return self._gateway.revoke(handle)
        if not self._enabled:
            return None
        if tool == CREATE and fields.keys() == {"label"}:
            return self._ui.create(handle, fields["label"])
        if tool == BIND and fields.keys() == {"project_id"}:
            return self._ui.bind(handle, fields["project_id"])
        if tool == UNBIND and not fields:
            return self._ui.unbind(handle)
        if tool == RENAME and fields.keys() == {"label"}:
            return self._ui.rename(handle, fields["label"])
        if tool == REGISTER_REF and fields.keys() == {"ref_id", "source_ref"}:
            return self._ui.register_ref(handle, fields["ref_id"], fields["source_ref"])
        if tool == PREVIEW and fields.keys() in ({"progress"}, {"progress", "ttl"}):
            return self._gateway.preview(handle, fields["progress"], ttl=fields.get("ttl", 300))
        if tool == APPROVE and fields.keys() == {"preview"}:
            return self._gateway.approve(handle, fields["preview"])
        return None

    def begin(self, context: VerifiedContext, /, **unexpected) -> object | None:
        """Queue only an opaque, one-shot QQ request. No body or selector."""
        if self._pid != os.getpid() or unexpected:
            return None
        with self._lock:
            route = self._route(context)
            if not self._enabled or not route or route.session != self._main:
                return None
            return self._gateway.begin(route.handle)

    def finish(self, context: VerifiedContext, token: object, /, **unexpected) -> dict | None:
        """The common Gateway emit is the final synchronous mock handoff.

        Like read/cached, this constructs the QQ result inside the store's
        serialized final recheck, not in a subsequent queue or network send.
        """
        if self._pid != os.getpid() or unexpected:
            return None
        with self._lock:
            route = self._route(context)
            if not self._enabled or not route or route.session != self._main:
                return None
            return self._gateway.finish(route.handle, token)
