"""Fail closed *before* opening a store in the POSIX-only synthetic drill.

Only the fixture host supplies a root or passes a seal to its spawned child.
Neither is a request credential. This is a point-in-time check, not a defense
against a hostile process, mount changes or an untrusted Python interpreter.
"""
from __future__ import annotations

import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

_PIN = "d09603c5e50df05321a12b9efb05b4f9957f8330"
_REPO = Path(__file__).resolve().parents[3]
_SOURCES = (
    "main.py", "storage.py", "_conf_schema.json", "data_reader.py",
    "commitment_entry.py", "embedding_engine.py", "page_api.py", "recall.py",
    "experiments/project_memory_plan/binding/adapter.py",
    "experiments/project_memory_plan/schema/project_store.py",
    "experiments/project_memory_plan/schema/project_store.sql",
    "experiments/project_memory_plan/policy/share_policy.py",
    "experiments/project_memory_plan/sharing/gateway.py",
    "experiments/project_memory_plan/writeback/service.py",
)
_DIGEST = "8b31376f8d7f6c257787d81c243e3c018f56762199513525bed231723c674d1b"
_FILES = {"ordinary.sqlite3": 1129926482, "pilot.sqlite3": 1129927245}
_AMBIENT = {"CYRENE_DB", "CYRENE_PILOT_DB", "LIVINGMEMORY_DB", "COMMITMENT_DB", "CORE_SHADOW_DB"}
_ACTIVE = {}
_SEALED = set()


class IsolationError(ValueError):
    """Fixed reason only: do not log paths, config fragments or OS messages."""


def _sources():
    # Offline LF source-byte pin, NOT a claim about git HEAD or a loaded host.
    digest = sha256()
    try:
        for name in _SOURCES:
            path = _REPO / name
            if path.resolve(strict=True) != path or not path.is_file():
                raise IsolationError("source_mismatch")
            digest.update(name.encode("ascii") + b"\0" + sha256(path.read_bytes()).digest())
    except (OSError, RuntimeError):
        raise IsolationError("source_mismatch") from None
    if digest.hexdigest() != _DIGEST:
        raise IsolationError("source_mismatch")


def fixture_config(root: Path) -> dict:
    """Explicit fixture manifest, not an AstrBot plugin configuration."""
    return {
        "scope": "synthetic_only", "source_pin": _PIN,
        "ordinary_db": str(root / "ordinary.sqlite3"), "pilot_db": str(root / "pilot.sqlite3"),
        "livingmemory_compat": {"enabled": False, "db_path": ""},
        "memory_injection": {"enabled": False, "inject_livingmemory": False},
        "embedding": {"enabled": False}, "reflection": {"enabled": False},
        "commitment_db": "", "commitment_subject_map": "",
        "core_shadow_db": "", "core_shadow_subject_map": "",
    }


def _exact(actual, expected):
    if type(actual) is not type(expected):
        return False  # including 0 passed for False
    if type(expected) is dict:
        return (all(type(k) is str for k in actual) and actual.keys() == expected.keys()
                and all(_exact(actual[k], v) for k, v in expected.items()))
    return actual == expected


def _id(info):
    return info.st_dev, info.st_ino


@contextmanager
def fixture_root():
    # Never honor TMPDIR, an arbitrary caller path, or an existing empty folder.
    with TemporaryDirectory(prefix="cyrene-wire-", dir="/tmp") as name, ExitStack() as pins:
        root = Path(name)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        pins.callback(os.close, fd)
        _ACTIVE[root] = (os.getpid(), os.fstat(fd), pins)
        try:
            yield root
        finally:
            _SEALED.discard(root)
            del _ACTIVE[root]


@dataclass(frozen=True, repr=False)
class _Seal:
    root: Path
    directory: tuple
    files: tuple


def _directory(root, expected):
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != os.geteuid() or _id(info) != expected
            or root.resolve(strict=True) != root):
        raise IsolationError("fixture_root")


def _files(root, directory, pins, expected=None):
    # No journal, stray file, stale DB, symlink or hardlink, even on restart.
    if set(os.listdir(root)) != _FILES.keys():
        raise IsolationError("layout")
    ids = []
    for name, marker in _FILES.items():
        path = root / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_dev != directory[0]
                or _id(info) in ids):
            raise IsolationError("layout")
        if expected is not None and _id(info) != expected[len(ids)]:
            raise IsolationError("restart_changed")
        # Parent retains read-only descriptors until cleanup to pin the inodes
        # even if a file gets unlinked and recreated at the very same path.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        pins.callback(os.close, fd)
        if _id(os.fstat(fd)) != _id(info):
            raise IsolationError("layout")
        h = os.read(fd, 72)
        if (h[:16] != b"SQLite format 3\0" or h[18:20] != b"\1\1"
                or int.from_bytes(h[60:64], "big") != 1
                or int.from_bytes(h[68:72], "big") != marker):
            raise IsolationError("layout")
        ids.append(_id(info))
    return tuple(ids)


@dataclass(frozen=True, repr=False)
class _Ready:
    ordinary_db: Path
    pilot_db: Path
    _directory_id: tuple
    _reopened: bool

    def seal(self):
        """After both initializers close, pin identity, not mutable business rows."""
        root = self.ordinary_db.parent
        if self._reopened or root not in _ACTIVE or _ACTIVE[root][0] != os.getpid():
            raise IsolationError("fixture_root")
        if root in _SEALED:
            raise IsolationError("restart_changed")  # never re-pin a replacement
        try:
            _directory(root, self._directory_id)
            with ExitStack() as pins:
                files = _files(root, self._directory_id, pins)
                _ACTIVE[root][2].enter_context(pins.pop_all())
                _SEALED.add(root)
                return _Seal(root, self._directory_id, files)
        except (OSError, RuntimeError):
            raise IsolationError("layout") from None

    def receipt(self):
        return {
            "scope": "synthetic_only", "phase": "restart" if self._reopened else "new",
            "source_pin": _PIN, "verified_sources": len(_SOURCES),
            "ordinary_db": "explicit_fixture", "pilot_db": "separate_fixture",
            "ambient_db": "absent", "livingmemory": "off", "commitments": "off",
        }


def preflight(root: Path, config: dict, *, restart=None) -> _Ready:
    """Validate before either initializer. Never connect to or create a database."""
    if type(root) is not type(Path()) or root.parent != Path("/tmp"):
        raise IsolationError("fixture_root")
    if restart is None:
        if root not in _ACTIVE or _ACTIVE[root][0] != os.getpid():
            raise IsolationError("fixture_root")
        original = _ACTIVE[root][1]
        directory = _id(original)
    elif (type(restart) is _Seal and restart.root == root
          and type(restart.files) is tuple and len(restart.files) == len(_FILES)):
        directory = restart.directory
    else:
        raise IsolationError("restart_changed")

    if _AMBIENT.intersection(os.environ):
        raise IsolationError("ambient_db")
    if not _exact(config, fixture_config(root)):
        raise IsolationError("configuration")
    _sources()
    try:
        _directory(root, directory)
        if restart is None:
            if os.listdir(root) or root.lstat().st_ctime_ns != original.st_ctime_ns:
                raise IsolationError("not_empty")
        else:
            with ExitStack() as pins:
                _files(root, directory, pins, restart.files)
    except (OSError, RuntimeError):
        raise IsolationError("layout") from None
    return _Ready(root / "ordinary.sqlite3", root / "pilot.sqlite3", directory, restart is not None)
