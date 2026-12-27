# R2.2-00 independent acceptance -- frozen before implementation read

Scope: synthetic, isolated DB only. Independently construct fixture, never call production APIs or #25 job chain. Use exact raw IDs and immutable snapshot identity, not event IDs. Check observable DB states/receipts after each request and after reopen, not only HTTP/status. All denied mutations leave flags/effects/receipts unchanged.

T01 positive disjoint work: reserve distinct raw IDs and successfully commit a valid proposal. Exact manifest flags and effect/receipt are visible after fresh reopen; unrelated raw untouched.
T02 overlapping batches: A reserves [1,2], B requests [2,3]. B must not acquire already-owned raw 2 or consume it; if B gets a split manifest it can commit only explicitly returned subset. A/B effects at most once per source.
T03 concurrent cross-process overlap: two independent connections/processes synchronize at start and race for same source. Exactly one live claimant, no duplicate durable effects. At least one disjoint later source can progress.
T04 lease expiry/reclaim: expire A; any recovery or independently fenced B must not let A consume or apply. Stale completion rejected even with same raw IDs.
T05 input replacement between claim and apply: alter content/version of one reserved row, keeping ID; apply must detect manifest drift and leave all members/effects unmodified. Repeat owner mismatch if supported.
T06 wrong raw IDs: exact numeric event ID happens to identify different raw row; submitting [wrong_raw] / missing subset / extra ID must be rejected. A claimed [1,2] cannot mark 3 even if same owner. No event IDs accepted as raw selectors in manifest interface.
T07 invalid result: malformed or unvalidated result, absent evidence/effects or unknown result cannot consume material; no mutation. A fully read but disputed no_change cannot become durable consumed merely because model job terminates. Legitimate reviewed empty/no-change disposition must be explicitly handled or fail closed.
T08 partial write fault: inject deterministic exception or hard process termination after a first synthetic effect/flag write but before commit, reopen independently, verify full atomic rollback and no partial flags/receipts. Recover to same reservation (or HOLD); don't redispatch unconditionally.
T09 mode/epoch: claim in legacy, switch off/new mode; late old worker cannot commit. New mode/batch cannot obtain already reserved input while old state uncertain; mode switch either rejected/drained or fences late apply. Verify restart persistence.
T10 idempotent receipt: commit succeeds; caller retries same operation after simulated ACK loss; outcome returns same receipt, only one effect. Retry changed payload or same ID with different source set fails, no additional effects. Restart between attempts.
T11 cross-owner: claim only authorized owner A; owner B's raw (including same role/content) must not be reserved or marked by A. Cross-owner operation cannot replay A receipt or claim token.
T12 owner-independent positive: independent source not part of any reservation stays eligible and can progress under permitted scope; fail-closed does not reject everything.

For each case report PASS/FAIL/NOT_SUPPORTED and exact repro. No revision of expected outcomes after seeing implementation; contract adapters may translate return/exception names only. Preserve first run failures; avoid broad catch of AssertionError as a denial.
