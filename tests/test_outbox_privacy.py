"""Synthetic filesystem/credential controls; no external service or real data."""
import os
from pathlib import Path
import socket
import sqlite3
import stat
from contextlib import closing

import pytest

from outbox_privacy import OutboxPrivacyError, secure_connect, validate_persistable

IDENTITY = dict(platform_id="fixture", sender_id="owner", session_id="session",
                source_actor="chatui")
PAYLOAD = dict(receipt_id="a" * 32, name="check_status", arguments="{'units': 2}",
               output="synthetic result: ready")


def test_explicit_allowlist_and_unchanged_record():
    original = dict(PAYLOAD)
    with pytest.raises(OutboxPrivacyError, match="tool_not_approved"):
        validate_persistable(IDENTITY, PAYLOAD)
    validate_persistable(IDENTITY, PAYLOAD, ["check_status"])
    validate_persistable({k: v for k, v in IDENTITY.items() if k != "source_actor"},
                         PAYLOAD, ("check_status",))
    assert PAYLOAD == original
    for approved in ("check_status", [None], ["bad name"]):
        with pytest.raises(OutboxPrivacyError, match="invalid_tool_allowlist"):
            validate_persistable(IDENTITY, PAYLOAD, approved)


@pytest.mark.parametrize("value", [
    "password=fixturevalue",
    "prefixpassword=fixturevalue",   # prior reflection boundary case
    '{"api_key":"fixturevalue"}',
    "Authorization: Bearer syntheticsecret",
    "Set-Cookie: session=fixturevalue",
    "密码：测试值", "访问令牌=测试值",
    "ＰＡＳＳＷＯＲＤ＝fixture",
    "pass%77ord=fixture",
    "\\u0070assword=fixture",
    "https://synthetic:user@example.invalid",
    "-----BEGIN PRIVATE KEY-----\nsynthetic\n-----END PRIVATE KEY-----",
    "sk-synthetic0123456789",
    "eyJfakeheader.fakepayload.fakesignature",
    "a" * 48,                      # opaque token/encoded value
    "pass\u200bword=fixture",
    "data\x00hidden",
    "pin=1234",
])
@pytest.mark.parametrize("field", ["arguments", "output"])
def test_complete_record_rejected_not_mutated_or_logged(value, field):
    payload = {**PAYLOAD, field: value}
    with pytest.raises(OutboxPrivacyError, match="^sensitive_payload$") as exc:
        validate_persistable(IDENTITY, payload, ["check_status"])
    assert str(exc.value) == "sensitive_payload"
    assert payload[field] == value


@pytest.mark.parametrize("field,value", [
    ("name", "invalid name"), ("arguments", {"secret": "fixture"}), ("output", b"bytes"),
    ("receipt_id", "not-a-receipt"), ("arguments", "a" * 301),
    ("output", "x" * 200001),
    ("output", "\ud800"),
])
def test_invalid_shape_and_bounds(field, value):
    with pytest.raises(OutboxPrivacyError):
        validate_persistable(IDENTITY, {**PAYLOAD, field: value}, ["check_status"])


def test_identity_field_authority_not_coercion():
    with pytest.raises(OutboxPrivacyError, match="invalid_identity"):
        validate_persistable({**IDENTITY, "authorization": "synthetic"}, PAYLOAD, ["check_status"])
    with pytest.raises(OutboxPrivacyError, match="sensitive_payload"):
        validate_persistable({**IDENTITY, "source_actor": "prefixpassword"}, PAYLOAD, ["check_status"])
    with pytest.raises(OutboxPrivacyError, match="invalid_identity"):
        validate_persistable({**IDENTITY, "session_id": 123}, PAYLOAD, ["check_status"])


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def test_private_database_journal_and_payload_removal(tmp_path):
    path = tmp_path / "queue" / "outbox.db"
    marker = "unique synthetic marker for deletion"
    with closing(secure_connect(path)) as db:
        assert mode(path.parent) == 0o700 and mode(path) == 0o600
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert db.execute("PRAGMA secure_delete").fetchone()[0] == 1
        assert db.execute("PRAGMA temp_store").fetchone()[0] == 2
        db.execute("CREATE TABLE fixture(payload TEXT)")
        db.commit()
        db.execute("INSERT INTO fixture VALUES (?)", (marker,))
        journal = path.with_name(path.name + "-journal")
        assert journal.exists() and mode(journal) == 0o600
        db.commit()
        assert not journal.exists()
        assert marker.encode() in path.read_bytes()
        db.execute("DELETE FROM fixture")
        db.commit()
    assert marker.encode() not in path.read_bytes()
    ident = (path.stat().st_dev, path.stat().st_ino)
    with closing(secure_connect(path, expected_identity=ident)) as db:
        assert db.execute("SELECT count(*) FROM fixture").fetchone()[0] == 0


def private_dir(tmp_path):
    directory = tmp_path / "queue"
    directory.mkdir(mode=0o700)
    return directory


