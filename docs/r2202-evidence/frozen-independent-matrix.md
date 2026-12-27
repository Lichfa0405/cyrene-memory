# R2.2-02 Independent QA frozen matrix

This matrix is frozen before reading candidate implementation. Source is user task + previous pinned #25/#26. Use only synthetic SQLite, stub providers and independently reopened processes. Assert persisted states/effects/flags/receipts, not return codes alone.

| ID | scenario | expected |
|---|---|---|
| Q01 | Fresh configuration and DB, ordinary chat/bridge | off by default; ordinary chat/raw ingestion available; no reflection provider call or consumption |
| Q02 | Valid trustworthy paired raw/event inserted by actual ingress | exact owner/project/session provenance, DB association from returned IDs in same transaction; raw/event numeric IDs may differ; lookup survives reopen |
| Q03 | independently seeded raw/event with equal ID/text/time but no trusted mapping | candidate reflection rejected, no provider call, no flags/effects; legacy must not treat event ID as raw ID |
| Q04 | cross-owner/foreign or mismatched mapped event | rejection without existence disclosure; actual matched records unaffected; valid owner positive |
| Q05 | Owner mode transition off→legacy→thinker_review across processes | exactly one active authority; no stale config from another process changes persisted mode, old epoch rejects completion |
| Q06 | concurrent same/partially overlapping raw batch in two independent processes | exactly one claimant for shared raw; no partial reservation or effect by loser, disjoint positive succeeds |
| Q07 | legacy actual runner late after mode switch / lease expiry / different batch | reject and preserve latest valid state; no flags/fact writes by stale holder |
| Q08 | material changed after observation, before claim / after dispatch | reject stale snapshot across both boundaries; no consume/facts; fresh correctly observed control can proceed |
| Q09 | wrong returned IDs or forged claim token / owner / epoch | exact source occupancy and manifest validated; no unmatched raw marked, no new effect or receipt |
| Q10 | legacy malformed/nonempty, invalid schema, wrong result type | fail/hold and no consumption/fact writes, explicit valid result positive |
| Q11 | legacy partial effect write abrupt crash and reopen | either full atomic effects+raw flags+receipt or uncertain HOLD preventing blind replay; no duplicated effect |
| Q12 | lost ACK, exact repeat vs changed payload | query exact durable receipt idempotently, changed payload denied; no repeated effect |
| Q13 | thinker outcome proposed / no_change / unknown / invalid | candidate/archive metadata only; zero formal raw flag/fact writes; completed != consumed, no_change with real reversal not silently consumed |
| Q14 | thinker dispatch, cancellation, mode switch, restart, late model return | no unowned dispatch or late state write; unresolved physical call remains HOLD; no formal writes |
| Q15 | historical legacy reflected/pending/writing/failed state | consumed flags preserved as unverified; uncertain cannot be auto reclaimed; no inferred historical mapping |
| Q16 | old direct reflection commit/mark bypass and archive deletion while active | blocked at true DB/write boundary when managed mode; no unauthorized direct legacy raw mark; active/may-have-effect retained |
| Q17 | ordinary chat and bridge in off/legacy/review | remain functional and no reflection-model lock held across network |
| Q18 | diff and full suite | compare exact baseline/candidate failed node sets with same interpreter/deps and ordered test scopes; retain initial failures, no global test suppression |

Scope: public source pinned #25 6147d75/#26 11544a9; no Work/Codex, production, real data, paid calls, deployment or merge. Initial frozen source expectations must stay unchanged; adapt only API shape and preserve initial failure logs. Inability to exercise an actual route is NOT_RUN, never PASS by static reasoning.
