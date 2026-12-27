"""Serial exact failure-set comparison: main, pre-fix draft, fixed candidate.

Use identical pinned Python dependencies and clean checkouts of both bases.
The test_reader.py no-tests group is explicitly recorded, not a success.
Writes full logs to the output directory, never modifies a checkout.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from r2101_regression_compare import git, run

MAIN = "d9a472098f934b0b7d5fa708f180ec9cdfef4377"
BEFORE = "38e4b90c36932ea29004764e186b9d45f2f70413"
CANDIDATE = Path(__file__).resolve().parents[1]


def failures(rows):
    return {(row["group"], node) for row in rows for node in row["failures"]}


def compare(left, right):
    a, b = failures(left), failures(right)
    return {"unchanged_failures": sorted(a & b), "baseline_only": sorted(a - b),
            "candidate_only": sorted(b - a)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("main_baseline", type=Path)
    parser.add_argument("immediate_baseline", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--expect-immediate", default=BEFORE,
                        help="Exact expected immediate baseline SHA (defaults to original Fix01 baseline).")
    args = parser.parse_args()
    roots = {"main": args.main_baseline.resolve(),
             "before": args.immediate_baseline.resolve(), "candidate": CANDIDATE}
    for label, sha in (("main", MAIN), ("before", args.expect_immediate)):
        if git(roots[label], "rev-parse", "HEAD") != sha:
            raise SystemExit("unexpected baseline: " + label)
    for label, root in roots.items():
        if git(root, "status", "--porcelain"):
            raise SystemExit("unclean checkout: " + label)
    groups = ["tests", "test_reader.py", *sorted({
        str(path.parent.relative_to(roots["main"]))
        for path in (roots["main"] / "experiments").rglob("test*.py")})]
    rows = {label: run(root, groups, args.output_dir / label)
            for label, root in roots.items()}
    comparisons = {label: compare(rows[label], rows["candidate"])
                   for label in ("main", "before")}
    runner_errors = [(label, row["group"], row["exit"])
                     for label, records in rows.items() for row in records
                     if row["exit"] not in (0, 1)
                     and not (row["group"] == "test_reader.py" and row["exit"] == 5)]
    report = {"python": sys.version.split()[0], "groups": groups,
              "shas": {label: git(root, "rev-parse", "HEAD") for label, root in roots.items()},
              "results": rows, "comparisons": comparisons,
              "collection_or_runner_errors": runner_errors}
    (args.output_dir / "comparison.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    for label, result in comparisons.items():
        print(label, {key: len(nodes) for key, nodes in result.items()})
    print("runner-errors", len(runner_errors))
    return bool(runner_errors or any(c["candidate_only"] for c in comparisons.values()))


if __name__ == "__main__":
    raise SystemExit(main())
