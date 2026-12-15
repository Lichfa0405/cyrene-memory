"""Offline SQLite fixture. The caller must authenticate all routes and approvals.

No model, network, host, plugin, legacy database or document retrieval is used.
An Actor or Session is a trusted host input for a simulation, NOT a credential.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from uuid import uuid4


def _valid(value, limit=256):
    return (type(value) is str and 0 < len(value) <= limit
            and value == value.strip() and value.isprintable())


def _token(value):
    return _valid(value, 96) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_-]*", value)


@dataclass(frozen=True, repr=False)
class Actor:
    # namespace includes provider, adapter instance, workspace and bot account;
    # account is the verified subject in this namespace, not a chat nickname.
    namespace: str
    account: str

    def __post_init__(self):
        if not (_valid(self.namespace) and _valid(self.account)):
            raise ValueError("missing or malformed trusted principal")


@dataclass(frozen=True, repr=False)
class Session:
    actor: Actor
    session_id: str
    generation: int = 1
    private: bool = True

    def __post_init__(self):
        if not (type(self.actor) is Actor and _valid(self.session_id)
                and type(self.generation) is int and 1 <= self.generation < 2**63
                and type(self.private) is bool):
            raise ValueError("missing or malformed trusted session")

    @property
    def key(self):
        # Keep host generation distinct without separator ambiguity.
        route = json.dumps([self.session_id, self.generation], separators=(",", ":"))
        return self.actor.namespace, self.actor.account, route


@dataclass(frozen=True, repr=False)
class Project:
    owner: Actor
    project_id: str

    def __post_init__(self):
        if type(self.owner) is not Actor or not _valid(self.project_id, 96):
            raise ValueError("invalid project identity")

    @property
    def key(self):
        return self.owner.namespace, self.owner.account, self.project_id


@dataclass(frozen=True, repr=False)
class Snapshot:
    revision: int
    progress: str | None
    blocker: str | None
    next_step: str | None
    deadline: str | None
    _project_key: str
    _binding_id: int
    _share_cursor: int = field(compare=False)
    _binding_cursor: int = field(compare=False)


@dataclass(frozen=True, repr=False)
class PublicationStamp:
    """Internal freshness metadata, NOT a token, route or authorization."""
    event_id: int
    published_revision: int
    _project_key: str


_FIELDS = ("progress", "blocker", "next_step", "deadline")
_APP = 1129927245
_TABLES = ("projects", "binding_events", "project_refs", "state_versions", "share_events")


def _private(session):
    return type(session) is Session and session.private


def _valid_change(name, value):
    if value is None:
        return True
    if not _valid(value, 500):
        return False
    if name != "deadline":
        return True
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


class Store:
    """Open a new fixture or a file previously created by this fixture only."""

    def __init__(self, path):
        self.path = Path(path).absolute()
        if self.path.is_symlink() or str(path) == ":memory:":
            raise ValueError("use a dedicated temporary file")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            self._check_fixture()
        else:
            os.close(fd)
            sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
            for table in _TABLES:
                for action in ("UPDATE", "DELETE"):
                    event = action
                    if table == "projects" and action == "UPDATE":
                        event = "UPDATE OF project_key,owner_namespace,owner_account,project_id"
                    sql += f"""
                    CREATE TRIGGER immutable_{table}_{action} BEFORE {event} ON {table}
                    BEGIN SELECT RAISE(ABORT, 'append-only fixture'); END;
                    """
            db = sqlite3.connect(self.path)
            try:
                db.executescript("BEGIN IMMEDIATE;\n" + sql + "\nCOMMIT;")
            finally:
                db.close()
            self._check_fixture()

    def _check_fixture(self):
        # Do not migrate, initialize or run SQLite pragmas against an existing
        # unrelated database. This header marker is NOT an authentication scheme.
        if self.path.is_symlink() or not self.path.is_file():
            raise ValueError("not a fixture")
        with self.path.open("rb") as f:
            header = f.read(72)
        if (header[:16] != b"SQLite format 3\x00"
                or int.from_bytes(header[60:64], "big") != 1
                or int.from_bytes(header[68:72], "big") != _APP):
            raise ValueError("not a project-store fixture")

    @contextmanager
    def _tx(self, write=False):
        self._check_fixture()
        uri = self.path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA recursive_triggers = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()  # rolls back if the transaction did not commit

    @staticmethod
    def _find(db, project):
        row = db.execute("""SELECT project_key FROM projects
                            WHERE owner_namespace=? AND owner_account=? AND project_id=?""",
                         project.key).fetchone()
        return row[0] if row else None

    @staticmethod
    def _binding(db, session):
        row = db.execute("""SELECT binding_id, project_key FROM binding_events
                            WHERE namespace=? AND account=? AND session_id=?
                            ORDER BY binding_id DESC LIMIT 1""", session.key).fetchone()
        return tuple(row) if row else (0, None)

    def _owner(self, db, session):
        if not _private(session):
            return None
        binding_id, project_key = self._binding(db, session)
        if not project_key:
            return None
        match = db.execute("""SELECT 1 FROM projects WHERE project_key=?
                              AND owner_namespace=? AND owner_account=?""",
                           (project_key, *session.key[:2])).fetchone()
        return (binding_id, project_key) if match else None

    def create(self, actor, project, label):
        if type(actor) is not Actor or type(project) is not Project or actor != project.owner:
            return "not_found"
        if not _valid(label, 120):
            return "invalid"
        with self._tx(True) as db:
            if self._find(db, project):
                return "conflict"
            db.execute("INSERT INTO projects VALUES(?,?,?,?,?)",
                       (uuid4().hex, *project.key, label))
            return "updated"

    def label(self, session):
        with self._tx() as db:
            owner = self._owner(db, session)
            if owner is None:
                return None
            return db.execute("SELECT label FROM projects WHERE project_key=?",
                              (owner[1],)).fetchone()[0]

    def rename(self, session, label):
        """Only display metadata changes. Neither identity nor the private draft changes."""
        if not _valid(label, 120):
            return "invalid"
        with self._tx(True) as db:
            owner = self._owner(db, session)
            if owner is None:
                return "not_found"
            result = db.execute("UPDATE projects SET label=? WHERE project_key=? AND label<>?",
                                (label, owner[1], label))
            return "updated" if result.rowcount else "unchanged"

    def bind(self, session, project):
        """Explicit owner binding. Even a same-project rebind rotates the epoch."""
        if not _private(session) or type(project) is not Project or session.actor != project.owner:
            return "not_found"
        with self._tx(True) as db:
            key = self._find(db, project)
            if not key:
                return "not_found"
            db.execute("""INSERT INTO binding_events(namespace, account, session_id, project_key)
                          VALUES(?,?,?,?)""", (*session.key, key))
            return "updated"

    def unbind(self, session):
        if not _private(session):
            return "not_found"
        with self._tx(True) as db:
            if not self._owner(db, session):
                return "unchanged"
            db.execute("""INSERT INTO binding_events(namespace, account, session_id, project_key)
                          VALUES(?,?,?,NULL)""", session.key)
            return "updated"

    def add_ref(self, session, ref_id, source_ref, *, expected_binding_id=None):
        """Only opaque, host-approved fixture IDs. Never interpret them as paths."""
        if not (_token(ref_id) and _token(source_ref)):
            return "invalid"
        with self._tx(True) as db:
            owner = self._owner(db, session)
            if not owner:
                return "not_found"
            binding, key = owner
            # A host may have checked a source permission against the previous
            # binding. Even a rebind to the same project invalidates that check.
            if expected_binding_id is not None and (
                    type(expected_binding_id) is not int or expected_binding_id != binding):
                return "conflict"
            old = db.execute("""SELECT ref_id,source_ref FROM project_refs
                                WHERE project_key=? AND (ref_id=? OR source_ref=?)""",
                             (key, ref_id, source_ref)).fetchone()
            if old:
                return "unchanged" if tuple(old) == (ref_id, source_ref) else "conflict"
            db.execute("""INSERT INTO project_refs(project_key,ref_id,source_ref,writer_binding_id)
                          VALUES(?,?,?,?)""", (key, ref_id, source_ref, binding))
            return "updated"

    def reference_ids(self, session):
        """Host-side owner inspection only; no source tokens or links in public cards."""
        with self._tx() as db:
            owner = self._owner(db, session)
            if not owner:
                return None
            return tuple(row[0] for row in db.execute(
                "SELECT ref_id FROM project_refs WHERE project_key=? ORDER BY ref_id", (owner[1],)))

    def ref_count(self, session):
        with self._tx() as db:
            owner = self._owner(db, session)
            if not owner:
                return None
            return db.execute("SELECT COUNT(*) FROM project_refs WHERE project_key=?",
                              (owner[1],)).fetchone()[0]

    def _snapshot(self, db, session):
        owner = self._owner(db, session)
        if not owner:
            return None
        binding, key = owner
        row = db.execute("""SELECT revision, progress, blocker, next_step, deadline
                            FROM state_versions WHERE project_key=?
                            ORDER BY revision DESC LIMIT 1""", (key,)).fetchone()
        state = tuple(row) if row else (0, None, None, None, None)
        share_cursor = db.execute("""SELECT COALESCE(MAX(event_id),0) FROM share_events
                                     WHERE project_key=?""", (key,)).fetchone()[0]
        binding_cursor = db.execute("SELECT COALESCE(MAX(binding_id),0) FROM binding_events").fetchone()[0]
        return Snapshot(*state, key, binding, share_cursor, binding_cursor)

    def review(self, session):
        with self._tx() as db:
            return self._snapshot(db, session)

    def _bound_details(self, session):
        """Host-only identity, state and opaque references from ONE read snapshot."""
        with self._tx() as db:
            state = self._snapshot(db, session)
            if state is None:
                return None
            key = state._project_key
            project_id, label = db.execute(
                "SELECT project_id, label FROM projects WHERE project_key=?", (key,)
            ).fetchone()
            refs = tuple((row[0], row[1]) for row in db.execute(
                "SELECT ref_id, source_ref FROM project_refs WHERE project_key=? ORDER BY ref_id",
                (key,)))
            return project_id, label, state, refs

    def history(self, session):
        with self._tx() as db:
            owner = self._owner(db, session)
            if not owner:
                return None
            rows = db.execute("""SELECT revision,progress,blocker,next_step,deadline,created_at
                                 FROM state_versions WHERE project_key=? ORDER BY revision""",
                              (owner[1],))
            return [dict(row) for row in rows]

    @staticmethod
    def _match(current, snapshot):
        if type(snapshot) is not Snapshot:
            return "invalid"
        if not current or current._project_key != snapshot._project_key:
            return "not_found"
        if current != snapshot:
            return "conflict"
        return None

    def patch(self, session, snapshot, changes):
        if (type(changes) is not dict or not changes
                or any(k not in _FIELDS or not _valid_change(k, v) for k, v in changes.items())):
            return "invalid"
        with self._tx(True) as db:
            current = self._snapshot(db, session)
            failure = self._match(current, snapshot)
            if failure:
                return failure
            before = tuple(getattr(current, f) for f in _FIELDS)
            after = tuple(changes.get(f, getattr(current, f)) for f in _FIELDS)
            if before == after:
                return "unchanged"
            db.execute("""INSERT INTO state_versions(
                             project_key, revision, writer_binding_id, progress, blocker, next_step, deadline)
                          VALUES(?,?,?,?,?,?,?)""",
                       (current._project_key, current.revision + 1, current._binding_id, *after))
            return "updated"

    @staticmethod
    def _last_share(db, key, recipient):
        return db.execute("""SELECT event_id,writer_binding_id,target_epoch,action,
                                    source_revision,published_revision FROM share_events
                             WHERE project_key=? AND target_namespace=? AND target_account=?
                               AND target_session_id=? ORDER BY event_id DESC LIMIT 1""",
                          (key, *recipient.key)).fetchone()

    @staticmethod
    def _approved_text(db, event_id):
        return db.execute("""SELECT approved_progress FROM share_events
                             WHERE event_id=? AND action='publish'""", (event_id,)).fetchone()[0]

    @staticmethod
    def _candidate(db, current, text):
        # A few deterministic rejection checks, not a sanitizer or approval UI.
        if not _valid(text, 120) or re.search(r"(?i)https?:|www\.|fixture:|(?<!\d)/|/(?!\d)|[\\<>\[\]]", text):
            return False
        folded = text.casefold()
        for f in _FIELDS:
            raw = getattr(current, f)
            if raw and raw.casefold() in folded:
                return False
        refs = db.execute("SELECT ref_id,source_ref FROM project_refs WHERE project_key=?",
                          (current._project_key,))
        return not any(value.casefold() in folded for row in refs for value in row)

    @staticmethod
    def _append_share(db, owner, recipient, epoch, action, source, public, text):
        binding, key = owner
        return db.execute("""
            INSERT INTO share_events(
                project_key,writer_binding_id,target_namespace,target_account,target_session_id,
                target_epoch,action,source_revision,published_revision,approved_progress)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (key, binding, *recipient.key, epoch, action, source, public, text)).lastrowid

    def grant(self, session, snapshot, recipient, approved_progress):
        """Only after the caller verifies a same-owner link AND exact-text approval.

        This storage fixture has no authority to authenticate or infer either.
        A publication is not a project binding. Changing private text never
        refreshes or removes an existing publication.
        """
        return self._publish(session, snapshot, recipient, approved_progress, reissue=False)[0]

    def _publish(self, session, snapshot, recipient, approved_progress, *, reissue=True):
        """Host-only. A fresh explicit approval rotates the event even for identical text.

        The original grant() API keeps its no-op semantics. A stale approval never
        gets a stamp, including when another connection revoked the same preview.
        """
        if not _private(recipient) or session == recipient:
            return "not_found", None
        with self._tx(True) as db:
            current = self._snapshot(db, session)
            failure = self._match(current, snapshot)
            if failure:
                return failure, None
            epoch, bound = self._binding(db, recipient)
            if (bound or epoch > snapshot._binding_cursor
                    or current._share_cursor != snapshot._share_cursor):
                return "conflict", None
            if not current.progress or not self._candidate(db, current, approved_progress):
                return "invalid", None
            key = current._project_key
            if reissue:
                # Narrow ticket 02 fixture guard. A common label may overmatch;
                # this cannot replace the host's exact-text review.
                metadata = db.execute("SELECT project_id,label FROM projects WHERE project_key=?",
                                      (key,)).fetchone()
                if any(value.casefold() in approved_progress.casefold() for value in metadata):
                    return "invalid", None
            else:
                last = self._last_share(db, key, recipient)
                if (last and last["action"] == "publish" and last["target_epoch"] == epoch
                        and last["source_revision"] == current.revision
                        and self._approved_text(db, last["event_id"]) == approved_progress):
                    return "unchanged", None
            # Only real publications count. A pre-publication revoke reserves
            # revision 1 in its private row but must not advance the public counter.
            previous = db.execute("""SELECT published_revision FROM share_events
                                     WHERE project_key=? AND target_namespace=? AND target_account=?
                                       AND target_session_id=? AND action='publish'
                                     ORDER BY event_id DESC LIMIT 1""", (key, *recipient.key)).fetchone()
            public = (previous[0] if previous else 0) + 1
            event = self._append_share(db, (current._binding_id, key), recipient,
                                       epoch, "publish", current.revision, public, approved_progress)
            return "updated", PublicationStamp(event, public, key)

    def revoke(self, session, recipient, *, expected_project=None):
        """Revoke only from a current owner binding; never redirect a scoped request.

        Ticket 02 supplies an exact project. Even if no publication is active,
        fence outstanding previews whenever a private revision exists. Without
        a revision there can be no valid preview. Legacy unscoped calls keep
        their no-op behavior.
        """
        if not _private(recipient):
            return "not_found"
        with self._tx(True) as db:
            owner = self._owner(db, session)
            if not owner:
                return "not_found"
            if expected_project is not None and (
                    type(expected_project) is not Project or self._find(db, expected_project) != owner[1]):
                return "not_found"
            last = self._last_share(db, owner[1], recipient)
            if last:
                if last["action"] == "revoke" and expected_project is None:
                    return "unchanged"
                epoch = last["target_epoch"]
                revision, public = last["source_revision"], last["published_revision"]
            else:
                if expected_project is None:
                    return "unchanged"
                revision = db.execute("SELECT MAX(revision) FROM state_versions WHERE project_key=?",
                                      (owner[1],)).fetchone()[0]
                if not revision:
                    return "unchanged"
                epoch, _ = self._binding(db, recipient)
                public = 1  # required by v1 DDL, never a visible publication
            self._append_share(db, owner, recipient, epoch, "revoke", revision, public, None)
            return "updated"

    def _publication(self, db, recipient, project):
        """Metadata only. Resolve the exact slot BEFORE testing its latest action."""
        if not _private(recipient) or type(project) is not Project:
            return None
        key = self._find(db, project)
        epoch, bound = self._binding(db, recipient)
        if not key or bound:
            return None
        last = self._last_share(db, key, recipient)
        if not last or last["action"] != "publish" or last["target_epoch"] != epoch:
            return None
        # The original private window must not have been unbound or rebound,
        # even if the owner later chose the same project in that same window.
        live = db.execute("""
            SELECT 1 FROM binding_events AS source
            WHERE source.binding_id=? AND source.project_key=?
              AND source.namespace=? AND source.account=?
              AND NOT EXISTS (
                  SELECT 1 FROM binding_events AS newer
                  WHERE newer.namespace=source.namespace AND newer.account=source.account
                    AND newer.session_id=source.session_id AND newer.binding_id>source.binding_id)
            """, (last["writer_binding_id"], key, *project.key[:2])).fetchone()
        if not live:
            return None
        return PublicationStamp(last["event_id"], last["published_revision"], key)

    def _prepare_shared(self, recipient, project):
        """Host metadata probe, not permission to use a cached result."""
        with self._tx() as db:
            return self._publication(db, recipient, project)

    def _deliver_shared(self, recipient, project, stamp, emit):
        """Serialize final recheck and synchronous in-process handoff with revoke.

        The host must still check its current identity, route, policy and expiry.
        Only the trusted local callback receives the approved text. The callback
        must finish the handoff here: no I/O, queues, awaits or nested DB calls.
        Once handed off, a result cannot be recalled. This is NOT an external
        transport guarantee. Storage errors propagate; never fall back to cache.
        """
        if type(stamp) is not PublicationStamp:
            return None
        with self._tx(True) as db:
            current = self._publication(db, recipient, project)
            if current is None or current != stamp:
                return None
            return emit(self._approved_text(db, current.event_id))

    def shared_card(self, recipient, project=None):
        """Use only a currently verified route. No owner data or references leave this read."""
        if not _private(recipient) or (project is not None and type(project) is not Project):
            return None
        with self._tx() as db:
            epoch, bound = self._binding(db, recipient)
            if bound:
                return None
            key = None
            if project is not None:
                key = self._find(db, project)
                if key is None:
                    return None
            rows = db.execute("""
                SELECT s.published_revision,s.created_at AS published_at,s.approved_progress AS progress
                FROM share_events AS s
                WHERE s.event_id IN (
                    SELECT MAX(event_id) FROM share_events
                    WHERE target_namespace=? AND target_account=? AND target_session_id=?
                    AND (? IS NULL OR project_key=?) GROUP BY project_key
                ) AND s.action='publish' AND s.target_epoch=? LIMIT 2
                """, (*recipient.key, key, key, epoch)).fetchall()
            if len(rows) != 1:
                return None
            return {"label": "已发布进度", **dict(rows[0])}

    def read_shared(self, recipient, project=None):
        card = self.shared_card(recipient, project)
        return card["progress"] if card else None
