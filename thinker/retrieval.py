"""Bounded, tool-free retrieval protocol for a manual Thinker job.

Only a validated query object reaches memory_access. All evidence is a frozen,
redacted copy of the actual rows sent to the model; model outputs never become
additional evidence. One global budget is charged to distinct retained rows.
"""
from __future__ import annotations

import json
from decimal import Decimal

from . import memory_access
from .metrics import counts
from .privacy import sanitize_payload
from .response import ResponseError, messages, parse, validate_inline_refs

_DEFAULT = {"max_rounds": 3, "max_items": 30, "max_chars": 12000}
_CAP = {"max_rounds": 8, "max_items": 120, "max_chars": 48000}
_TYPES = {
    "event": "raw_record",
    "task": "current_task_snapshot",
    "l0": "stored_profile",
    "l1": "stored_working_memory",
    "l2": "stored_summary",
    "relationship": "stored_relationship",
}


def limits(value):
    if not isinstance(value, dict) or set(value) - set(_DEFAULT):
        raise ValueError("检索预算无效")
    result = {**_DEFAULT, **value}
    for key, number in result.items():
        low = 0 if key == "max_rounds" else 1
        if type(number) is not int or not low <= number <= _CAP[key]:
            raise ValueError("检索预算无效")
    return result


class Retrieval:
    """Single job, only source access uses the passed server-owned scope."""

    def __init__(self, path, owner, scope, budget):
        self.path, self.owner, self.scope, self.budget = path, owner, scope, budget
        self.rows, self.log = [], []
        self.seen_refs, self.seen_queries = set(), set()
        self.chars = 0
        self.rounds = 0
        self.stop_reason = ""
        self.available_links = {}

    @property
    def remaining_items(self):
        return max(0, self.budget["max_items"] - len(self.rows))

    @property
    def remaining_chars(self):
        return max(0, self.budget["max_chars"] - self.chars)

    @property
    def can_query(self):
        return (self.rounds < self.budget["max_rounds"]
                and self.remaining_items > 0 and self.remaining_chars > 0
                and not self.stop_reason)

    @property
    def exhausted_reason(self):
        if self.rounds >= self.budget["max_rounds"]:
            return "round_limit"
        if self.remaining_items <= 0 or self.remaining_chars <= 0:
            return "evidence_budget"
        return self.stop_reason or "query_not_allowed"

    @property
    def previous_query(self):
        if len(self.log) < 2:
            return None  # The initial snapshot is not an autonomous query.
        last = self.log[-1]
        return {key: last[key] for key in ("matched", "added", "reason") if key in last}

    def payload(self, question, prompt):
        # Every live prompt and corresponding action dispatch use the same
        # server-owned budget, not a model's claim about remaining capacity.
        return messages(question, self.rows, prompt, self.budget, self.rounds,
                        remaining_items=self.remaining_items,
                        remaining_chars=self.remaining_chars,
                        allow_query=self.can_query,
                        previous_query=self.previous_query,
                        available_links=self.available_links)

    def _refresh_links(self):
        refs = [row["ref"] for row in self.rows]
        if not refs or not self.remaining_items or not self.remaining_chars:
            self.available_links = {ref: False for ref in refs}
            return
        self.available_links = memory_access.link_availability(
            self.path, self.owner, self.scope, refs,
            max_items=self.remaining_items, max_chars=self.remaining_chars,
            exclude_refs=tuple(self.seen_refs),
        )

    def details(self):
        return {
            "retrieval_log": self.log,
            # Never expose unselected mapping/link IDs or owner identifiers.
            "actual_scope": memory_access.scope_ui(self.scope),
            "evidence": self.rows,
            "evidence_chars": self.chars,
            "additional_rounds": self.rounds,
            "stop_reason": self.stop_reason,
            "remaining_additional_queries": max(0, self.budget["max_rounds"] - self.rounds)
                                            if self.can_query else 0,
            "remaining_round_capacity": max(0, self.budget["max_rounds"] - self.rounds),
            "remaining_items": self.remaining_items,
            "remaining_chars": self.remaining_chars,
        }

    def read(self, requested=None):
        initial = requested is None
        request = {} if initial else requested
        if not initial and not self.can_query:
            self.stop_reason = self.exhausted_reason
            return False
        # Validate before redaction, then revalidate sanitized query. Neither
        # secret text nor arbitrary/unvalidated identifiers reach SQLite.
        try:
            memory_access.validate_request(self.owner, self.scope, request)
            query = sanitize_payload(request)
            memory_access.validate_request(self.owner, self.scope, query)
        except ValueError:
            # Invalid requests are audit failures, not SQLite queries. Don't
            # persist arbitrary fields or untrusted query text.
            self.stop_reason = "query_rejected"
            self.log.append({"round": self.rounds + int(not initial), "query": {},
                             "matched": 0, "added": 0, "reason": self.stop_reason})
            raise ResponseError("query_rejected") from None
        key = json.dumps(query, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if not initial:
            self.rounds += 1
            if key in self.seen_queries:
                self.log.append({"round": self.rounds, "query": query, "matched": 0,
                                 "added": 0, "reason": "duplicate_query"})
                self.stop_reason = "duplicate_query"
                return False
            anchor = query.get("from_ref")
            if anchor is not None and not self.available_links.get(anchor, False):
                # A delivered ref may have no authorized, unseen, admissible
                # target. Do not perform an impossible lookup or expose why.
                self.stop_reason = "query_rejected"
                self.log.append({"round": self.rounds, "query": {}, "matched": 0,
                                 "added": 0, "reason": self.stop_reason})
                raise ResponseError("invalid_query_target")
        self.seen_queries.add(key)
        room = self.remaining_items
        char_room = self.remaining_chars
        if room <= 0 or char_room <= 0:
            self.stop_reason = "evidence_budget"
            self.log.append({"round": self.rounds, "query": query, "matched": 0,
                             "added": 0, "reason": self.stop_reason})
            return False
        # An unfiltered, small first snapshot leaves room for genuine follow-up
        # queries. Later requests see only new refs and can use the remaining cap.
        found = memory_access.query(
            self.path, self.owner, self.scope, query,
            limit=min(room, 5) if initial else room,
            max_chars=char_room, exclude_refs=tuple(self.seen_refs),
        )
        added = 0
        for raw in found:
            ref = raw["ref"]
            if ref in self.seen_refs:
                continue
            row = sanitize_payload(raw)
            row["evidence_type"] = _TYPES.get(row["kind"], "stored_summary")
            # Recheck the redacted character budget (replacement may grow).
            size = len(row["quote"])
            if size > self.budget["max_chars"] - self.chars:
                continue
            if len(self.rows) >= self.budget["max_items"]:
                break
            self.rows.append(row)
            self.seen_refs.add(ref)
            self.chars += size
            added += 1
        self.log.append({"round": self.rounds, "query": query,
                         "matched": len(found), "added": added,
                         "reason": "added_evidence" if added else "no_new_evidence"})
        if not added:
            self.stop_reason = "no_new_evidence"
            return False
        self._refresh_links()
        return True


def aggregate(attempts):
    """Unknown usage/cost never becomes a zero or a complete total."""
    totals = {}
    costs = {}
    all_usage = bool(attempts)
    all_cost = bool(attempts)
    for attempt in attempts:
        usage = counts(attempt.get("usage"))
        if not usage:
            all_usage = False
        else:
            for key, number in usage.items():
                if type(number) is int:
                    totals[key] = totals.get(key, 0) + number
            if not all(key in usage for key in ("prompt_tokens", "completion_tokens", "total_tokens")):
                all_usage = False
        cost = attempt.get("estimated_cost")
        if not isinstance(cost, dict):
            all_cost = False
        else:
            currency = cost["currency"]
            costs[currency] = costs.get(currency, Decimal(0)) + Decimal(cost["amount"])
    known_costs = {currency: format(amount, "f") for currency, amount in costs.items()}
    estimated_total = None
    if all_cost and len(known_costs) == 1:
        currency, amount = next(iter(known_costs.items()))
        estimated_total = {"currency": currency, "amount": amount}
    return {
        "usage": totals if all_usage else None,
        "known_usage": totals or None,
        "usage_complete": all_usage,
        "estimated_costs": known_costs,
        "estimated_cost_total": estimated_total,
        "cost_complete": all_cost,
    }
