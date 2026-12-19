"""Ticket 01: in-process ChatUI simulation, not authentication or an LLM tool."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from uuid import uuid4

from ..schema.project_store import Actor, Project, Session, Store, _token


@dataclass(frozen=True, repr=False)
class OwnerView:
    project_id: str
    label: str
    revision: int
    progress: str | None
    blocker: str | None
    next_step: str | None
    deadline: str | None
    reference_ids: tuple[str, ...]


class ChatUI:
    """One trusted, synthetic host for one verified owner.

    issue and set_source are *host controls*. Neither is a request operation.
    The immutable owner scopes both the route registry and the source grants.
    """

    def __init__(self, store: Store, owner: Actor):
        if type(owner) is not Actor:
            raise ValueError("a verified fixture owner is required")
        self._store = store
        self._owner = owner
        self._routes: dict[object, Session] = {}
        self._active: dict[str, object] = {}
        self._sources: set[tuple[str, str]] = set()
        self._lock = Lock()

    def issue(self, session: Session) -> object | None:
        """Host vouches for a current route, never for a client-supplied identity."""
        if type(session) is not Session or not session.private or session.actor != self._owner:
            return None
        with self._lock:
            previous = self._active.get(session.session_id)
            if previous is not None:
                if session.generation < self._routes[previous].generation:
                    return None
                del self._routes[previous]
            handle = object()
            self._active[session.session_id] = handle
            self._routes[handle] = session
            return handle

    def set_source(self, project_id: str, source_ref: str, allowed: bool = True) -> None:
        """Simulate origin permission for this owner, project and exact version token."""
        Project(self._owner, project_id)  # same validation as the store
        if not _token(source_ref) or type(allowed) is not bool:
            raise ValueError("invalid synthetic source grant")
        with self._lock:
            grant = (project_id, source_ref)
            if allowed:
                self._sources.add(grant)
            else:
                self._sources.discard(grant)

    def _session(self, handle: object) -> Session | None:
        # Even an equal Session, a route string or an object from another host
        # is not an issued handle. No user-provided hashing/equality hooks.
        return self._routes.get(handle) if type(handle) is object else None

    def create(self, handle: object, label: str) -> str | None:
        with self._lock:
            if not self._session(handle):
                return None
            project = Project(self._owner, uuid4().hex)
            result = self._store.create(self._owner, project, label)
            return project.project_id if result == "updated" else None

    def bind(self, handle: object, project_id: str) -> str:
        with self._lock:
            session = self._session(handle)
            if not session:
                return "not_found"
            try:
                project = Project(self._owner, project_id)
            except ValueError:
                return "not_found"
            return self._store.bind(session, project)

    def unbind(self, handle: object) -> str:
        with self._lock:
            session = self._session(handle)
            return self._store.unbind(session) if session else "not_found"

    def rename(self, handle: object, label: str) -> str:
        with self._lock:
            session = self._session(handle)
            return self._store.rename(session, label) if session else "not_found"

    def register_ref(self, handle: object, ref_id: str, source_ref: str) -> str:
        with self._lock:
            session = self._session(handle)
            details = self._store._bound_details(session) if session else None
            if not details or not _token(source_ref):
                return "not_found"
            project_id, _, state, _ = details
            if (project_id, source_ref) not in self._sources:
                return "not_found"
            return self._store.add_ref(
                session, ref_id, source_ref, expected_binding_id=state._binding_id
            )

    def read(self, handle: object) -> OwnerView | None:
        with self._lock:
            session = self._session(handle)
            details = self._store._bound_details(session) if session else None
            if not details:
                return None
            project_id, label, state, refs = details
            visible = tuple(r for r, source in refs if (project_id, source) in self._sources)
            return OwnerView(project_id, label, state.revision, state.progress,
                             state.blocker, state.next_step, state.deadline, visible)

    def resolve(self, handle: object, ref_id: str) -> str | None:
        """Return only a permitted opaque fixture token, never open a file or URL."""
        with self._lock:
            session = self._session(handle)
            details = self._store._bound_details(session) if session and _token(ref_id) else None
            if not details:
                return None
            project_id, _, _, refs = details
            return next((source for r, source in refs
                         if r == ref_id and (project_id, source) in self._sources), None)
