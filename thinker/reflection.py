"""Manual reflection over frozen event grants. Only the job archive is writable."""
from . import reflection_input, reflection_claims, reflection_review
from .privacy import sanitize_payload


def prepare(host, batch_id):
    if not isinstance(batch_id, str) or batch_id not in host.reflection_batches:
        raise ValueError("反思批次未授权")
    spec = host.reflection_batches[batch_id]
    rows = reflection_input.read(host.source, host.owner, host.scopes[spec["scope_id"]],
                                 spec, host.budget)
    key = "reflect_" + host._digest([host.owner, batch_id])
    payload = host.prepare_job(dict(request_id=key, question="反思候选 · " + batch_id,
                                    scope_id=spec["scope_id"], system_prompt="",
                                    filters={"sources": ["event"], "project": spec["project"]}))
    payload.pop("fingerprint")
    payload["reflection"] = {"version": 1, "batch_id": batch_id, "project": spec["project"],
                             "refs": [r["ref"] for r in rows], "evidence_hash": host._digest(rows)}
    payload["fingerprint"] = host._digest(payload)
    if sanitize_payload(payload) != payload:
        raise ValueError("反思批次含不可持久化的信息")
    return payload, rows


def verify(host, frozen):
    current, _ = prepare(host, frozen["reflection"]["batch_id"])
    if current != frozen:
        raise ValueError("反思材料或授权已变化")


def result(worker, message, rows):
    # Provider-specific reasoning is neither an output field nor archival evidence.
    if isinstance(message, dict) and "reasoning_content" in message:
        message = {key: value for key, value in message.items() if key != "reasoning_content"}
    parsed = reflection_claims.parse(message, rows)
    reflection_review.triage(parsed, rows)
    proposal = {**worker.reflection_payload["reflection"], **parsed}
    proposal["proposal_hash"] = worker._digest([worker.owner, proposal])
    cited = {entry["ref"] for claim in parsed["claims"]
             for group in ("support", "counter") for entry in claim[group]}
    evidence = [{"ref": row["ref"], "quote": row["text"], "role": row["role"],
                 "kind": "event", "evidence_type": "raw_record",
                 "created_at": row["created_at"], "version": worker._digest(row)} for row in rows]
    return {"reflection": proposal, "conclusion_type": "model_inference",
            "conclusion": "仅供复核，未写入记忆", "reason": parsed["reason"],
            "sources": [r for r in evidence if r["ref"] in cited], "evidence": evidence}
