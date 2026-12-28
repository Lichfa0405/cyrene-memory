"""Manual candidate work over Memory-owned raw claims and event grants.

The Memory service owns all occupancy and consumption semantics. Thinker only
uses the trusted in-process authority to obtain a bounded candidate snapshot
and record a non-consuming receipt; it cannot write official memory.
"""
from . import reflection_claims, reflection_input, reflection_review
from .privacy import sanitize_payload


def enabled(host):
    authority = host.reflection_authority
    return (authority is not None and bool(host.reflection_batches)
            and authority.get_mode(host.owner)[0] == "thinker_review")


def prepare(host, batch_id):
    if not isinstance(batch_id, str) or batch_id not in host.reflection_batches:
        raise ValueError("反思批次未授权")
    authority = host.reflection_authority
    if authority is None:
        raise ValueError("反思原料管理未启用")
    mode, epoch = authority.get_mode(host.owner)
    if mode != "thinker_review":
        raise ValueError("反思模式未启用")
    spec = host.reflection_batches[batch_id]
    event_ids = [int(ref.split(":")[1]) for ref in spec["refs"]]
    material = authority.resolve_events(host.owner, event_ids)
    rows = reflection_input.authorized_rows(host.owner, host.scopes[spec["scope_id"]],
                                            spec, host.budget, material["event_rows"])
    # A second independent archive must not acquire the idempotence token
    # of an already active job just because its configured batch name matches.
    # Same durable archive (normal process restart) retains this binding;
    # replaced/copied archive identity fails closed rather than redispatching.
    key = "reflect_" + host._digest([host.owner, batch_id, epoch, host.archive.identity])
    payload = host.prepare_job(dict(request_id=key, question="反思候选 · " + batch_id,
                                    scope_id=spec["scope_id"], system_prompt="",
                                    filters={"sources": ["event"], "project": spec["project"]}))
    payload.pop("fingerprint")
    payload["reflection"] = {"version": 2, "batch_id": batch_id, "project": spec["project"],
                             "refs": [r["ref"] for r in rows], "evidence_hash": host._digest(rows),
                             "raw_ids": material["raw_ids"], "manifest": material["manifest"],
                             "mode_epoch": epoch}
    payload["fingerprint"] = host._digest(payload)
    if sanitize_payload(payload) != payload:
        raise ValueError("反思批次含不可持久化的信息")
    return payload, rows


def verify(host, frozen, claim=None):
    current, rows = prepare(host, frozen["reflection"]["batch_id"])
    if current != frozen:
        raise ValueError("反思材料或授权已变化")
    authority = host.reflection_authority
    if claim is None:
        claim = authority.get_claim(host.owner, frozen["request_id"])
    descriptor = frozen["reflection"]
    if (claim["owner"] != host.owner or claim["request_id"] != frozen["request_id"]
            or claim["mode"] != "thinker_review" or claim["epoch"] != descriptor["mode_epoch"]
            or claim["raw_ids"] != descriptor["raw_ids"] or claim["manifest"] != descriptor["manifest"]):
        raise ValueError("反思原料领取已变化")
    authority.check(claim)
    # Dispatch from the exact claim snapshot, not a fresh unbound event read.
    spec = host.reflection_batches[descriptor["batch_id"]]
    granted = reflection_input.authorized_rows(host.owner, host.scopes[spec["scope_id"]],
                                               spec, host.budget, claim["event_rows"])
    if granted != rows:
        raise ValueError("反思原料领取已变化")
    return current, granted


def result(worker, message, rows):
    # Provider-specific reasoning is neither an output field nor archival evidence.
    if isinstance(message, dict) and "reasoning_content" in message:
        message = {key: value for key, value in message.items() if key != "reasoning_content"}
    parsed = reflection_claims.parse(message, rows)
    reflection_review.triage(parsed, rows)
    descriptor = worker.reflection_payload["reflection"]
    # Raw mapping/lease details are not model evidence or UI fields. Include a
    # non-secret binding digest so a reviewer can correlate the receipt.
    proposal = {key: value for key, value in descriptor.items()
                if key not in ("manifest", "raw_ids")}
    proposal.update(manifest_hash=worker._digest(descriptor["manifest"]), **parsed)
    proposal["proposal_hash"] = worker._digest([worker.owner, proposal])
    cited = {entry["ref"] for claim in parsed["claims"]
             for group in ("support", "counter") for entry in claim[group]}
    evidence = [{"ref": row["ref"], "quote": row["text"], "role": row["role"],
                 "kind": "event", "evidence_type": "raw_record",
                 "created_at": row["created_at"], "version": worker._digest(row)} for row in rows]
    answer = {"reflection": proposal, "conclusion_type": "model_inference",
              "conclusion": "仅供复核，未写入记忆", "reason": parsed["reason"],
              "sources": [r for r in evidence if r["ref"] in cited], "evidence": evidence}
    # This exact answer will be passed to Memory's candidate receipt and then
    # written through the archive privacy filter. Fail closed BEFORE issuing a
    # receipt if any field would change on that path.
    if sanitize_payload(answer) != answer:
        raise ValueError("invalid reflection archive payload")
    return answer
