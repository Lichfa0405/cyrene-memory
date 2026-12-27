"""Compare a checkout to the two pinned trees. Does not load or install code."""

import argparse
import hashlib
import json
from pathlib import Path


def inventory(folder):
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("missing or linked thinker directory")
    files = {}
    for item in sorted(folder.iterdir()):
        if item.is_symlink():
            raise ValueError("unexpected symbolic link")
        if item.name == "__pycache__" and item.is_dir():
            continue
        if not item.is_file() or item.suffix != ".py":
            raise ValueError("unexpected component entry")
        files[item.name] = hashlib.sha256(item.read_bytes()).hexdigest()
    return files


def check(folder, expected):
    actual = inventory(folder)
    return sorted(k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mind", type=Path, help="optional separate Mind checkout")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "docs/thinker-snapshot.json").read_text(encoding="utf-8"))
    targets = {"memory": root / "thinker"}
    if args.mind:
        targets["mind"] = args.mind / "components/demiurge/thinker"
    failures = []
    for key, folder in targets.items():
        changed = check(folder, manifest[key]["files"])
        print(key, "changed", changed)
        failures.extend(changed)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