def test_directory_symlink_rejected(tmp_path):
    directory = private_dir(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(directory, target_is_directory=True)
    with pytest.raises(OutboxPrivacyError, match="unsafe_queue_directory"):
        secure_connect(link / "outbox.db")
    assert not list(directory.iterdir())


def test_ancestor_symlink_rejected(tmp_path):
    directory = private_dir(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(directory, target_is_directory=True)
    with pytest.raises(OutboxPrivacyError, match="unsafe_queue_directory"):
        secure_connect(link / "nested" / "outbox.db")
    assert not list(directory.iterdir())


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "socket", "directory", "world"])
def test_database_file_unsafe_no_target_mutation(tmp_path, kind):
    directory = private_dir(tmp_path)
    other = tmp_path / "canary"
    other.write_text("synthetic untouched")
    other.chmod(0o600)
    path = directory / "outbox.db"
    sock = None
    if kind == "symlink":
        path.symlink_to(other)
    elif kind == "hardlink":
        os.link(other, path)
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind == "socket":
        try:
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(str(path))
        except PermissionError:
            if sock is not None:
                sock.close()
            pytest.skip("AF_UNIX sockets are unavailable in this sandbox")
    elif kind == "directory":
        path.mkdir(mode=0o700)
    else:
        path.write_text("unsafe file")
        path.chmod(0o644)
    try:
        with pytest.raises(OutboxPrivacyError, match="unsafe_queue_file"):
            secure_connect(path)
    finally:
        if sock is not None:
            sock.close()
    assert other.read_text() == "synthetic untouched"
    if kind == "world":
        assert mode(path) == 0o644 and path.read_text() == "unsafe file"


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "world"])
def test_sidecar_unsafe_never_followed(tmp_path, suffix, kind):
    path = tmp_path / "queue" / "outbox.db"
    with closing(secure_connect(path)) as db:
        db.execute("CREATE TABLE canary(value TEXT)")
        db.commit()
    original = path.read_bytes()
    other = tmp_path / "untouched"
    other.write_text("synthetic canary")
    other.chmod(0o600)
    side = path.with_name(path.name + suffix)
    if kind == "symlink":
        side.symlink_to(other)
    elif kind == "hardlink":
        os.link(other, side)
    elif kind == "fifo":
        os.mkfifo(side, 0o600)
    else:
        side.write_text("unsafe")
        side.chmod(0o644)
    with pytest.raises(OutboxPrivacyError, match="unsafe_queue_sidecar"):
        secure_connect(path)
    assert path.read_bytes() == original
    assert other.read_text() == "synthetic canary"


def test_insecure_private_dir_or_unsafe_parent_rejected(tmp_path):
    directory = private_dir(tmp_path)
    directory.chmod(0o755)
    with pytest.raises(OutboxPrivacyError, match="unsafe_queue_directory"):
        secure_connect(directory / "outbox.db")
    assert mode(directory) == 0o755 and not list(directory.iterdir())
    directory.chmod(0o777)
    with pytest.raises(OutboxPrivacyError, match="unsafe_queue_parent"):
        secure_connect(directory / "nested" / "outbox.db")
    assert not list(directory.iterdir())


def test_backup_and_orphan_sidecar_fail_closed(tmp_path):
    directory = private_dir(tmp_path)
    path = directory / "outbox.db"
    backup = directory / "outbox.db.bak"
    backup.write_text("synthetic backup")
    backup.chmod(0o600)
    with pytest.raises(OutboxPrivacyError, match="unexpected_queue_file"):
        secure_connect(path)
    assert backup.read_text() == "synthetic backup" and not path.exists()
    backup.unlink()
    sidecar = directory / "outbox.db-journal"
    sidecar.write_text("synthetic orphan")
    sidecar.chmod(0o600)
    with pytest.raises(OutboxPrivacyError, match="orphan_queue_sidecar"):
        secure_connect(path)
    assert not path.exists() and sidecar.read_text() == "synthetic orphan"


def test_runtime_replacement_and_corrupt_database_not_recreated(tmp_path):
    path = tmp_path / "queue" / "outbox.db"
    with closing(secure_connect(path)) as db:
        db.execute("CREATE TABLE canary(value TEXT)")
        db.commit()
    ident = (path.stat().st_dev, path.stat().st_ino)
    saved = tmp_path / "original"
    path.rename(saved)
    with pytest.raises(FileNotFoundError):
        secure_connect(path, expected_identity=ident)
    assert not path.exists()
    path.write_bytes(b"synthetic corrupt fixture")
    path.chmod(0o600)
    with pytest.raises(OutboxPrivacyError, match="queue_replaced"):
        secure_connect(path, expected_identity=ident)
    with pytest.raises(sqlite3.DatabaseError):
        secure_connect(path)
    assert path.read_bytes() == b"synthetic corrupt fixture"


def test_existing_wal_database_does_not_get_converted(tmp_path):
    directory = private_dir(tmp_path)
    path = directory / "outbox.db"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db.execute("CREATE TABLE canary(value TEXT)")
        db.execute("INSERT INTO canary VALUES ('synthetic')")
        db.commit()
    assert mode(path) == 0o600
    original = path.read_bytes()
    with pytest.raises(OutboxPrivacyError, match="unsupported_queue_journal"):
        secure_connect(path)
    assert path.read_bytes() == original


def test_path_traversal_rejected(tmp_path):
    directory = private_dir(tmp_path)
    with pytest.raises(OutboxPrivacyError, match="unsafe_queue_path"):
        secure_connect(directory / ".." / "other" / "outbox.db")
    assert not (tmp_path / "other").exists()
