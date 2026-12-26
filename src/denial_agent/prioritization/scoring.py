"""Pure scoring: one denial line in, a score, a lane and the reasons out. No database, no AI.

Three factors, each 0..1 (see policy.yaml): money at stake, time left to appeal, and how well the claim data
explains the denial. The score is their weighted sum x 100. The *lane* (tier) is decided separately and first,
because "the deadline is close" and "the deadline has passed" change what the work is, not just how urgent it is.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from denial_agent.prioritization.policy import Policy
from denial_agent.rootcause import model as m

URGENT, STANDARD, DEADLINE_PASSED, LOW_VALUE, NEEDS_TRIAGE = "urgent", "standard", "deadline_passed", "low_value", "needs_triage"
TIER_ORDER = {URGENT: 1, STANDARD: 2, DEADLINE_PASSED: 3, LOW_VALUE: 4, NEEDS_TRIAGE: 5}
TIER_LABELS = {
    URGENT: "Act now",
    STANDARD: "Work next",
    DEADLINE_PASSED: "Confirm deadline",
    LOW_VALUE: "Low value",
    NEEDS_TRIAGE: "Needs code mapping",
}
TIER_HELP = {
    URGENT: "The appeal deadline is close and has not passed.",
    STANDARD: "Worth working, ranked by score. Includes lines whose appeal deadline is not known.",
    DEADLINE_PASSED: "The appeal deadline appears to have passed. Confirm the date before any appeal work; the file's date may be wrong.",
    LOW_VALUE: "The outstanding balance is below the low-value threshold in the policy.",
    NEEDS_TRIAGE: "The CARC is not in the active mapping (or the mapping is ambiguous), so no cause was analysed. Fix the mapping first.",
}


@dataclass
class LineInput:
    line_id: int
    outcome: str                          # analysed | unmapped  (non-denials never reach scoring)
    primary_status: Optional[str]         # supported | possible | insufficient | contradicted | None
    outstanding_balance: Optional[float]
    appeal_deadline: Optional[dt.date]
    appeal_days_remaining: Optional[int]  # negative = passed, None = no deadline known
    first_action: str = ""
    owner: str = ""


@dataclass
class Scored:
    line_id: int
    score: float
    tier: str
    value: float
    urgency: float
    evidence: float
    reasons: List[str] = field(default_factory=list)
    rank: int = 0

    def components(self, policy: Policy) -> Dict[str, Any]:
        return {k: {"factor": round(getattr(self, k), 3), "weight": policy.weights[k],
                    "points": round(100 * policy.weights[k] * getattr(self, k), 1)}
                for k in ("value", "urgency", "evidence")}


def value_factor(balance: Optional[float], policy: Policy) -> float:
    if balance is None or not balance > 0:
        return 0.0
    return min(1.0, math.log1p(balance) / math.log1p(policy.full_score_at))


def urgency_factor(days_left: Optional[int], policy: Policy) -> float:
    if days_left is None:
        return policy.unknown
    if days_left < 0:
        return policy.passed
    for limit, score in policy.bands:
        if days_left <= limit:
            return score
    return policy.beyond_bands


def evidence_factor(inp: LineInput, policy: Policy) -> float:
    key = "unmapped" if inp.outcome == m.UNMAPPED else (inp.primary_status or "")
    return policy.evidence.get(key, 0.0)


def tier_for(inp: LineInput, policy: Policy) -> str:
    if inp.outcome == m.UNMAPPED:
        return NEEDS_TRIAGE
    days = inp.appeal_days_remaining
    if days is not None and days < 0:
        return DEADLINE_PASSED
    if (inp.outstanding_balance or 0) < policy.low_value_below:
        return LOW_VALUE
    if days is not None and days <= policy.urgent_within_days:
        return URGENT
    return STANDARD


def _reasons(inp: LineInput, tier: str) -> List[str]:
    out = []
    bal = inp.outstanding_balance
    out.append("${:,.2f} outstanding".format(bal) if bal is not None else "Outstanding balance is not known")
    days = inp.appeal_days_remaining
    if days is None:
        out.append("No appeal deadline is known - confirm one")
    elif days < 0:
        out.append("Appeal deadline {} appears to have passed ({} day(s) ago) - confirm before any appeal work".format(
            inp.appeal_deadline.isoformat() if inp.appeal_deadline else "?", -days))
    elif days == 0:
        out.append("Appeal deadline is today ({})".format(inp.appeal_deadline.isoformat() if inp.appeal_deadline else "?"))
    else:
        out.append("Appeal deadline {} - {} day(s) left".format(
            inp.appeal_deadline.isoformat() if inp.appeal_deadline else "?", days))
    if inp.outcome == m.UNMAPPED:
        out.append("CARC is not in the active mapping, so no cause was analysed")
    elif inp.primary_status:
        out.append("Most likely cause: " + m.STATUS_LABELS[inp.primary_status].lower())
    return out


def score_line(inp: LineInput, policy: Policy) -> Scored:
    v, u, e = value_factor(inp.outstanding_balance, policy), urgency_factor(inp.appeal_days_remaining, policy), \
        evidence_factor(inp, policy)
    w = policy.weights
    score = round(100 * (w["value"] * v + w["urgency"] * u + w["evidence"] * e), 1)
    tier = tier_for(inp, policy)
    return Scored(inp.line_id, score, tier, v, u, e, _reasons(inp, tier))


def rank_lines(inputs: List[LineInput], policy: Policy, order_keys: Optional[Dict[int, Any]] = None) -> List[Scored]:
    """Score every line and number them 1..N: lane first, then score, then balance, then a stable tie-break.

    `order_keys` maps line_id -> a sortable value (e.g. (invoice_number, line_number)) so ties never depend on
    input order."""
    order_keys = order_keys or {}
    by_id = {i.line_id: i for i in inputs}
    scored = [score_line(i, policy) for i in inputs]
    scored.sort(key=lambda s: (TIER_ORDER[s.tier], -s.score, -(by_id[s.line_id].outstanding_balance or 0),
                               order_keys.get(s.line_id, ()), s.line_id))
    for n, s in enumerate(scored, start=1):
        s.rank = n
    return scored
