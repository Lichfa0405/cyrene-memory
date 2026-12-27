"""Do not auto-collect explicitly replayed frozen counterexamples.

Including the old failure invariant suite or the historical prototype API
as ordinary regressions would deliberately make the repository suite red.
Use replay.sh for the isolated experiment. No production tests are changed.
"""
collect_ignore = [
    "legacy_storage/test_legacy_batch_identity.py",
    "proto_test/test_independent_ledger.py",
    "proto_test/test_suppl.py",
]
