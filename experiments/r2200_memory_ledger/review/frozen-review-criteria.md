# R2.2-00 independent experimental acceptance (frozen before prototype inspection)

Pinned ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6 tree 4e60a87cef10c224372f55059d5de3ce030afa3d; comparison handoff #25 6147d75a2b7e83d48aede68c41b44766edf0495d is not implementation base.

Must preserve originals on failure. Experiments/docs only. No imported work chain, no existing route changes, no production enablement, no real data or model API. The synthetic SQLite prototype demonstrates an isolated contract, NOT a deployable fix. All expected failures of real legacy must be deterministic and have positive controls. Explicit raw identity and ownership, not numeric event ID equivalence.

Independent prototype acceptance:
- Two processes reserve overlapping sets, no shared primary raw consumption even if batches differ. Same numeric raw/event IDs must never imply mapping.
- Expired/stale token and superseded mode epoch cannot mark/apply. Wrong owner / changed content / replaced source / mismatched presented raw IDs fails before writes. Same request replay must query stable receipt, not reapply; mismatched payload refused.
- Invalid/model output must not mark consumed. Completion or no_change alone is not semantic evidence; later independent semantic review remains mandatory.
- Atomic apply/flags/receipt using same transaction: injected failure after first effect rolls back all; reopen DB verifies. After successful commit but lost ACK, receipt retrieval and duplicate retry must not change effect counts.
- Legacy pending/writing/failed with ambiguous prior independent writes: quarantine/HOLD, don't infer no effect or blindly replay. Existing reflected legacy records are unverified, not fresh material. Rollback must preserve receipts/consumed knowledge and keep incompatible legacy process stopped.
- Document limits of isolated design: uninstrumented old process still bypasses prototype; real bridge/wake/job flow unvalidated, migration is not authorized.

Review output GO only means an independently replayable, explicitly limited experimental handoff, not production readiness.
