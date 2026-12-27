"""Fail-closed local security boundary for the opt-in tool receipt outbox.

This is a private POSIX directory policy and conservative credential screen,
not encryption or general-purpose DLP. An operator must approve specific
low-risk tool names; arbitrary outputs are not eligible by default. Never
change a receipt's payload to make it persistable.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import stat
import unicodedata
from urllib.parse import unquote


class OutboxPrivacyError(ValueError):
    """Errors are fixed reason codes; never include caller content or paths."""


_TOOL = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_RECEIPT = re.compile(r"[0-9a-f]{32}\Z")
_IDENTITY = re.compile(r"[A-Za-z0-9_.:/@+\-]{1,256}\Z")
_INVISIBLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
# Intentionally broad: a false positive means explicitly unconfirmed delivery,
# not a plaintext write. Match labels even inside larger words (including
# prefixpassword=...), values are not needed to decide.
_LABEL = re.compile(
    r"api[\s_.-]*key|access[\s_.-]*key|session[\s_.-]*key|access[\s_.-]*token|refresh[\s_.-]*token|password|passwd|passphrase|passcode|"
    r"(?<![a-z])pwd(?![a-z])|secret|token|private[\s_.-]*key|authorization|"
    r"credential|cookie|bearer\s+|basic\s+[A-Za-z0-9+/=]{6,}|(?<![a-z])(?:key|otp|pin)\s*[=:：]|"
    r"密码|口令|密钥|令牌|授权码|凭据|身份证|银行卡|手机号", re.I)
_TOKEN = re.compile(
    r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|"
    r"github_pat_[A-Za-z0-9_]{8,}|xox[baprs]-[A-Za-z0-9-]{8,}|"
    r"AIza[A-Za-z0-9_-]{25,}|AKIA[A-Z0-9]{12,}|"
    r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"[a-z][a-z0-9+.-]*://[^\s/@]+:[^\s/@]+@", re.I)
# Opaque strings in content may be a key, digest, or encoded sensitive file.
# Avoid treating normal session/receipt identifiers as tool content.
_OPAQUE = re.compile(r"[A-Za-z0-9_+/=-]{32,}")
_ESCAPE = re.compile(r"\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|U[0-9a-fA-F]{8})")
_ALLOWED_SIDECARS = ("-journal", "-wal", "-shm")


def _require(condition, reason):
    if not condition:
        raise OutboxPrivacyError(reason)


def _screen(value, *, content):
    _require(isinstance(value, str), "invalid_payload")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise OutboxPrivacyError("invalid_payload") from None
    # NFKC and URL decoding are only for detection, never persisted rewrites.
    check = unicodedata.normalize("NFKC", value)
    for _ in range(3):
        _require(not (_INVISIBLE.search(check) or _LABEL.search(check)
                     or _TOKEN.search(check) or _ESCAPE.search(check)
                     or (content and _OPAQUE.search(check))), "sensitive_payload")
        decoded = unquote(check, errors="replace")
        if decoded == check:
            return
        check = unicodedata.normalize("NFKC", decoded)
    # Deeply encoded material is not a suitable plaintext record.
    raise OutboxPrivacyError("sensitive_payload")


def validate_persistable(identity, payload, allowed_tools=()):
    """Authorize and screen the complete immutable record before disk writes.

    The allowlist is an explicit operator assertion about low-risk tool output.
    It never overrides the credential screen. Unknown, malformed, suspicious or
    oversized records fail closed without persisting even a partial payload.
    """
    _require(isinstance(allowed_tools, (list, tuple, set, frozenset))
             and len(allowed_tools) <= 128
             and all(isinstance(x, str) and _TOOL.fullmatch(x) for x in allowed_tools),
             "invalid_tool_allowlist")
    _require(isinstance(identity, dict)
             and set(identity) in ({"platform_id", "sender_id", "session_id"},
                                   {"platform_id", "sender_id", "session_id", "source_actor"}),
             "invalid_identity")
    for value in identity.values():
        _require(isinstance(value, str) and _IDENTITY.fullmatch(value), "invalid_identity")
        _screen(value, content=False)
    _require(isinstance(payload, dict)
             and set(payload) == {"receipt_id", "name", "arguments", "output"},
             "invalid_payload")
    receipt, name, args, output = (payload[k] for k in ("receipt_id", "name", "arguments", "output"))
    _require(isinstance(receipt, str) and _RECEIPT.fullmatch(receipt)
             and isinstance(name, str) and _TOOL.fullmatch(name)
             and isinstance(args, str) and len(args) <= 300
             and isinstance(output, str) and len(output) <= 200000, "invalid_payload")
    _require(name in allowed_tools, "tool_not_approved")
    for value in (name, args, output):
        _screen(value, content=True)


def _path(value):
    # No best-effort insecure Windows fallback; this version requires POSIX
    # directory and file ownership/mode semantics.
    _require(os.name == "posix" and hasattr(os, "geteuid")
             and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"),
             "unsupported_queue_security")
    path = Path(value)
    _require(".." not in path.parts and path.name not in ("", ".", "..")
             and path.parent != Path("."), "unsafe_queue_path")
    return path.absolute()


def _directory_info(path, *, private):
    info = path.lstat()
    uid = os.geteuid()
    _require(stat.S_ISDIR(info.st_mode), "unsafe_queue_directory")
    if private:
        _require(info.st_uid == uid and stat.S_IMODE(info.st_mode) == 0o700,
                 "unsafe_queue_directory")
    else:
        # Trust only own/root parents. Sticky shared tmp directories are safe
        # against namespace replacement by unrelated unprivileged users.
        mode = stat.S_IMODE(info.st_mode)
        _require(info.st_uid in (uid, 0)
                 and (not mode & 0o022 or bool(mode & stat.S_ISVTX)),
                 "unsafe_queue_parent")
    return info.st_dev, info.st_ino


def _check_ancestors(path):
    for ancestor in reversed(path.parents):
        _directory_info(ancestor, private=False)


def _file_info(path, *, sidecar=False):
    try:
        info = path.lstat()
        if sidecar and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
            # A competing SQLite close may just have unlinked its journal.
            # Recheck once instead of trusting an already-unlinked inode.
            info = path.lstat()
    except FileNotFoundError:
        if sidecar:
            return None
        raise
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and info.st_uid == os.geteuid()
             and stat.S_IMODE(info.st_mode) == 0o600,
             "unsafe_queue_sidecar" if sidecar else "unsafe_queue_file")
    return info.st_dev, info.st_ino


def _check(path, expected_identity=None):
    _check_ancestors(path.parent)
    directory = _directory_info(path.parent, private=True)
    file = _file_info(path)
    _require(expected_identity is None or file == expected_identity, "queue_replaced")
    allowed = {path.name, *(path.name + suffix for suffix in _ALLOWED_SIDECARS)}
    # No backups, exports, or other uncontrolled files inside the active dir.
    _require(all(entry in allowed for entry in os.listdir(path.parent)),
             "unexpected_queue_file")
    for suffix in _ALLOWED_SIDECARS:
        _file_info(path.with_name(path.name + suffix), sidecar=True)
    return directory, file


def _fsync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _prepare(path, expected_identity):
    _check_ancestors(path.parent)
    if expected_identity is None:
        try:
            path.parent.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            _fsync_directory(path.parent.parent)
    _directory_info(path.parent, private=True)
    if expected_identity is None:
        # Check directory entries before creating the database. Leave any
        # unexpected backup or corrupt file untouched for operator review.
        allowed = {path.name, *(path.name + suffix for suffix in _ALLOWED_SIDECARS)}
        _require(all(entry in allowed for entry in os.listdir(path.parent)),
                 "unexpected_queue_file")
        # Never construct a new database from leftover journal data. Check
        # the main file again: another legitimate process may have just
        # created it while we inspected the directory.
        for suffix in _ALLOWED_SIDECARS:
            side = _file_info(path.with_name(path.name + suffix), sidecar=True)
            if side is not None:
                try:
                    _file_info(path)
                except FileNotFoundError:
                    raise OutboxPrivacyError("orphan_queue_sidecar") from None
        try:
            fd = os.open(path, os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            _fsync_directory(path.parent)
    return _check(path, expected_identity)


def secure_connect(path, *, timeout=.2, expected_identity=None):
    """Open a guarded SQLite connection in its own private directory.

    Validate before SQLite touches the path and after opening. On an active
    queue pass the pinned (device,inode), preventing silent file recreation or
    replacement. Directory exclusivity protects against unrelated OS users;
    this is not protection from a hostile process running as the same uid
    (or root), privileged backups, or filesystem/device remanence.
    """
    path = _path(path)
    before = _prepare(path, expected_identity)
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=timeout)
    try:
        _require(_check(path, expected_identity) == before, "queue_replaced")
        # A newly created queue uses DELETE, avoiding persistent -wal/-shm.
        # Never checkpoint/reconfigure an unexpected pre-existing WAL DB.
        _require(db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete",
                 "unsupported_queue_journal")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA trusted_schema=OFF")
        _require(db.execute("PRAGMA secure_delete=ON").fetchone()[0] == 1,
                 "unsupported_secure_delete")
        _require(_check(path, expected_identity) == before, "queue_replaced")
    except BaseException:
        db.close()
        raise
    return db
