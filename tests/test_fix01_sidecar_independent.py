"""Independent synthetic checks of actual SQLite journal unlink race.

No application worker, personal memory, API, or production paths.
A real journal's fd provides the post-unlink stat after real SQLite commit;
we substitute this snapshot for lstat to model lookup-before-unlink.
"""
import os
from pathlib import Path
import sqlite3
import stat
import sys
from contextlib import closing

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker.archive import Archive


@pytest.mark.parametrize("replacement,allowed", [
    ("absent", True), ("safe", True), ("symlink", False),
    ("hardlink", False), ("fifo", False), ("persistent_zero", False),
])
def test_real_journal_unlink_observation(tmp_path, monkeypatch, replacement, allowed):
    archive = Archive(tmp_path, "synthetic")
    side = tmp_path / "thinker.db-journal"
    target = tmp_path / "synthetic-sentinel"
    target.write_bytes(b"sentinel")
    original = Path.lstat
    observations = []
    with closing(sqlite3.connect(archive.path)) as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO thinker_runs VALUES "
            "('run','synthetic','rq','s','q','m','now','completed','{}')"
        )
        assert side.is_file()

        def raced(path, *args, **kwargs):
            if path != side:
                return original(path, *args, **kwargs)
            if observations:
                if replacement == "persistent_zero":
                    return observations[0]
                return original(path, *args, **kwargs)
            fd = os.open(path, os.O_RDONLY)
            try:
                before = os.fstat(fd)
                assert before.st_nlink == 1 and stat.S_ISREG(before.st_mode)
                writer.commit()
                after = os.fstat(fd)
                assert after.st_nlink == 0 and stat.S_ISREG(after.st_mode)
                assert (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
                with pytest.raises(FileNotFoundError):
                    original(path)
                observations.append(after)
                if replacement == "safe":
                    path.write_bytes(b"synthetic replacement")
                elif replacement == "symlink":
                    os.symlink(target, path)
                elif replacement == "hardlink":
                    os.link(target, path)
                elif replacement == "fifo":
                    os.mkfifo(path)
                return after
            finally:
                os.close(fd)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "lstat", raced)
            if allowed:
                assert archive._check() == archive.identity
            else:
                with pytest.raises(ValueError, match="档案辅助文件无效"):
                    archive._check()

        assert len(observations) == 1
        assert target.read_bytes() == b"sentinel"
        # Remove the synthetic hostile path before any SQLite read; SQLite
        # could attempt hot-journal recovery or wait forever on a FIFO.
        if replacement in ("safe", "symlink", "hardlink", "fifo"):
            side.unlink()
        assert writer.execute("SELECT run_id FROM thinker_runs").fetchall() == [("run",)]
    assert archive._check() == archive.identity


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_existing_unsafe_sidecar_still_rejected(tmp_path, suffix, kind):
    archive = Archive(tmp_path, "synthetic")
    side = tmp_path / ("thinker.db" + suffix)
    target = tmp_path / "synthetic-sentinel"
    target.write_bytes(b"sentinel")
    if kind == "symlink":
        os.symlink(target, side)
    elif kind == "hardlink":
        os.link(target, side)
    else:
        os.mkfifo(side)
    with pytest.raises(ValueError, match="档案辅助文件无效"):
        archive._check()
    assert target.read_bytes() == b"sentinel"
    side.unlink()
    assert archive._check() == archive.identity


@pytest.mark.parametrize("kind", ["zero_nlink", "replaced", "hardlink", "symlink"])
def test_main_db_identity_checks_unchanged(tmp_path, monkeypatch, kind):
    archive = Archive(tmp_path, "synthetic")
    path = archive.path
    if kind == "zero_nlink":
        original = Path.lstat
        fd = os.open(path, os.O_RDONLY)
        try:
            path.unlink()
            observed = os.fstat(fd)
            assert observed.st_nlink == 0 and stat.S_ISREG(observed.st_mode)
            monkeypatch.setattr(Path, "lstat", lambda p, *a, **kw:
                                observed if p == path else original(p, *a, **kw))
            with pytest.raises(ValueError, match="档案必须是独立普通文件"):
                archive._check()
        finally:
            os.close(fd)
    elif kind == "replaced":
        path.rename(tmp_path / "old-main")
        path.touch()
        with pytest.raises(ValueError, match="档案文件发生变化"):
            with archive.connect():
                pytest.fail("changed main file must not be opened")
    elif kind == "hardlink":
        os.link(path, tmp_path / "alias")
        with pytest.raises(ValueError, match="档案必须是独立普通文件"):
            archive._check()
    else:
        target = tmp_path / "old-main"
        path.rename(target)
        os.symlink(target, path)
        with pytest.raises(ValueError, match="档案必须是独立普通文件"):
            archive._check()
