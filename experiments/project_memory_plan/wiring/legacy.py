"""Service guard for the legacy *name*, not an import of the old writer.

Only Wiring authenticates requests. The host may separately provision ONE
ordinary control in its own new, preflighted SQLite file. Its durable grant
pins the full route, row ID and original title. A title can veto a request but
can never select, create, reopen or reclassify a task. No pilot schema changes.
"""

from __future__ import annotations

import json
import os
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

from ..schema.project_store import Actor, Session, Store, _valid
from ..sharing.gateway import _provider

_APP = 1129926482  # CYOR, not a project-store file
_OPEN = ("active", "paused")


def _fold(title: str) -> str:
    # Conservative collision guard, not an identity or a general alias detector.
    return "".join(unicodedata.normalize("NFKC", title).casefold().split())


def _separate(db, session: Session, title: str) -> bool:
    # This SELECT pins the pilot read snapshot. In rollback journal mode a
    # second connection cannot COMMIT a bind or rename until this reader exits.
    rows = db.execute("""SELECT session_id FROM binding_events
                         WHERE namespace=? AND account=?""", session.key[:2])
    for (route,) in rows:
        # Require a dedicated route, even across unbind or generation changes.
        key = json.loads(route)
        if type(key) is not list or len(key) != 2 or key[0] == session.session_id:
            return False
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
        return False  # a WAL read snapshot would not serialize the final update
    name = _fold(title)
    for row in db.execute("""SELECT project_id, label FROM projects
                             WHERE owner_namespace=? AND owner_account=?""", session.key[:2]):
        if any(not _valid(value) or name == _fold(value) for value in row):
            return False
    return bool(name)


class LegacyService:
    """Host-internal handler. Unconfigured ordinary storage grants no writes."""

    def __init__(self, store: Store, owner: Actor, *, path=None):
        if (type(store) is not Store or type(owner) is not Actor
                or not _provider(owner.namespace, "chatui")):
            raise ValueError("expected the verified project fixture")
        self.store, self.owner = store, owner
        self.path = Path(path).absolute() if path is not None else None

    def _private_owner(self, session):
        return type(session) is Session and session.private and session.actor == self.owner

    def seed_ordinary(self, session: Session, title: str, summary="初始进度", status="active"):
        """Host setup only. Never called by dispatch, on restart or for an existing file."""
        if (self.path is None or not self._private_owner(session) or not _valid(title, 120)
                or not _valid(summary, 500) or type(status) is not str or status not in _OPEN):
            raise ValueError("invalid ordinary control")
        with self.store._tx() as pilot:
            if not _separate(pilot, session, title):
                raise ValueError("ordinary control overlaps the pilot")
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(f"PRAGMA application_id={_APP}")
                db.execute("PRAGMA user_version=1")
                db.execute("""CREATE TABLE tasks(id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                              summary TEXT NOT NULL, status TEXT NOT NULL)""")
                db.execute("""CREATE TABLE approval(task_id INTEGER PRIMARY KEY CHECK(task_id=1),
                              namespace TEXT NOT NULL, account TEXT NOT NULL, route TEXT NOT NULL,
                              title TEXT NOT NULL)""")
                db.execute("INSERT INTO tasks VALUES(1,?,?,?)", (title, summary, status))
                db.execute("INSERT INTO approval VALUES(1,?,?,?,?)", (*session.key, title))

    def dispatch(self, session: Session, fields: dict, event: dict) -> dict:
        """Wiring supplies a verified session and reserves a local trace slot first."""
        try:
            status = self._guard(session, fields)
        except (sqlite3.Error, OSError, ValueError):
            # Do not count a storage failure as proof that a policy denial ran.
            return {"status": "unavailable"}
        event["handler"] = "deny_legacy" if status == "denied" else "update_legacy"
        event["decision"] = status
        return {"status": status}

    def _guard(self, session, fields):
        if not self._private_owner(session) or self.path is None or type(fields) is not dict:
            return "denied"
        fields = fields.copy()
        if (any(type(k) is not str for k in fields)
                or fields.keys() not in ({"title", "summary"}, {"title", "summary", "status"})):
            return "denied"
        title, summary, status = fields["title"], fields["summary"], fields.get("status", "active")
        if (not _valid(title, 120) or not _valid(summary, 500)
                or type(status) is not str or status not in (*_OPEN, "done")):
            return "denied"
        with self.store._tx() as pilot:
            if not _separate(pilot, session, title):
                return "denied"
            # Hold the read-only pilot lock until the ordinary transaction ends.
            return self._update(session, title, summary, status)

    def _update(self, session, title, summary, status):
        path = self.path
        if (path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1
                or path.samefile(self.store.path)):
            return "denied"
        with path.open("rb") as f:
            header = f.read(72)
        if (header[:16] != b"SQLite format 3\x00" or int.from_bytes(header[60:64], "big") != 1
                or int.from_bytes(header[68:72], "big") != _APP):
            return "denied"
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
            # The first SELECT takes a shared lock; only a fully approved UPDATE
            # may upgrade it. A racing writer makes that upgrade fail, not retry.
            db.execute("BEGIN")
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                return "denied"
            # Exactly the single independently approved fixture. Extra rows
            # (including archived twins) require reclassification, not guessing.
            grant = db.execute("SELECT task_id,namespace,account,route,title FROM approval").fetchall()
            rows = db.execute("SELECT id,title,summary,status FROM tasks LIMIT 2").fetchall()
            if (grant != [(1, *session.key, title)] or len(rows) != 1
                    or rows[0][:2] != (1, title) or rows[0][3] not in _OPEN):
                return "denied"
            if rows[0][2:] == (summary, status):
                return "unchanged"
            result = db.execute("UPDATE tasks SET summary=?, status=? WHERE id=?",
                                (summary, status, grant[0][0]))
            if result.rowcount != 1 or db.total_changes != 1:
                return "denied"  # close without commit rolls back
            db.commit()
            return "updated"
