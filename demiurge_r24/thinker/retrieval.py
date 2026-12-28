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
from .response import ResponseError, messages
from .response import parse as parse
from .response import validate_inline_refs as validate_inline_refs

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

    def __init__(self, path, owner, scope, budget, *, binding=None):
        self._binding = binding
        self.path, self.owner, self.scope, self.budget = path, owner, scope, budget
        self.rows, self.log = [], []
        self.seen_refs, self.seen_queries = set(), set()
        self.chars = 0
        self.rounds = 0
        self.stop_reason = ""
        self.available_links = {}
        self.initial_evidence_count = None
        self.attempted_anchors = set()
        self.recovery_only = False
        self.recovery_anchors = set()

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
        if self.stop_reason:
            return self.stop_reason
        if self.rounds >= self.budget["max_rounds"]:
            return "round_limit"
        if self.remaining_items <= 0 or self.remaining_chars <= 0:
            return "evidence_budget"
        return "query_not_allowed"

    def stop(self, reason):
        """Latch retrieval termination independently of the final answer."""
        if not self.stop_reason:
            self.stop_reason = reason
        self.recovery_only = False
        self.recovery_anchors.clear()

    def _stop_if_exhausted(self):
        if not self.can_query:
            self.stop(self.exhausted_reason)

    @staticmethod
    def _method(query):
        if "from_ref" in query:
            return "anchor"
        if query.get("keyword", "").strip():
            return "keyword"
        if "refs" in query:
            return "reference"
        return "filter" if query else "all"

    @property
    def previous_query(self):
        if len(self.log) < 2:
            return None  # The initial snapshot is not an autonomous query.
        last = self.log[-1]
        return {key: last[key] for key in ("matched", "added", "reason", "method") if key in last}

    def payload(self, question, prompt):
        # Every live prompt and corresponding action dispatch use the same
        # server-owned budget, not a model's claim about remaining capacity.
        return messages(question, self.rows, prompt, self.budget, self.rounds,
                        remaining_items=self.remaining_items,
                        remaining_chars=self.remaining_chars,
                        allow_query=self.can_query,
                        previous_query=self.previous_query,
                        available_links=self.available_links,
                        recovery_anchors=sorted(self.recovery_anchors) if self.recovery_only else None,
                        retrieval_stop_reason=self.stop_reason or None)

    def _refresh_links(self):
        refs = [row["ref"] for row in self.rows]
        if not refs or not self.remaining_items or not self.remaining_chars:
            self.available_links = {ref: False for ref in refs}
            return
        options = dict(max_items=self.remaining_items, max_chars=self.remaining_chars,
                       exclude_refs=tuple(self.seen_refs))
        if self._binding is None:
            self.available_links = memory_access.link_availability(
                self.path, self.owner, self.scope, refs, **options)
        else:
            port = self._binding.open(self.owner, self.scope)
            self.available_links = port.link_availability(refs, **options)

    def details(self):
        return {
            "retrieval_log": self.log,
            # Never expose unselected mapping/link IDs or owner identifiers.
            "actual_scope": memory_access.scope_ui(self.scope),
            "evidence": self.rows,
            "evidence_chars": self.chars,
            "initial_evidence_count": self.initial_evidence_count,
            "additional_rounds": self.rounds,
            "stop_reason": self.stop_reason,
            "retrieval_stop_reason": self.stop_reason,
            "remaining_additional_queries": (min(1, self.budget["max_rounds"] - self.rounds)
                  if self.recovery_only else max(0, self.budget["max_rounds"] - self.rounds))
                                            if self.can_query else 0,
            "remaining_round_capacity": max(0, self.budget["max_rounds"] - self.rounds),
            "remaining_items": self.remaining_items,
            "remaining_chars": self.remaining_chars,
        }

    def read(self, requested=None):
        initial = requested is None
        request = {} if initial else requested
        if not initial and not self.can_query:
            self.stop(self.exhausted_reason)
            return False
        def check_model_refs(value):
            if initial or "refs" not in value:
                return
            # Model-selected explicit IDs must be within the effective grant.
            # Do not query existence of denied IDs; the same generic error
            # applies to every out-of-grant identifier. Direct storage reads
            # retain their existing silently filtered contract.
            kinds = set(value.get("sources", self.scope["sources"]))
            selected_project = value.get("project")
            granted = {ref for project, refs in self.scope["projects"].items()
                       if selected_project is None or project == selected_project
                       for ref in refs if ref.split(":", 1)[0] in kinds}
            if not set(value["refs"]).issubset(granted):
                raise ValueError("explicit refs outside configured grant")

        # Validate before redaction, then revalidate sanitized query. Neither
        # secret text nor arbitrary/unvalidated identifiers reach SQLite.
        try:
            memory_access.validate_request(self.owner, self.scope, request)
            check_model_refs(request)
            query = sanitize_payload(request)
            memory_access.validate_request(self.owner, self.scope, query)
            check_model_refs(query)
        except ValueError:
            # Invalid requests are audit failures, not SQLite queries. Don't
            # persist arbitrary fields or untrusted query text.
            self.stop("query_rejected")
            self.log.append({"round": self.rounds + int(not initial), "query": {},
                             "method": "rejected", "matched": 0, "added": 0, "reason": self.stop_reason})
            raise ResponseError("query_rejected") from None
        method = "initial" if initial else self._method(query)
        key = json.dumps(query, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        recovering = self.recovery_only
        if not initial:
            self.rounds += 1
            if key in self.seen_queries:
                self.log.append({"round": self.rounds, "query": query, "method": method,
                                 "matched": 0, "added": 0, "reason": "duplicate_query"})
                self.stop("duplicate_query")
                return False
            # Recovery is a single bounded opportunity, not a general extra
            # search round.  A fresh untried authorized anchor is required.
            if recovering and (set(query) != {"from_ref"}
                    or query["from_ref"] not in self.recovery_anchors):
                self.stop("query_rejected")
                self.log.append({"round": self.rounds, "query": {}, "method": "rejected",
                                 "matched": 0, "added": 0, "reason": self.stop_reason})
                raise ResponseError("query_rejected")
            anchor = query.get("from_ref")
            if anchor is not None and not self.available_links.get(anchor, False):
                # A delivered ref may have no authorized, unseen, admissible
                # target. Do not perform an impossible lookup or expose why.
                self.stop("query_rejected")
                self.log.append({"round": self.rounds, "query": {}, "method": method,
                                 "matched": 0, "added": 0, "reason": self.stop_reason})
                raise ResponseError("invalid_query_target")
            if anchor is not None:
                self.attempted_anchors.add(anchor)
        self.seen_queries.add(key)
        room = self.remaining_items
        char_room = self.remaining_chars
        if room <= 0 or char_room <= 0:
            self.stop("evidence_budget")
            self.log.append({"round": self.rounds, "query": query, "method": method, "matched": 0,
                             "added": 0, "reason": self.stop_reason})
            return False
        # An unfiltered, small first snapshot leaves room for genuine follow-up
        # queries. Later requests see only new refs and can use the remaining cap.
        options = dict(limit=min(room, 5) if initial else room,
                       max_chars=char_room, exclude_refs=tuple(self.seen_refs))
        if self._binding is None:
            found = memory_access.query(self.path, self.owner, self.scope, query, **options)
            matched = len(found)
        else:
            port = self._binding.open(self.owner, self.scope)
            result = port.query_with_stats(query, **options)
            found, matched = result.rows, result.matched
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
        self.log.append({"round": self.rounds, "query": query, "method": method,
                         "matched": matched, "added": added,
                         "reason": "added_evidence" if added else "no_new_evidence"})
        if initial:
            self.initial_evidence_count = added
        # After each valid read, recompute available links against the
        # remaining budget and the fixed project/owner grants.
        self._refresh_links()
        if recovering:
            self.stop("recovery_complete" if added else "no_new_evidence")
        elif not added:
            # Only a keyword lookup with genuinely zero matches can recover
            # via one fresh authorized, already-delivered anchor.  Filtering
            # constraints never widen the run's server-owned scope.
            fresh = {ref for ref, available in self.available_links.items()
                     if available and ref not in self.attempted_anchors}
            if (not initial and matched == 0 and method == "keyword"
                    and "refs" not in query and self.can_query and fresh):
                self.recovery_only = True
                self.recovery_anchors = fresh
                self.log[-1]["reason"] = "keyword_miss_recovery_available"
            else:
                self.stop("no_new_evidence")
        else:
            self._stop_if_exhausted()
        return bool(added)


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
