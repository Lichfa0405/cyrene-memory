"""Compare exact pytest failure nodes using identical baseline/candidate commands.

Run with the same pinned Core and pytest already installed in this interpreter:
  python tests/fix02_regression_compare.py /path/to/baseline --output-dir /tmp/fix02-regression

Separate test directories avoid the pre-existing duplicate test_drill module
names. Baseline checkout must be pristine and synthetic only. A no-tests
result for root test_reader.py is recorded, not counted as a pass.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

BASE = "1782bb34303dfd7300aa3b6eef6d1ba0aea4bf86"
CANDIDATE = Path(__file__).resolve().parents[1]


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def run(root, groups, output):
    output.mkdir(parents=True, exist_ok=True)
    results = []
    for group in groups:
        command = [sys.executable, "-m", "pytest", "-q", group, "--tb=no", "-r", "fE"]
        process = subprocess.run(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        log = process.stdout
        (output / (group.replace("/", "_") + ".log")).write_text(log, encoding="utf8")
        nodes = sorted(re.findall(r"^FAILED ([^\n]+?) - ", log, re.MULTILINE))
        # '--tb=no' reports just node IDs; do not lose these when no error suffix.
        nodes = sorted(set(nodes) | {line.removeprefix("FAILED ").split(" - ", 1)[0]
                                     for line in log.splitlines() if line.startswith("FAILED ")})
        summary = log.strip().splitlines()[-1]
        result = {"group": group, "exit": process.returncode, "summary": summary, "failures": nodes}
        results.append(result)
        print(root.name, group, summary, flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    base = args.baseline.resolve()
    assert git(base, "rev-parse", "HEAD") == BASE, "Unexpected baseline"
    assert not git(base, "status", "--porcelain"), "Baseline must be a clean checkout"
    assert not git(CANDIDATE, "status", "--porcelain"), "Candidate must be a clean checkout"
    groups = ["tests", "test_reader.py", *sorted({str(path.parent.relative_to(base))
                                                for path in (base / "experiments").rglob("test*.py")})]
    baseline = run(base, groups, args.output_dir / "baseline")
    candidate = run(CANDIDATE, groups, args.output_dir / "candidate")
    left = {(r["group"], node) for r in baseline for node in r["failures"]}
    right = {(r["group"], node) for r in candidate for node in r["failures"]}
    collection = [(side, r["group"], r["exit"]) for side, results in (("baseline", baseline), ("candidate", candidate))
                  for r in results if r["exit"] not in (0, 1) and not (r["group"] == "test_reader.py" and r["exit"] == 5)]
    report = {"baseline_sha": BASE, "candidate_sha": git(CANDIDATE, "rev-parse", "HEAD"), "groups": groups,
              "baseline": baseline, "candidate": candidate, "unchanged_failures": sorted(left & right),
              "baseline_only": sorted(left - right), "candidate_only": sorted(right - left),
              "collection_or_runner_errors": collection}
    (args.output_dir / "comparison.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(f"unchanged failures={len(left & right)} baseline-only={len(left-right)} candidate-only={len(right-left)} runner-errors={len(collection)}")
    return bool(right-left or collection)


if __name__ == "__main__":
    raise SystemExit(main())
