"""Synthetic two-SQLite experiment. Not imported by AstrBot or standalone.

The direct Remote instance represents a pre-authenticated, trusted transport
in this experiment; it is intentionally NOT an implementation of that
transport, production cache authentication, or local secret management.
"""
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4
import hashlib
import json
import sqlite3
import time

MAX_LEASE = 60
MAX_TEXT = 1000
MAX_FACTS = 50
MAX_PENDING = 100


class Denied(RuntimeError):
    pass


class Conflict(RuntimeError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT:
        raise ValueError("invalid_text")
    return value


@contextmanager
def database(path):
    # Only callers explicitly create temporary SYNTHETIC DB paths.
    db = sqlite3.connect(path, timeout=2, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


class Remote:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        with database(path) as db:
            for sql in (
                "CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT NOT NULL, revision INTEGER NOT NULL)",
                "CREATE TABLE IF NOT EXISTS grants (route TEXT PRIMARY KEY, actor TEXT NOT NULL, owner TEXT NOT NULL, project TEXT NOT NULL, epoch INTEGER NOT NULL, active INTEGER NOT NULL)",
                "CREATE TABLE IF NOT EXISTS facts (owner TEXT NOT NULL, project TEXT NOT NULL, item TEXT NOT NULL, body TEXT NOT NULL, offline_safe INTEGER NOT NULL, PRIMARY KEY(owner,project,item))",
                "CREATE TABLE IF NOT EXISTS receipts (event_id TEXT PRIMARY KEY, owner TEXT NOT NULL, project TEXT NOT NULL, body_hash TEXT NOT NULL, deleted INTEGER DEFAULT 0)",
                "CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY REFERENCES receipts(event_id), owner TEXT NOT NULL, project TEXT NOT NULL, body TEXT NOT NULL)",
            ):
                db.execute(sql)
            db.execute("INSERT OR IGNORE INTO meta VALUES(1,?,0)", (uuid4().hex,))

    def origin(self):
        with database(self.path) as db:
            return db.execute("SELECT origin FROM meta").fetchone()[0]

    @staticmethod
    def _advance(db):
        db.execute("UPDATE meta SET revision=revision+1 WHERE id=1")

    def grant(self, route, actor, owner, project):
        # A grant is an owner/admin action, never a model tool.
        with database(self.path) as db:
            db.execute("""INSERT INTO grants VALUES(?,?,?,?,1,1)
                ON CONFLICT(route) DO UPDATE SET actor=excluded.actor,
                owner=excluded.owner, project=excluded.project,
                epoch=epoch+1, active=1""", (route, actor, owner, project))
            self._advance(db)

    def revoke(self, route):
        with database(self.path) as db:
            db.execute("UPDATE grants SET active=0,epoch=epoch+1 WHERE route=?", (route,))
            self._advance(db)

    def put_fact(self, owner, project, item, body, *, offline_safe=False):
        with database(self.path) as db:
            db.execute("INSERT OR REPLACE INTO facts VALUES(?,?,?,?,?)",
                       (owner, project, item, text(body), int(offline_safe is True)))
            self._advance(db)

    def delete_fact(self, owner, project, item):
        with database(self.path) as db:
            db.execute("DELETE FROM facts WHERE owner=? AND project=? AND item=?",
                       (owner, project, item))
            self._advance(db)

    @staticmethod
    def _grant(db, route, actor):
        row = db.execute("SELECT * FROM grants WHERE route=? AND actor=? AND active=1",
                         (route, actor)).fetchone()
        if row is None:
            raise Denied("grant_denied")
        return dict(row)

    def snapshot(self, route, actor, seconds=MAX_LEASE):
        if type(seconds) is not int or not 0 < seconds <= MAX_LEASE:
            raise ValueError("invalid_lease")
        with database(self.path) as db:
            g = self._grant(db, route, actor)
            meta = db.execute("SELECT origin,revision FROM meta").fetchone()
            rows = db.execute("""SELECT item,body FROM facts
              WHERE owner=? AND project=? AND offline_safe=1 ORDER BY item LIMIT ?""",
                              (g["owner"], g["project"], MAX_FACTS))
            return dict(origin=meta["origin"], revision=meta["revision"],
                        grant=g, expires=self.clock() + seconds,
                        facts=[dict(r) for r in rows])

    def ingest(self, packet):
        """One event and receipt in one transaction; never executes or derives."""
        required = {"id", "origin", "route", "actor", "owner", "project", "epoch", "body"}
        if not isinstance(packet, dict) or set(packet) != required:
            raise ValueError("invalid_packet")
        key = packet["id"]
        if not isinstance(key, str) or len(key) != 32 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("invalid_id")
        text(packet["body"])
        h = digest(packet)
        with database(self.path) as db:
            if packet["origin"] != db.execute("SELECT origin FROM meta").fetchone()[0]:
                raise Denied("wrong_origin")
            g = self._grant(db, packet["route"], packet["actor"])
            if any(g[k] != packet[k] for k in ("owner", "project", "epoch")):
                raise Denied("grant_changed")
            prior = db.execute("SELECT * FROM receipts WHERE event_id=?", (key,)).fetchone()
            if prior:
                if prior["body_hash"] != h:
                    raise Conflict("id_conflict")
                if prior["deleted"]:
                    raise Denied("event_deleted")
                if db.execute("SELECT 1 FROM events WHERE event_id=? AND owner=? AND project=? AND body=?",
                              (key, g["owner"], g["project"], packet["body"])).fetchone() is None:
                    raise Denied("event_missing")
                return dict(id=key, digest=h, duplicate=True)
            db.execute("INSERT INTO receipts VALUES(?,?,?,?,0)", (key, g["owner"], g["project"], h))
            db.execute("INSERT INTO events VALUES(?,?,?,?)", (key, g["owner"], g["project"], packet["body"]))
            self._advance(db)
            return dict(id=key, digest=h, duplicate=False)

    def delete_event(self, key, owner, project):
        with database(self.path) as db:
            db.execute("UPDATE receipts SET deleted=1 WHERE event_id=? AND owner=? AND project=?",
                       (key, owner, project))
            db.execute("DELETE FROM events WHERE event_id=? AND owner=? AND project=?", (key, owner, project))
            self._advance(db)


class Local:
    """Source-bound, explicit emergency read-only cache with staged raw text."""
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.offline = False  # Every process restart defaults to disabled.
        with database(path) as db:
            for sql in (
                "CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT, now REAL NOT NULL)",
                "CREATE TABLE IF NOT EXISTS snapshots (route TEXT PRIMARY KEY, actor TEXT NOT NULL, owner TEXT NOT NULL, project TEXT NOT NULL, epoch INTEGER NOT NULL, revision INTEGER NOT NULL, expires REAL NOT NULL)",
                "CREATE TABLE IF NOT EXISTS facts (route TEXT NOT NULL, item TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(route,item))",
                "CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, route TEXT NOT NULL, body_json TEXT NOT NULL, body_hash TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL)",
            ):
                db.execute(sql)
            db.execute("INSERT OR IGNORE INTO meta VALUES(1,NULL,0)")

    def _now(self, db):
        now = max(self.clock(), db.execute("SELECT now FROM meta").fetchone()[0])
        db.execute("UPDATE meta SET now=? WHERE id=1", (now,))
        return now

    def disconnect(self):
        self.offline = True

    def connect(self):
        self.offline = False

    def _require_online(self):
        if self.offline:
            raise Denied("offline")

    def _require_offline(self):
        if not self.offline:
            raise Denied("offline_mode_not_selected")

    def _check_origin(self, remote):
        origin = remote.origin()
        with database(self.path) as db:
            if db.execute("SELECT origin FROM meta").fetchone()[0] not in (None, origin):
                raise Denied("wrong_origin")

    def sync(self, remote, route, actor, seconds=MAX_LEASE):
        self._require_online()
        self._check_origin(remote)
        try:
            snap = remote.snapshot(route, actor, seconds)
        except Denied:
            # On known revocation purge any matching authorized cached projection.
            # Do not let an unrelated actor purge somebody else's cached route.
            with database(self.path) as db:
                if db.execute("SELECT 1 FROM snapshots WHERE route=? AND actor=?", (route, actor)).fetchone():
                    db.execute("DELETE FROM snapshots WHERE route=?", (route,))
                    db.execute("DELETE FROM facts WHERE route=?", (route,))
                    db.execute("UPDATE pending SET state='review',reason='grant_denied',body_json='' WHERE route=? AND state='pending'", (route,))
            raise
        with database(self.path) as db:
            now = self._now(db)
            origin = db.execute("SELECT origin FROM meta").fetchone()[0]
            if origin not in (None, snap["origin"]):
                raise Denied("wrong_origin")
            prev = db.execute("SELECT revision FROM snapshots WHERE route=?", (route,)).fetchone()
            if snap["expires"] <= now or snap["expires"] > now + MAX_LEASE:
                raise Denied("invalid_lease")
            if prev and snap["revision"] < prev["revision"]:
                raise Denied("snapshot_rollback")
            g = snap["grant"]
            db.execute("UPDATE meta SET origin=? WHERE id=1", (snap["origin"],))
            db.execute("INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?,?,?)",
                       (route, actor, g["owner"], g["project"], g["epoch"], snap["revision"], snap["expires"]))
            db.execute("DELETE FROM facts WHERE route=?", (route,))
            db.executemany("INSERT INTO facts VALUES(?,?,?)",
                           [(route, f["item"], f["body"]) for f in snap["facts"]])
            # Expired existing grant epochs must not be silently rebound.
            for row in db.execute("SELECT id,body_json FROM pending WHERE route=? AND state='pending'", (route,)):
                pkt = json.loads(row["body_json"])
                if any(pkt[k] != g[k] for k in ("actor", "owner", "project", "epoch")):
                    db.execute("UPDATE pending SET state='review',reason='grant_changed',body_json='' WHERE id=?",
                               (row["id"],))

    def _current(self, db, route, actor):
        now = self._now(db)
        snap = db.execute("SELECT * FROM snapshots WHERE route=? AND actor=?", (route, actor)).fetchone()
        return dict(snap) if snap is not None and snap["expires"] > now else None

    def recall(self, route, actor):
        self._require_offline()
        with database(self.path) as db:
            snap = self._current(db, route, actor)
            # UI/consumer must preserve stale provenance, not treat as live facts.
            if snap is not None:
                return dict(stale=True, revision=snap["revision"],
                            items=[dict(r) for r in db.execute(
                               "SELECT item,body FROM facts WHERE route=? ORDER BY item", (route,))])
        raise Denied("snapshot_unavailable")

    def stage(self, route, actor, body, *, offline_safe=False):
        self._require_offline()
        if offline_safe is not True:
            raise Denied("classification_required")
        text(body)
        with database(self.path) as db:
            g = self._current(db, route, actor)
            if g is not None:
                if db.execute("SELECT COUNT(*) FROM pending").fetchone()[0] >= MAX_PENDING:
                    raise Denied("staging_full")
                origin = db.execute("SELECT origin FROM meta").fetchone()[0]
                key = uuid4().hex
                packet = dict(id=key, origin=origin, body=body,
                              **{k: g[k] for k in ("route", "actor", "owner", "project", "epoch")})
                db.execute("INSERT INTO pending VALUES(?,?,?,?,?,?)",
                           (key, route, json.dumps(packet, ensure_ascii=False), digest(packet), "pending", ""))
                return key
        raise Denied("snapshot_unavailable")

    def reconcile_one(self, remote, key, *, lose_ack=False):
        self._require_online()
        self._check_origin(remote)
        with database(self.path) as db:
            row = db.execute("SELECT * FROM pending WHERE id=? AND state='pending'", (key,)).fetchone()
            if row is None:
                raise Denied("not_pending")
            packet = json.loads(row["body_json"])
            if digest(packet) != row["body_hash"]:
                raise Conflict("local_payload_changed")
        try:
            receipt = remote.ingest(packet)
        except (Denied, Conflict) as e:
            with database(self.path) as db:
                db.execute("UPDATE pending SET state='review',reason=?,body_json='' WHERE id=? AND state='pending'",
                           (str(e), key))
                # A known authorisation failure also invalidates cache.
                if str(e) in ("grant_denied", "grant_changed"):
                    db.execute("DELETE FROM snapshots WHERE route=?", (packet["route"],))
                    db.execute("DELETE FROM facts WHERE route=?", (packet["route"],))
            raise
        if lose_ack:
            raise ConnectionError("synthetic_ack_lost")
        if receipt.get("id") != key or receipt.get("digest") != digest(packet) or type(receipt.get("duplicate")) is not bool:
            raise Conflict("invalid_receipt")
        with database(self.path) as db:
            db.execute("""UPDATE pending SET state='confirmed',body_json='',reason=''
                WHERE id=? AND body_hash=? AND state='pending'""", (key, receipt["digest"]))
        return receipt
