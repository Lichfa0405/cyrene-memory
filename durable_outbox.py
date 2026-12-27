"""Bounded SQLite outbox for already-executed tool event receipts.

This store owns delivery metadata only. It never executes a tool, opens the
formal memory DB, or decides that an HTTP request succeeded. Every transition
uses a fresh private SQLite connection and an immediate transaction; a claim
is fenced by the receipt ID, unique token, attempt number and live lease.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

# RemoteMemory is both imported as a plugin package and as a standalone module
# by the existing bridge tests.
try:
    from .outbox_privacy import secure_connect, validate_persistable
except ImportError:
    from outbox_privacy import secure_connect, validate_persistable


class OutboxError(ValueError):
    """A payload-free reason suitable for operational logging."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Lease:
    receipt_id: str
    identity: dict
    payload: dict
    attempt: int
    token: str
    lease_until: float


_STATES = ("pending", "sending", "confirmed", "review", "expired")
_RETRY_REASONS = {
    "transport_error", "timeout", "http_retryable", "cancelled",
    "lease_expired", "unknown",
}
_REVIEW_REASONS = {
    "authorization_denied", "receipt_conflict", "permanent_rejection",
    "invalid_ack", "invalid_payload", "payload_corrupt", "delivery_unknown",
    "privacy_denied", "manual_review", "attempt_limit",
}
_RECONSIDER = {"invalid_ack", "delivery_unknown"}
_CLEAR_REASONS = {
    "authorization_denied", "receipt_conflict", "permanent_rejection",
    "invalid_payload", "payload_corrupt", "privacy_denied",
}
_SCHEMA = """
CREATE TABLE outbox_meta(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    schema_version INTEGER NOT NULL,
    binding_hash TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    last_now REAL NOT NULL
);
CREATE TABLE outbox_retired_config(
    config_hash TEXT PRIMARY KEY
);
CREATE TABLE outbox_records(
    receipt_id TEXT PRIMARY KEY,
    payload_hash TEXT NOT NULL,
    identity_json TEXT,
    payload_json TEXT,
    byte_count INTEGER NOT NULL CHECK(byte_count >= 0),
    state TEXT NOT NULL CHECK(state IN ('pending','sending','confirmed','review','expired')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    available_at REAL NOT NULL,
    attempts INTEGER NOT NULL CHECK(attempts >= 0),
    attempt_limit INTEGER NOT NULL CHECK(attempt_limit > 0),
    token TEXT,
    lease_until REAL,
    event_id INTEGER,
    duplicate INTEGER,
    reason TEXT NOT NULL
);
CREATE INDEX outbox_due ON outbox_records(state,available_at,created_at);
"""
_OBJECTS = {"outbox_meta", "outbox_retired_config", "outbox_records", "outbox_due"}
_MAX_RETIRED_CONFIGS = 128


