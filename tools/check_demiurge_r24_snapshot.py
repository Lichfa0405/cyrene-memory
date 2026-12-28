"""Verify or stage the pinned Mind component, using only local Git objects.

No code import, network fetch, worktree mutation, or auto-update.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PIN = "1ae4bffdea82de55d88e021aefac9c325267ca09"
TREE = "4affd0fdc88eb097b3f2dc754533ea6e654ec735"
PREFIX = "components/demiurge"
PARTS = ("thinker", "memory_port", "model_port")
DOCS = ("README.md", "LICENSE")
MARKER = b'"""Pinned R2.4 Demiurge components; opt-in host integration lives outside this namespace."""\n'


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def valid_rel(name: str) -> bool:
    p = PurePosixPath(name)
    return (
        str(p) == name
        and not p.is_absolute()
        and name in DOCS
    ) or (
        len(p.parts) == 2 and str(p) == name and p.parts[0] in PARTS
        and re.fullmatch(r"[A-Za-z0-9_.-]+\.(?:py|md|json)", p.name) is not None
    )


def manifest(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    expected_upstream = {
        "repository": "https://github.com/Lichfa0405/cyrene-mind",
        "commit": PIN, "component": PREFIX, "tree": TREE,
    }
    if value["format"] != 1 or value["upstream"] != expected_upstream:
        raise ValueError("unexpected upstream pin")
    if value["host_owned"] != {"__init__.py": digest(MARKER)}:
        raise ValueError("unexpected host-owned wrapper")
    files = value["files"]
    if not isinstance(files, dict) or not files or not set(DOCS) <= set(files):
        raise ValueError("invalid source inventory")
    for name, metadata in files.items():
        if not valid_rel(name):
            raise ValueError("invalid source path")
        if set(metadata) != {"git_blob", "sha256"}:
            raise ValueError("invalid source metadata")
        if not re.fullmatch("[a-f0-9]{40}", metadata["git_blob"]):
            raise ValueError("bad blob hash")
        if not re.fullmatch("[a-f0-9]{64}", metadata["sha256"]):
            raise ValueError("bad byte hash")
    counts = tuple(sum(p.startswith(f"{part}/") and p.endswith(".py") for p in files)
                   for part in PARTS)
    if counts != (17, 5, 4):
        raise ValueError("unexpected Python module count")
    return value


def inventory(folder: Path) -> dict[str, str]:
    result = {}
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("missing or linked vendor root")
    for entry in folder.iterdir():
        if entry.is_symlink():
            raise ValueError("linked vendor entry")
        if entry.name == "__pycache__" and entry.is_dir():
            continue
        if entry.name in PARTS and entry.is_dir():
            for item in entry.iterdir():
                if item.is_symlink():
                    raise ValueError("linked component entry")
                if item.name == "__pycache__" and item.is_dir():
                    continue
                if not item.is_file():
                    raise ValueError("non-file component entry")
                result[f"{entry.name}/{item.name}"] = digest(item.read_bytes())
        elif entry.is_file():
            result[entry.name] = digest(entry.read_bytes())
        else:
            raise ValueError("unexpected vendor directory")
    return result


def verify_vendor(folder: Path, info: dict) -> None:
    expected = {key: value["sha256"] for key, value in info["files"].items()}
    expected.update(info["host_owned"])
    actual = inventory(folder)
    changed = sorted(k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k))
    if changed:
        raise ValueError("vendor mismatch: " + ", ".join(changed))


def git(mind: Path, *args: str) -> bytes:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_NO_REPLACE_OBJECTS": "1"}
    return subprocess.check_output(["git", "-C", str(mind), *args], env=env, timeout=30)


def source_bytes(mind: Path, info: dict) -> dict[str, bytes]:
    if git(mind, "rev-parse", f"{PIN}^{{commit}}").decode().strip() != PIN:
        raise ValueError("Mind commit mismatch")
    if git(mind, "rev-parse", f"{PIN}:{PREFIX}").decode().strip() != TREE:
        raise ValueError("Mind component tree mismatch")
    entries = git(mind, "ls-tree", "-r", "-z", PIN, "--",
                  *(f"{PREFIX}/{name}" for name in (*PARTS, *DOCS)))
    actual = {}
    for item in entries.split(b"\0"):
        if not item:
            continue
        attrs, path = item.decode("utf-8").split("\t", 1)
        mode, kind, blob = attrs.split()
        if mode != "100644" or kind != "blob" or not path.startswith(PREFIX + "/"):
            raise ValueError("unsupported upstream file")
        name = path[len(PREFIX) + 1:]
        if not valid_rel(name):
            raise ValueError("unexpected upstream path")
        actual[name] = blob
    expected = {name: data["git_blob"] for name, data in info["files"].items()}
    if actual != expected:
        raise ValueError("upstream inventory mismatch")
    contents = {}
    for name, blob in sorted(actual.items()):
        data = git(mind, "cat-file", "blob", blob)
        if digest(data) != info["files"][name]["sha256"]:
            raise ValueError("upstream byte mismatch: " + name)
        contents[name] = data
    return contents


def stage(folder: Path, contents: dict[str, bytes]) -> None:
    # No overwrite, including empty pre-existing directories or symlinks.
    folder.mkdir(exist_ok=False)
    for rel, data in sorted({**contents, "__init__.py": MARKER}.items()):
        dest = folder / rel
        dest.parent.mkdir(exist_ok=True)
        with dest.open("xb") as output:
            output.write(data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mind", type=Path, help="local Mind Git checkout (pinned objects required)")
    parser.add_argument("--vendor", type=Path, default=ROOT / "demiurge_r24")
    parser.add_argument("--stage", type=Path, help="write exact snapshot to a NEW directory; requires --mind")
    args = parser.parse_args()
    if args.stage and not args.mind:
        parser.error("--stage requires --mind")
    try:
        info = manifest(ROOT / "docs/demiurge-r24-snapshot.json")
        if args.stage:
            stage(args.stage, source_bytes(args.mind, info))
            verify_vendor(args.stage, info)
        else:
            verify_vendor(args.vendor, info)
            if args.mind:
                source_bytes(args.mind, info)
        print(f"verified {len(info['files'])} upstream files + 1 host wrapper @ {PIN}")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"snapshot check failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
