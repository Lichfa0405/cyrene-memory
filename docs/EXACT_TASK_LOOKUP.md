# Exact open-task lookup (offline prototype)

A self-iteration proposal needs to name the task it worked on. A similar title,
an old completed task, or the newest item on the board is not a safe substitute.
`experiments.task_lookup.find_open_task` is a read-only selection primitive,
not an AstrBot command, nor an automatic update.

- Supply an already-authorized owner and exactly one selector: a positive SQLite
  task ID, or the full, case-sensitive title. Only `active` and `paused` qualify.
- Owner and open-state filters apply within one SELECT before the two-row cap.
  Zero or multiple matches, foreign tasks, and invalid input all return `None`.
  No title fuzzy match, status fallback, or conversion from title to ID ever
  takes place. Actual database failures still propagate to the caller.
- The result contains only ID, title and current status, never a summary.
  The caller owns the SQLite connection; the helper neither opens storage nor
  changes transaction state. It also works with an existing read-only connection.
- An ID identifies a record within this board; it doesn't authorize a write.
  Before connecting this to any proposal or update, bind identity at the host
  boundary and recheck the expected revision. Raw sender IDs are not portable
  across platforms. The versioned mutation in draft PR #3 is deliberately not
  a dependency of this experiment. No schema, live plugin or release changes.

## Reproduce and hand off

Run `python -m unittest discover -s tests -p test_task_lookup.py -v` at the
repository root (9 tests; temporary synthetic SQLite, no AstrBot needed).
The public main test directory passed 23 tests and 22 subtests with the
prototype and public Core installed. Run `tests/` with an isolated
`CYRENE_DB`; this result excludes standalone historical scripts.

Next, bring the same test cases to the eventual identity/revision integration.
When that host can prove identity and revision, allow a proposal to refer to the
unique task. Keep ambiguous or stale references blocked rather than requesting
a guessed update.