def _int_limit(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise OutboxError("invalid_limits")
    return value


def _number_limit(value, low, high):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise OutboxError("invalid_limits")
    return float(value)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@dataclass(frozen=True)
class ReceiptPolicy:
    """Trusted runtime route authorization, not persisted in the queue metadata.

    The normalized fingerprint remains compatible with existing schema v2.
    """
    platform: str
    platforms: tuple
    actor: str
    actors: tuple

    def __post_init__(self):
        def valid(value):
            return type(value) is str and bool(value.strip()) and len(value) <= 256

        if not valid(self.platform) or not valid(self.actor):
            raise OutboxError("invalid_config")
        if any(type(values) not in (list, tuple) or len(values) > 128
               or not all(valid(value) for value in values)
               for values in (self.platforms, self.actors)):
            raise OutboxError("invalid_config")
        object.__setattr__(self, "platforms", tuple(sorted(set(self.platforms or (self.platform,)))))
        object.__setattr__(self, "actors", tuple(sorted(set(self.actors or (self.actor,)))))

    @property
    def fingerprint(self):
        value = [self.platform, list(self.platforms), self.actor, list(self.actors)]
        return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()

    def allows(self, identity):
        """The same original-source and canonical-route ACL at all boundaries."""
        if not isinstance(identity, dict) or set(identity) not in (
            {"platform_id", "sender_id", "session_id"},
            {"platform_id", "sender_id", "session_id", "source_actor"},
        ):
            return False
        if not all(type(value) is str for value in identity.values()):
            return False
        sender = identity["sender_id"]
        source = identity.get("source_actor", sender)
        platform = identity["platform_id"]
        return (sender == self.actor and platform in self.platforms
                and source in self.actors
                and (source == self.actor or platform == "webchat")
                and 0 < len(identity["session_id"]) <= 256)


def receipt_policy_fingerprint(platform, platforms, actor, actors):
    """Non-secret identity policy fingerprint shared by host and operator."""
    return ReceiptPolicy(platform, platforms, actor, actors).fingerprint


def _encoded(identity, payload):
    identity_json, payload_json = _canonical(identity), _canonical(payload)
    a, b = identity_json.encode("utf-8"), payload_json.encode("utf-8")
    # Distinct typed envelope; not concatenation of ambiguous strings.
    digest = hashlib.sha256(_canonical([identity, payload]).encode("utf-8")).hexdigest()
    return identity_json, payload_json, len(a) + len(b), digest


class DurableOutbox:
    def __init__(self, path, *, max_records=1024, max_bytes=16_000_000,
                 max_age=86400, max_attempts=12, lease_seconds=30,
                 clock=time.time, binding="", allowed_tools=(), policy="",
                 authorization=None, create=True):
        self.path = Path(path).absolute()
        self.max_records = _int_limit(max_records, 1, 10000)
        self.max_bytes = _int_limit(max_bytes, 1, 256_000_000)
        self.max_age = _number_limit(max_age, .01, 30 * 86400)
        self.max_attempts = _int_limit(max_attempts, 1, 100)
        self.lease_seconds = _number_limit(lease_seconds, .01, 600)
        if (not callable(clock) or type(binding) is not str or len(binding) > 2048
                or type(policy) is not str or len(policy) > 2048):
            raise OutboxError("invalid_config")
        if type(allowed_tools) not in (list, tuple) or len(allowed_tools) > 128 or any(
            type(name) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name) for name in allowed_tools
        ):
            raise OutboxError("invalid_config")
        if authorization is not None:
            if not isinstance(authorization, ReceiptPolicy):
                raise OutboxError("invalid_config")
            if policy and policy != authorization.fingerprint:
                raise OutboxError("invalid_config")
            policy = authorization.fingerprint
        elif re.fullmatch(r"[0-9a-fA-F]{64}", policy) or re.fullmatch(r"[0-9a-fA-F]{64}", binding):
            # A real host's binding and policy are hashes. Do not accept a
            # hash-only activation: the fingerprint cannot authorize a row.
            # Unbound/explicitly synthetic low-level queues have no route ACL.
            raise OutboxError("invalid_config")
        self.authorization = authorization
        self.allowed_tools = tuple(allowed_tools)
        self.clock = clock
        self.binding_hash = hashlib.sha256(binding.encode("utf-8")).hexdigest()
        self.config_hash = hashlib.sha256(_canonical([
            self.max_records, self.max_bytes, self.max_age, self.max_attempts,
            self.lease_seconds, sorted(set(self.allowed_tools)), policy,
        ]).encode("utf-8")).hexdigest()
        if type(create) is not bool:
            raise OutboxError("invalid_config")
        try:
            initial = self.path.lstat()
        except FileNotFoundError:
            if not create:
                raise OutboxError("database_missing") from None
            self._file_identity = None
            self._existed_at_open = False
        else:
            self._file_identity = (initial.st_dev, initial.st_ino)
            self._existed_at_open = True
        # Independent physical cap includes row/index overhead and reusable
        # pages in addition to the exact aggregate UTF-8 payload budget.
        self.max_db_bytes = 2 * self.max_bytes + 4096 * self.max_records + 2_097_152
        self._operator_only = not create
        # A simultaneous first creator may have made the private file but not
        # committed schema yet. Wait only briefly for an existing schema to
        # appear, never initialize a preexisting empty/truncated file ourselves.
        for delay in (0, .05, .15) if create else (0,):
            if delay:
                time.sleep(delay)
            try:
                with self._transaction(initialize=True, readonly=not create) as db:
                    if create:
                        now = self._now(db)
                        # The new config hash, retirement of the previous hash,
                        # historical authorization decisions and TTL cleanup
                        # all commit together (or all roll back). No due-time
                        # or worker scheduling decision controls revocation.
                        self._reauthorize(db, now)
                        self._cleanup(db, now)
                break
            except OutboxError as exc:
                if exc.reason != "empty_database" or not create or delay == .15:
                    raise

    @contextmanager
    def _transaction(self, *, initialize=False, readonly=False):
        db = secure_connect(self.path, timeout=.2, expected_identity=self._file_identity)
        try:
            stat = self.path.lstat()
            observed = (stat.st_dev, stat.st_ino)
            if self._file_identity is not None and observed != self._file_identity:
                raise OutboxError("database_replaced")
            self._file_identity = observed
            db.row_factory = sqlite3.Row
            if not readonly:
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                max_pages = max(1, self.max_db_bytes // page_size)
                db.execute(f"PRAGMA max_page_count={max_pages}")
            db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
            if initialize:
                objects = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
                if not objects:
                    if self._existed_at_open or readonly:
                        raise OutboxError("empty_database")
                    # executescript would implicitly commit BEGIN IMMEDIATE.
                    for statement in _SCHEMA.split(";"):
                        if statement.strip():
                            db.execute(statement)
                    db.execute("INSERT INTO outbox_meta VALUES(1,2,?,?,0)", (self.binding_hash,self.config_hash))
                elif objects != _OBJECTS:
                    raise OutboxError("invalid_database_schema")
            meta = db.execute(
                "SELECT schema_version,binding_hash,config_hash,last_now FROM outbox_meta WHERE singleton=1"
            ).fetchone()
            if not meta or meta["schema_version"] != 2:
                raise OutboxError("invalid_database_schema")
            if meta["binding_hash"] != self.binding_hash:
                raise OutboxError("binding_mismatch")
            if meta["config_hash"] != self.config_hash:
                if initialize and not readonly:
                    # Retire the previous policy atomically with activation of
                    # a new one. Neither an old live handle nor a stale restart
                    # may revive a policy already superseded on this queue.
                    # Never evict the retired set: at its bound, stop instead.
                    if db.execute("SELECT 1 FROM outbox_retired_config WHERE config_hash=?",
                                  (self.config_hash,)).fetchone():
                        raise OutboxError("configuration_retired")
                    count = db.execute("SELECT count(*) FROM outbox_retired_config").fetchone()[0]
                    if count >= _MAX_RETIRED_CONFIGS:
                        raise OutboxError("policy_history_full")
                    db.execute("INSERT INTO outbox_retired_config VALUES(?)",
                               (meta["config_hash"],))
                    db.execute("UPDATE outbox_meta SET config_hash=? WHERE singleton=1",
                               (self.config_hash,))
                else:
                    raise OutboxError("configuration_mismatch")
            if db.execute("SELECT 1 FROM outbox_retired_config WHERE config_hash=?",
                          (self.config_hash,)).fetchone():
                raise OutboxError("invalid_database_schema")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _now(self, db):
        now = self.clock()
        if type(now) not in (float, int) or not math.isfinite(now) or now < 0:
            raise OutboxError("invalid_clock")
        last = db.execute("SELECT last_now FROM outbox_meta WHERE singleton=1").fetchone()[0]
        if type(last) not in (float, int) or not math.isfinite(last) or last < 0:
            raise OutboxError("invalid_database_clock")
        # Wall-clock rollback cannot revive an already stale lease or row.
        now = max(float(now), float(last))
        db.execute("UPDATE outbox_meta SET last_now=? WHERE singleton=1", (now,))
        return now

    def _cleanup(self, db, now):
        # Expired/review payload is never sent after its absolute expiry, even
        # if configuration was subsequently narrowed.
        db.execute("""UPDATE outbox_records SET state='expired',updated_at=?,
            identity_json=NULL,payload_json=NULL,byte_count=0,token=NULL,
            lease_until=NULL,reason='age_limit'
            WHERE state IN ('pending','sending','review')
            AND (expires_at<=? OR created_at+?<=?)""", (now, now, self.max_age, now))
        db.execute("""UPDATE outbox_records SET state='review',updated_at=?,
            token=NULL,lease_until=NULL,reason='attempt_limit'
            WHERE (state='pending' OR (state='sending' AND lease_until<=?))
            AND (attempts>=? OR attempts>=attempt_limit)""", (now, now, self.max_attempts))
        db.execute("""UPDATE outbox_records SET state='pending',updated_at=?,available_at=?,
            token=NULL,lease_until=NULL,reason='lease_expired'
            WHERE state='sending' AND lease_until<=?""", (now, now, now))
        # Metadata tombstones are bounded in age and in total row count. Removing
        # an old tombstone frees local metadata only; server dedup remains the
        # authority when an old receipt ID reappears.
        db.execute("""DELETE FROM outbox_records WHERE state IN ('confirmed','expired')
            AND updated_at+?<=?""", (self.max_age, now))

    def _review_row(self, db, receipt_id, reason, now):
        clear = reason in _CLEAR_REASONS
        db.execute("""UPDATE outbox_records SET state='review',updated_at=?,
            token=NULL,lease_until=NULL,reason=?,
            identity_json=CASE WHEN ? THEN NULL ELSE identity_json END,
            payload_json=CASE WHEN ? THEN NULL ELSE payload_json END,
            byte_count=CASE WHEN ? THEN 0 ELSE byte_count END
            WHERE receipt_id=?""", (now, reason, clear, clear, clear, receipt_id))

    def _authorization_reason(self, identity, payload):
        if self.authorization is not None and not self.authorization.allows(identity):
            return "authorization_denied"
        try:
            validate_persistable(identity, payload, allowed_tools=self.allowed_tools)
        except ValueError:
            return "privacy_denied"
        return None

    @staticmethod
    def _decode_record(row):
        try:
            identity = json.loads(row["identity_json"])
            payload = json.loads(row["payload_json"])
            _, _, nbytes, digest = _encoded(identity, payload)
            if (payload["receipt_id"] != row["receipt_id"]
                    or digest != row["payload_hash"] or nbytes != row["byte_count"]):
                raise ValueError("payload_corrupt")
        except (TypeError, ValueError, KeyError, UnicodeError, RecursionError):
            return None
        return identity, payload

    def _reauthorize(self, db, now):
        """Irreversible decisions for all unconfirmed payloads in one tx.

        Keyset batches bound memory only; no intermediate commit. Legal rows
        (including live leases and delayed retries) retain their entire state.
        Previously cleared review tombstones never acquire content again.
        """
        last = ""
        while True:
            rows = db.execute("""SELECT receipt_id,payload_hash,identity_json,payload_json,
                byte_count,state FROM outbox_records
                WHERE receipt_id>? AND state IN ('pending','sending','review')
                ORDER BY receipt_id LIMIT 64""", (last,)).fetchall()
            if not rows:
                return
            for row in rows:
                last = row["receipt_id"]
                if (row["state"] == "review" and row["identity_json"] is None
                        and row["payload_json"] is None and row["byte_count"] == 0):
                    continue
                decoded = self._decode_record(row)
                reason = (self._authorization_reason(*decoded) if decoded is not None
                          else "payload_corrupt")
                if reason:
                    self._review_row(db, last, reason, now)

    def enqueue(self, identity, payload):
        """Persist the exact accepted record before any network dispatch.

        Idempotent repeat of the same ID/body returns its existing ID without
        creating or reactivating a row. Conflicting ID/body is rejected.
        """
        validate_persistable(identity, payload, allowed_tools=self.allowed_tools)
        if self.authorization is not None and not self.authorization.allows(identity):
            raise OutboxError("authorization_denied")
        key = payload["receipt_id"]
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            raise OutboxError("invalid_payload")
        identity_json, payload_json, nbytes, digest = _encoded(identity, payload)
        with self._transaction() as db:
            now = self._now(db)
            self._cleanup(db, now)
            prior = db.execute("SELECT payload_hash FROM outbox_records WHERE receipt_id=?", (key,)).fetchone()
            if prior:
                if prior["payload_hash"] != digest:
                    raise OutboxError("receipt_conflict")
                return key
            count, total_bytes = db.execute("SELECT count(*),COALESCE(sum(byte_count),0) FROM outbox_records").fetchone()
            if total_bytes + nbytes > self.max_bytes:
                raise OutboxError("capacity_bytes")
            if count >= self.max_records:
                # Only evict payload-free terminal metadata, never unconfirmed
                # active or review rows, to make bounded room for a new receipt.
                needed = count - self.max_records + 1
                removed = db.execute("""DELETE FROM outbox_records WHERE receipt_id IN
                    (SELECT receipt_id FROM outbox_records WHERE state IN ('confirmed','expired')
                     AND byte_count=0 ORDER BY updated_at,receipt_id LIMIT ?)""", (needed,)).rowcount
                if removed != needed:
                    raise OutboxError("capacity_records")
            db.execute("""INSERT INTO outbox_records(
                receipt_id,payload_hash,identity_json,payload_json,byte_count,state,
                created_at,expires_at,updated_at,available_at,attempts,attempt_limit,reason
                ) VALUES(?,?,?,?,?,'pending',?,?,?,?,0,?,'')""",
                (key, digest, identity_json, payload_json, nbytes, now, now+self.max_age, now, now,self.max_attempts))
            return key

    def claim(self):
        """Claim a due record for one bounded sending attempt, not a tool execution."""
        with self._transaction() as db:
            now = self._now(db)
            self._cleanup(db, now)
            # Limit the work of a scan if configuration narrowed or stored
            # payloads were damaged. The next periodic claim continues.
            for _ in range(16):
                row = db.execute("""SELECT * FROM outbox_records WHERE state='pending'
                    AND available_at<=? AND attempts<? AND attempts<attempt_limit ORDER BY available_at,created_at,receipt_id LIMIT 1""",
                    (now, self.max_attempts)).fetchone()
                if row is None:
                    return None
                key = row["receipt_id"]
                decoded = self._decode_record(row)
                if decoded is None:
                    self._review_row(db, key, "payload_corrupt", now)
                    continue
                identity, payload = decoded
                reason = self._authorization_reason(identity, payload)
                if reason:
                    self._review_row(db, key, reason, now)
                    continue
                token, attempt = uuid4().hex, row["attempts"] + 1
                until = min(now + self.lease_seconds, row["expires_at"], row["created_at"] + self.max_age)
                db.execute("""UPDATE outbox_records SET state='sending',attempts=?,token=?,
                    lease_until=?,updated_at=?,reason='' WHERE receipt_id=?""",
                    (attempt, token, until, now, key))
                return Lease(key, identity, payload, attempt, token, until)
            return None

    def _current(self, db, lease, now):
        if not isinstance(lease, Lease):
            raise OutboxError("invalid_lease")
        row = db.execute("""SELECT * FROM outbox_records WHERE receipt_id=? AND
            state='sending' AND token=? AND attempts=? AND lease_until>?""",
            (lease.receipt_id, lease.token, lease.attempt, now)).fetchone()
        if (row is not None and row["expires_at"] > now and row["created_at"] + self.max_age > now
                and row["lease_until"] == lease.lease_until):
            try:
                a, b, nbytes, digest = _encoded(lease.identity, lease.payload)
            except (AttributeError, TypeError, ValueError, UnicodeError, RecursionError):
                return None
            if (digest == row["payload_hash"] and nbytes == row["byte_count"]
                    and a == row["identity_json"] and b == row["payload_json"]):
                return row
        return None

    def is_current(self, lease):
        """Recheck the lease immediately before dispatch (not a network lock)."""
        with self._transaction() as db:
            now = self._now(db)
            self._cleanup(db, now)
            return self._current(db, lease, now) is not None

    check = is_current

    def confirm(self, lease, event_id, duplicate):
        """Settle a validated service receipt; no payload retained."""
        if type(event_id) is not int or not 0 < event_id < 2**63 or type(duplicate) is not bool:
            raise OutboxError("invalid_ack")
        with self._transaction() as db:
            now = self._now(db)
            self._cleanup(db, now)
            if not self._current(db, lease, now):
                return False
            db.execute("""UPDATE outbox_records SET state='confirmed',updated_at=?,
                identity_json=NULL,payload_json=NULL,byte_count=0,token=NULL,lease_until=NULL,
                event_id=?,duplicate=?,reason='' WHERE receipt_id=?""",
                (now, event_id, int(duplicate), lease.receipt_id))
            return True

    def retry(self, lease, reason="transport_error"):
        """Return an uncertain/transient delivery to the bounded retry schedule."""
        reason = reason if type(reason) is str and reason in _RETRY_REASONS else "unknown"
        with self._transaction() as db:
            now = self._now(db)
            self._cleanup(db, now)
            row = self._current(db, lease, now)
            if row is None:
                return False
            if row["attempts"] >= min(self.max_attempts, row["attempt_limit"]):
                self._review_row(db, lease.receipt_id, "attempt_limit", now)
            else:
                delay = min(300, 2**min(row["attempts"] - 1, 9))
                db.execute("""UPDATE outbox_records SET state='pending',updated_at=?,available_at=?,
                    token=NULL,lease_until=NULL,reason=? WHERE receipt_id=?""",
                    (now, now+delay, reason, lease.receipt_id))
            return True

    def review(self, lease, reason="manual_review"):
        """Stop automatic retries. Permanent failures clear the local payload."""
        reason = reason if type(reason) is str and reason in _REVIEW_REASONS else "manual_review"
        with self._transaction() as db:
            now = self._now(db)
            self._cleanup(db, now)
            if not self._current(db, lease, now):
                return False
            self._review_row(db, lease.receipt_id, reason, now)
            return True

    def reconsider(self, receipt_id):
        """Explicit operator request to retry only an eligible unknown result.

        It cannot resurrect a cleared, unauthorized, conflicted, expired or
        exhausted record; it never resets the attempt/age limit or changes ID.
        """
        if type(receipt_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt_id):
            raise OutboxError("invalid_payload")
        with self._transaction() as db:
            now = self._now(db)
            row = db.execute("SELECT * FROM outbox_records WHERE receipt_id=?", (receipt_id,)).fetchone()
            if (not row or row["state"] != "review" or row["reason"] not in _RECONSIDER
                    or row["expires_at"] <= now or row["created_at"] + self.max_age <= now
                    or row["attempts"] >= min(self.max_attempts, row["attempt_limit"])
                    or not row["byte_count"] or row["payload_json"] is None):
                return False
            decoded = self._decode_record(row)
            reason = (self._authorization_reason(*decoded) if decoded is not None
                      else "payload_corrupt")
            if reason:
                self._review_row(db, receipt_id, reason, now)
                return False
            db.execute("""UPDATE outbox_records SET state='pending',updated_at=?,available_at=?,
                token=NULL,lease_until=NULL,reason='manual_reconsider' WHERE receipt_id=?""", (now, now, receipt_id))
            return True

    def inspect(self):
        """Payload-, identity- and token-free metadata for trusted local inspection."""
        with self._transaction() as db:
            now = self._now(db)
            self._cleanup(db, now)
            return self._metadata(db)

    @staticmethod
    def _metadata(db):
        result = []
        for row in db.execute("""SELECT receipt_id,state,created_at,updated_at,expires_at,
            available_at,attempts,attempt_limit,lease_until,event_id,duplicate,reason,byte_count
            FROM outbox_records ORDER BY created_at,receipt_id"""):
            metadata = dict(row)
            if metadata["duplicate"] is not None:
                metadata["duplicate"] = bool(metadata["duplicate"])
            result.append(metadata)
        return result

    def peek(self):
        """Persisted metadata snapshot without expiry, cleanup, or clock writes."""
        with self._transaction(readonly=True) as db:
            return self._metadata(db)

    def cleanup(self):
        """Run expiry and lease recovery; return payload-free state counts."""
        with self._transaction() as db:
            now = self._now(db)
            self._cleanup(db, now)
            counts = {state: 0 for state in _STATES}
            counts.update({row[0]: row[1] for row in db.execute(
                "SELECT state,count(*) FROM outbox_records GROUP BY state")})
            return counts


def _operator_store(path, config):
    """Use precisely the matching non-secret configuration, never create a DB."""
    from urllib.parse import urlsplit

    names = ("max_records", "max_bytes", "max_age", "max_attempts", "lease_seconds", "allowed_tools")
    fields = {"endpoint", "platform_id", "platform_ids", "sender_id", "sender_ids",
              *("durable_outbox_" + name for name in names)}
    if type(config) is not dict or set(config) != fields:
        raise OutboxError("invalid_operator_config")
    endpoint, actor = config["endpoint"], config["sender_id"]
    if type(endpoint) is not str or type(actor) is not str or not actor.strip():
        raise OutboxError("invalid_operator_config")
    url = urlsplit(endpoint)
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port
            or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment):
        raise OutboxError("invalid_operator_config")
    wire_endpoint = f"http://127.0.0.1:{url.port}/api/v1/astrbot/memory"
    binding = hashlib.sha256(json.dumps([wire_endpoint, actor], ensure_ascii=False).encode("utf-8")).hexdigest()
    options = {name: config["durable_outbox_" + name] for name in names}
    authorization = ReceiptPolicy(config["platform_id"], config["platform_ids"],
                                  actor, config["sender_ids"])
    return DurableOutbox(path, create=False, binding=binding, authorization=authorization, **options)


