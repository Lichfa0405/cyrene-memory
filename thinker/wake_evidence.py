"""Change detection for scheduled thinking; call on a worker, outside queue locks."""
from __future__ import annotations

import json

from . import evidence, memory_access, retrieval
from .privacy import sanitize_payload


def fingerprint(thinker, payload: dict) -> str | None:
    """Digest the bounded, redacted *initial* evidence the job would receive.

    No follow-up reads, model calls, or persistence. Empty material returns None;
    invalid grants and storage errors propagate so they cannot count as a
    successful scan. The eventual job still performs its own fresh authorization
    and retrieval. A fingerprint is a wake-up hint, never an authorization.
    """
    if not isinstance(payload, dict) or payload.get("probe") is not False:
        raise ValueError("expected a prepared thinking job")
    body = {"request_id": payload["request_id"], "scope_id": payload["scope_id"],
            "question": payload["question"], "system_prompt": payload["prompt"]}
    if payload["filters_supplied"]:
        body["filters"] = payload["filters"]
    current = thinker.prepare_job(body)
    if current != payload:
        raise ValueError("scheduled grant or configuration changed")

    scope = current["selected_scope"]
    if memory_access.is_legacy_scope(scope):
        rows = sanitize_payload(evidence.snapshot(thinker.source, thinker.owner, scope))
        if not rows:
            return None
        messages = evidence.messages(current["question"], rows)
    else:
        reader = retrieval.Retrieval(thinker.source, thinker.owner, scope, thinker.budget)
        if not reader.read():
            return None
        messages = reader.payload(current["question"], current["prompt"])

    # Use the same wire projection for both protocols. Raw versions may
    # change solely because a secret hidden by the redactor was rotated.
    return wire_digest(thinker, messages)


def wire_digest(thinker, messages):
    """Use the same first-round projection at scan and execution time."""
    visible = json.loads(messages[-1]["content"])["evidence"]
    return thinker._digest(visible) if visible else None
