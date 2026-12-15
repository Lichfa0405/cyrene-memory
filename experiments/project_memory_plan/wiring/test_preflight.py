"""Negative controls run entirely inside disposable fixture roots."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from experiments.project_memory_plan.schema.project_store import Actor, Session, Store
from experiments.project_memory_plan.wiring import preflight as gate
from experiments.project_memory_plan.wiring.legacy import LegacyService


class PreflightTests(TestCase):
    def setUp(self):
        self.root = self.enterContext(gate.fixture_root())
        self.config = gate.fixture_config(self.root)

    def reject(self, reason, *, root=None, config=None, restart=None):
        with patch("sqlite3.connect", side_effect=AssertionError("DB opened during preflight")):
            with self.assertRaises(gate.IsolationError) as caught:
                gate.preflight(self.root if root is None else root,
                               self.config if config is None else config, restart=restart)
        self.assertEqual(str(caught.exception), reason)

    def initialized(self):
        ready = gate.preflight(self.root, self.config)
        owner = Actor("chatui:mock:local:bot", "test")
        store = Store(ready.pilot_db)
        ordinary = LegacyService(store, owner, path=ready.ordinary_db)
        ordinary.seed_ordinary(Session(owner, "ordinary"), "control")
        return ready, ready.seal()

    def test_fresh_gate_never_opens_sqlite_or_echoes_paths(self):
        with patch("sqlite3.connect", side_effect=AssertionError("unexpected boot")):
            ready = gate.preflight(self.root, self.config)
        self.assertFalse(list(self.root.iterdir()))
        self.assertNotEqual(ready.ordinary_db, ready.pilot_db)
        evidence = json.dumps(ready.receipt())
        self.assertNotIn(str(self.root), evidence + repr(ready))
        self.assertEqual(ready.receipt()["phase"], "new")
        self.assertEqual(ready.receipt()["verified_sources"], 14)

    def test_disable_unused_readers_and_all_commitment_aliases_before_boot(self):
        invalid = {
            "commitment_db": "outside", "core_shadow_db": "outside",
            "commitment_subject_map": "{}", "core_shadow_subject_map": {"fake": {}},
            "livingmemory_compat": {"enabled": True, "db_path": ""},
            "memory_injection": {"enabled": False, "inject_livingmemory": True},
            "embedding": {"enabled": 0}, "reflection": {"enabled": True},
            "new_reader": {}, "scope": "production", "source_pin": "main",
        }
        for key, value in invalid.items():
            with self.subTest(key=key):
                self.reject("configuration", config={**self.config, key: value})
        self.reject("configuration", config={**self.config, "livingmemory_compat":
                                             {"enabled": False, "db_path": "unused.db"}})
        for key in self.config:
            self.reject("configuration", config={k: v for k, v in self.config.items() if k != key})
        self.assertFalse(list(self.root.iterdir()))

    def test_no_ambient_default_relative_uri_escape_or_same_file(self):
        for field in ("ordinary_db", "pilot_db"):
            for value in (None, "", "local.db", ":memory:", "file:other.sqlite3?mode=ro",
                          str(self.root / ".." / "other.db"), self.config[
                              "ordinary_db" if field == "pilot_db" else "pilot_db"]):
                self.reject("configuration", config={**self.config, field: value})
        for key in ("CYRENE_DB", "CYRENE_PILOT_DB", "CORE_SHADOW_DB",
                    "COMMITMENT_DB", "LIVINGMEMORY_DB"):
            with patch.dict(os.environ, {key: ""}):
                self.reject("ambient_db")
        self.assertFalse(list(self.root.iterdir()))

    def test_no_unissued_root_or_source_drift(self):
        self.reject("fixture_root", root=Path("relative"))
        self.reject("fixture_root", root=self.root.with_name(self.root.name + "-unissued"))
        with patch.object(gate, "_DIGEST", "0" * 64):
            self.reject("source_mismatch")
        self.assertFalse(list(self.root.iterdir()))

    def test_preexisting_entry_or_dangling_link_blocks_first_boot(self):
        sentinel = self.root / "do-not-open"
        sentinel.write_bytes(b"fixture")
        self.reject("not_empty")
        self.assertEqual(sentinel.read_bytes(), b"fixture")
        sentinel.unlink()
        Path(self.config["pilot_db"]).symlink_to(sentinel)
        self.reject("not_empty")
        self.assertFalse(sentinel.exists())

    def test_identity_not_rows_is_pinned_and_rechecked(self):
        ready, seal = self.initialized()
        with closing(sqlite3.connect(ready.ordinary_db)) as db, db:
            db.execute("UPDATE tasks SET summary='fixture updated'")
        reopened = gate.preflight(self.root, self.config, restart=seal)
        self.assertEqual(reopened.receipt()["phase"], "restart")
        self.assertFalse(reopened.ordinary_db.samefile(reopened.pilot_db))
        self.reject("configuration", restart=seal, config={**self.config, "core_shadow_db": "x"})
        with patch.dict(os.environ, {"CYRENE_DB": "do-not-open"}):
            self.reject("ambient_db", restart=seal)
        self.reject("restart_changed", restart={})
        self.reject("not_empty")

    def test_restart_rejects_identical_bytes_at_new_inode(self):
        ready, seal = self.initialized()
        copy = self.root / "copy"
        copy.write_bytes(ready.ordinary_db.read_bytes())
        copy.replace(ready.ordinary_db)
        with self.assertRaisesRegex(gate.IsolationError, "^restart_changed$"):
            ready.seal()
        self.reject("restart_changed", restart=seal)

    def test_restart_rejects_sidecar_symlink_and_hardlink(self):
        ready, seal = self.initialized()
        sidecar = self.root / (ready.pilot_db.name + "-journal")
        sidecar.touch()
        self.reject("layout", restart=seal)
        sidecar.unlink()
        ready.ordinary_db.unlink()
        ready.ordinary_db.symlink_to(ready.pilot_db)
        self.reject("layout", restart=seal)
        ready.ordinary_db.unlink()
        ready.ordinary_db.hardlink_to(ready.pilot_db)
        self.reject("layout", restart=seal)

    def test_replaced_header_at_same_inode_blocks_restart(self):
        ready, seal = self.initialized()
        with closing(sqlite3.connect(ready.pilot_db)) as db:
            db.execute("PRAGMA user_version=2")
        self.reject("layout", restart=seal)