def main(argv=None):
    """Trusted local administrative entry point; no transport or model imports."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Inspect or reconsider existing durable tool receipts locally")
    parser.add_argument("--db", required=True, help="existing private outbox SQLite file")
    parser.add_argument("--config", required=True,
                        help="exact non-secret endpoint/identity allowlists and six durable_outbox_* options as JSON")
    parser.add_argument("command", choices=("inspect", "reconsider"))
    parser.add_argument("--receipt-id")
    args = parser.parse_args(argv)
    try:
        if ((args.command == "reconsider") != (args.receipt_id is not None)):
            raise OutboxError("invalid_operator_command")
        if args.receipt_id is not None and not re.fullmatch(r"[0-9a-f]{32}", args.receipt_id):
            raise OutboxError("invalid_payload")
        # This file is a dedicated local operator config, not the plugin's
        # full config. Do not preserve or echo its content.
        with open(args.config, encoding="utf-8") as stream:
            config = json.loads(stream.read(65537))
        queue = _operator_store(args.db, config)
        if args.command == "inspect":
            print(json.dumps(queue.peek(), ensure_ascii=False, indent=2))
            return 0
        changed = queue.reconsider(args.receipt_id)
        print(json.dumps({"receipt_id": args.receipt_id, "reconsidered": changed}))
        return 0 if changed else 1
    except Exception:
        # Deliberately avoid traceback, local paths or exception bodies that
        # can contain the contents of a damaged config/SQLite file.
        print("outbox_operator_failed", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
