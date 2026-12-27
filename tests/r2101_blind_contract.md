# Independent R2.1-01 acceptance plan (frozen before candidate)

Baseline d9a472098f934b0b7d5fa708f180ec9cdfef4377, user attachment 2026-12-26. Only synthetic records and deterministic substitutes; no paid or real external model. Tests exercise the public authenticated background-job interface/build path wherever possible and direct persistence primitives only for explicit crash-gap/fencing controls. Poll with bounded timeout; statuses and capability fields may be translated in a thin fixture adapter, but expected behavior cannot be changed after lock.

| ID | Frozen observation and pass condition |
|--|--|
|J01|Submit through actual local HTTP, disconnect client before releasing blocked fake provider, reconnect and read completed durable result; exactly one dispatch.|
|J02|Hold first job, submit two same-priority jobs consecutively, release; observed model dispatch order equals creation order.|
|J03|While first held, enqueue two normal jobs, explicitly expedite later one; active not preempted, expedited executes next, remaining follows.|
|J04|Configure concurrency=2, enqueue 4, block provider; exactly two executing while two queued. Release, all finish, peak active <=2; default cap=1 from J02.|
|J05|Repeated same request_id with equal payload returns identical job id and exactly one dispatch; changed payload cannot silently replace old. Concurrent submit also deduplicates.|
|J06|Queued cancellation is terminal, never dispatches, remains after active released.|
|J07|Cancel running after fake provider accepted; observe terminal cancellation, release late reply, same terminal state and no successful answer overwrite.|
|J08|Real subprocess SIGKILL with an active blocked job and another queued; restart against same directory, queued is preserved and completes, unknown active never automatically re-executes.|
|J09|Record provider dispatch durably to synthetic file before SIGKILL; restart/repeated request id cannot cause another dispatch for unknown job. Explicit confirmed retry with current attempt creates new attempt, stale confirmation cannot repeat.|
|J10|Simulate process loss after associated completed archive persisted and before job transition; recover completed with same archive/run ID, zero extra provider dispatch.|
|J11|Expire lease after durable may-dispatch; stale token denied heartbeat/dispatch/archive terminal mutation; no automatic redispatch.|
|J12|Two independently initialized schedulers compete on same DB; one logical claim/dispatch for same job, cap1 enforced across processes; no duplicate.|
|J13|Blocked fake model times out; next queued starts and completes; late answer cannot overwrite terminal timeout.|
|J14|Compare physical and logical synthetic business DB before/after normal background run; unchanged, separate thinker archive writes present.|
|J15|Actual loopback ordinary dashboard/bridge operations complete while model gated; only authenticated owner dashboard can enter jobs routes.|
|J16|Use actual baseline Archive schema to create completed record before migration; upgrade retains same run, original question/result/ref and status, restart intact.|
|J17|Default/explicit disable preserves original manual thinker submit/result semantics and background routes unavailable.|
|J18|Idle polling and post-queue idle invoke fake model zero additional times.|
