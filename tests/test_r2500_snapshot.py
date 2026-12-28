"""Offline provenance and namespace checks; no model or real database access."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "check_demiurge_r24_snapshot.py"
VENDOR = ROOT / "demiurge_r24"
MANIFEST = ROOT / "docs" / "demiurge-r24-snapshot.json"


def load_tool():
    spec = importlib.util.spec_from_file_location("r2500_snapshot_checker", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                          check=False, capture_output=True, text=True, cwd=ROOT)


class SnapshotTest(unittest.TestCase):
    def test_snapshot_is_exact_and_legacy_still_pinned(self):
        self.assertEqual(check().returncode, 0)
        result = subprocess.run([sys.executable, str(ROOT / "tools/check_thinker_snapshot.py")],
                                check=False, capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_namespace_bound_imports_do_not_alias_legacy(self):
        result = subprocess.run(
            [sys.executable, "-c",
             ("import demiurge_r24.thinker as t; from demiurge_r24.memory_port import host; "
             "import demiurge_r24.model_port as m; import sys; "
             "assert t.__name__ == 'demiurge_r24.thinker'; "
             "assert m.__name__ == 'demiurge_r24.model_port'; "
             "assert not any(name == 'thinker' or name.startswith('thinker.') for name in sys.modules)")],
            check=False, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_vendor_drift_rejected(self):
        for kind in ("modify", "extra", "missing", "linked_file", "linked_directory"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temp:
                vendor = Path(temp) / "copy"
                shutil.copytree(VENDOR, vendor, ignore=shutil.ignore_patterns("__pycache__"))
                target = vendor / "thinker" / "archive.py"
                if kind == "modify":
                    target.write_bytes(target.read_bytes() + b"\n")
                elif kind == "extra":
                    (vendor / "thinker" / "untracked.py").write_text("pass\n")
                elif kind == "missing":
                    target.unlink()
                elif kind == "linked_file":
                    target.unlink()
                    target.symlink_to(VENDOR / "thinker" / "archive.py")
                else:
                    shutil.rmtree(vendor / "thinker")
                    (vendor / "thinker").symlink_to(VENDOR / "thinker", target_is_directory=True)
                self.assertNotEqual(check("--vendor", vendor).returncode, 0)

    def test_stage_never_overwrites(self):
        tool = load_tool()
        info = tool.manifest(MANIFEST)
        contents = {name: (VENDOR / name).read_bytes() for name in info["files"]}
        with tempfile.TemporaryDirectory() as temp:
            new = Path(temp) / "new"
            tool.stage(new, contents)
            tool.verify_vendor(new, info)
            original = (new / "thinker/archive.py").read_bytes()
            with self.assertRaises(FileExistsError):
                tool.stage(new, {})
            self.assertEqual((new / "thinker/archive.py").read_bytes(), original)

    def test_manifest_pin_and_traversal_rejected(self):
        tool = load_tool()
        with tempfile.TemporaryDirectory() as temp:
            bad = Path(temp) / "manifest.json"
            value = json.loads(MANIFEST.read_text())
            value["upstream"]["commit"] = "0" * 40
            bad.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                tool.manifest(bad)
            value = json.loads(MANIFEST.read_text())
            value["files"]["thinker/../out.py"] = next(iter(value["files"].values()))
            bad.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                tool.manifest(bad)

    def test_stage_requires_local_git(self):
        self.assertNotEqual(check("--stage", "not-created").returncode, 0)


if __name__ == "__main__":
    unittest.main()
