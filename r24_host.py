"""Trusted standalone-host composition for the isolated R2.4 reader.

This module never changes reflection authority or opens a writable connection
to the selected source. Ordinary chat continues using the original stores.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

_ARCHIVE = "demiurge_r24"
_FILES = ("cyrene_memory.db", "core.db", "livingmemory.db", "thinker.db")
_SUFFIXES = ("", "-journal", "-wal", "-shm")
# Closing an ordinary descriptor to a SQLite file can release process-owned
# POSIX locks. Probe only in a separate process, never in the host process.
_HEADER_PROBE = """
import json, os, stat, sys
def identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
try:
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        raise ValueError
    path, expected = json.loads(raw)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or identity(info) != expected):
            raise ValueError
        header = os.read(fd, 100)
        if identity(os.fstat(fd)) != expected:
            raise ValueError
    finally:
        os.close(fd)
    if len(header) != 100 or header[:16] != b'SQLite format 3\\0' or header[18:20] != b'\\x01\\x01':
        raise ValueError
except (OSError, ValueError):
    raise SystemExit(1)
"""


def _identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    if path.resolve(strict=True) != path:
        raise ValueError
    for suffix in _SUFFIXES[1:]:
        try:
            (path.parent / (path.name + suffix)).lstat()
        except FileNotFoundError:
            continue
        # This pilot accepts frozen DELETE-journal SQLite snapshots only.
        # Refusing sidecars avoids creating/modifying shared WAL bookkeeping.
        raise ValueError
    return (info.st_dev, info.st_ino, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True, repr=False)
class _FrozenBinding:
    source: Path
    fingerprint: tuple
    delegate: object

    @property
    def identity(self):
        return (*self.delegate.identity, *self.fingerprint)

    def check(self):
        from .demiurge_r24.memory_port.contracts import MemoryUnavailable

        try:
            if _identity(self.source) != self.fingerprint:
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            raise MemoryUnavailable() from None

    def open(self, owner, scope):
        self.check()
        # Original binding retains exact owner and canonical inode checks.
        return _FrozenPort(self, self.delegate.open(owner, scope))


@dataclass(frozen=True, repr=False)
class _FrozenPort:
    binding: _FrozenBinding
    delegate: object

    def _read(self, operation, *args, **kwargs):
        self.binding.check()
        result = operation(*args, **kwargs)
        # A change during the query must not deliver those results. This
        # metadata guard assumes a trusted frozen directory, not an adversarial
        # filesystem capable of replacing and restoring paths between checks.
        self.binding.check()
        return result

    def query(self, *args, **kwargs):
        return self._read(self.delegate.query, *args, **kwargs)

    def query_with_stats(self, *args, **kwargs):
        return self._read(self.delegate.query_with_stats, *args, **kwargs)

    def link_availability(self, *args, **kwargs):
        return self._read(self.delegate.link_availability, *args, **kwargs)

    def snapshot(self, *args, **kwargs):
        return self._read(self.delegate.snapshot, *args, **kwargs)



def _source(raw, directory):
    if type(raw) is not str or not raw:
        raise ValueError("R2.4 必须明确配置独立记忆源")
    try:
        path = Path(raw)
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ValueError
        fingerprint = _identity(path)
        if directory / _ARCHIVE in path.parents:
            raise ValueError
        for name in _FILES:
            for suffix in _SUFFIXES:
                other = directory / (name + suffix)
                # Never let ordinary chat initialization write the selected source.
                if path == other or (other.exists() and other.samefile(path)):
                    raise ValueError
        probe = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", _HEADER_PROBE],
            input=json.dumps([str(path), fingerprint]).encode("utf-8"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=3, check=False,
        )
        if probe.returncode or _identity(path) != fingerprint:
            raise ValueError
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                     timeout=0.5)) as db:
            db.execute("PRAGMA query_only=ON")
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables.intersection({"event_stream", "l0_profile", "l1_working",
                                    "l2_events", "tasks", "relationship_state"}):
            raise ValueError
        if _identity(path) != fingerprint:
            raise ValueError
        return path, fingerprint
    except (OSError, ValueError, RuntimeError, sqlite3.Error, UnicodeError,
            subprocess.SubprocessError):
        raise ValueError("R2.4 记忆源不可用、非冻结快照或与宿主可写数据重叠") from None


def _archive(directory, *, create=False):
    path = directory / _ARCHIVE
    try:
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                return path
            raise
        # Reject symlinked or shared directories and files. Do not chmod or
        # silently adopt an existing archive whose trust properties differ.
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            raise ValueError
        for suffix in _SUFFIXES:
            try:
                info = (path / ("thinker.db" + suffix)).lstat()
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise ValueError
        return path
    except (OSError, ValueError, RuntimeError):
        raise ValueError("R2.4 档案目录或文件不符合隔离要求") from None


@dataclass(frozen=True)
class Prepared:
    source: Path
    fingerprint: tuple
    options: dict
    models: dict

    def build(self, directory, owner):
        from .demiurge_r24.memory_port.host import build_reader

        try:
            if _identity(self.source) != self.fingerprint:
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            raise ValueError("R2.4 记忆源在启动期间发生变化") from None
        archive = _archive(directory, create=True)
        service = build_reader(archive, owner, self.options, self.models,
                               database=self.source)
        if service is None:
            raise ValueError("R2.4 思考模块配置或档案不可用")
        service._memory = _FrozenBinding(self.source, self.fingerprint, service._memory)
        return service


def prepare(directory, settings, owner, reflection_mode, *, test_models=None):
    """Validate the opt-in path before constructing normal host stores."""
    if "demiurge_r24" not in settings:
        return None
    raw = settings["demiurge_r24"]
    if not isinstance(raw, dict) or type(raw.get("enabled", False)) is not bool:
        raise ValueError("R2.4 启用配置无效")
    if not raw.get("enabled", False):
        return None
    if set(raw) - {"enabled", "database", "thinker", "model_port", "allow_network"}:
        raise ValueError("R2.4 宿主配置含未知字段")
    old = settings.get("thinker", {})
    if (not isinstance(old, dict) or
            type(old.get("enabled", False)) is not bool or old.get("enabled")):
        raise ValueError("旧思考模块与 R2.4 不得同时启用")
    if type(owner) is not str or not owner.strip() or "owner_user_id" not in settings:
        raise ValueError("R2.4 需要显式宿主账号")
    try:
        owner.encode("utf-8")
    except UnicodeError:
        raise ValueError("R2.4 宿主账号无效") from None
    reflection = settings.get("memory", {}).get("reflection", {})
    if (reflection_mode != "off" or not isinstance(reflection, dict)
            or reflection.get("mode", "") not in ("", "off")
            or reflection.get("enabled", False) is not False):
        raise ValueError("R2.4 试点不接入反思授权")
    options = raw.get("thinker")
    if not isinstance(options, dict) or options.get("enabled", True) is not True:
        raise ValueError("R2.4 思考配置无效")
    if options.get("reflection", {}) != {}:
        raise ValueError("R2.4 试点不接入反思授权")
    if set(options) - {"enabled", "model", "models", "fallback_model",
                       "request_timeout_seconds", "scopes", "system_prompt",
                       "timeout_seconds", "retrieval", "scheduler", "reflection",
                       "rates_per_million"}:
        raise ValueError("R2.4 思考配置含未知字段")
    scheduling = options.get("scheduler", {})
    if not isinstance(scheduling, dict):
        raise ValueError("R2.4 后台作业配置无效")
    plans = scheduling.get("plans", {})
    if not isinstance(plans, dict) or plans not in ({}, {"enabled": False}):
        raise ValueError("R2.4 试点不启用自主计划")
    from .demiurge_r24.thinker import inference, memory_access, retrieval
    from .demiurge_r24.thinker.jobs import settings as job_settings
    from .r24_model_bridge import prepare_r24_models

    options, models = prepare_r24_models(
        {**options, "enabled": True}, raw.get("model_port"),
        allow_network=raw.get("allow_network", False), test_models=test_models,
    )
    if set(models).intersection(settings.get("models", {})):
        raise ValueError("R2.4 模型不得使用普通聊天别名")
    # The vendored builder validates again. Preflight using its own validators
    # avoids creating an archive for a malformed config (notably scheduler).
    inference.clients(options, models, None)
    inference.validate_prompt(options.get("system_prompt", ""))
    retrieval.limits(options.get("retrieval", {}))
    scopes = options.get("scopes")
    if not isinstance(scopes, dict) or not scopes or len(scopes) > 32:
        raise ValueError("R2.4 授权范围无效")
    for name, scope in scopes.items():
        if type(name) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name):
            raise ValueError("R2.4 授权范围编号无效")
        memory_access.validate_scope(scope)
    timeout = options.get("timeout_seconds", 30)
    if type(timeout) not in (float, int) or not 0 < timeout <= 120:
        raise ValueError("R2.4 思考超时无效")
    if type(scheduling.get("enabled", False)) is not bool:
        raise ValueError("R2.4 后台作业配置无效")
    if scheduling.get("enabled"):
        job_settings(scheduling)
    source, fingerprint = _source(raw.get("database"), directory)
    _archive(directory)
    return Prepared(source, fingerprint, options, models)
