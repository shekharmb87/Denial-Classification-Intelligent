"""Evaluate rule hypotheses against a line's evidence context. Pure and deterministic: no DB, no AI.

Status of a hypothesis (checked in this order):
    1. any `requires` field is unknown, or the rule says insufficient_reason   -> insufficient
    2. any `conflicts` check holds, or any `supports` check does not hold      -> contradicted
    3. `supports` is non-empty and every check holds                           -> supported
    4. otherwise                                                               -> possible

A check on an unknown field is neither true nor false (it is "could not be evaluated"), so it can never make a
hypothesis supported, and it is reported as missing information. A hypothesis with no `supports` checks can
therefore never be "supported": a code on its own does not establish a root cause.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from denial_agent.rootcause import model as m
from denial_agent.rootcause.context import EXCLUDED, FIELD_SPECS, MASKED, LineContext
from denial_agent.rootcause.model import (ABSENT, CONFLICTS, CONTEXT, PRESENT, SUPPORTS, UNKNOWN, EvidenceItem,
                                          HypothesisResult, LineAnalysis, MissingItem, RecommendationResult)
from denial_agent.rootcause.rules import ActionDef, Check, Hypothesis, RuleSet

_OP_WORDS = {"eq": "is", "ne": "is not", "in": "is one of", "gt": "is more than", "gte": "is at least",
             "lt": "is less than", "lte": "is at most", "contains": "contains", "present": "is present",
             "absent": "is absent", "true": "is true", "false": "is false"}


# ---- evaluating one check ---------------------------------------------------------------------
def _compare(op: str, actual: Any, expected: Any) -> bool:
    if op == "present":
        return True
    if op == "eq":
        return str(actual).strip().upper() == str(expected).strip().upper()
    if op == "ne":
        return str(actual).strip().upper() != str(expected).strip().upper()
    if op == "in":
        return str(actual).strip().upper() in {str(v).strip().upper() for v in expected}
    if op in ("gt", "gte", "lt", "lte"):
        a, e = float(actual), float(expected)
        return {"gt": a > e, "gte": a >= e, "lt": a < e, "lte": a <= e}[op]
    if op == "contains":
        if isinstance(actual, (list, tuple, set)):
            return str(expected).strip().upper() in {str(v).strip().upper() for v in actual}
        return str(expected).strip().upper() in str(actual).strip().upper()
    if op == "true":
        return actual is True
    if op == "false":
        return actual is False
    raise ValueError("unknown op {}".format(op))


def _simple(ctx: LineContext, check: Check) -> Optional[bool]:
    state = ctx.state(check.key)
    if check.op == "absent":
        return None if state == UNKNOWN else state == ABSENT
    if state == UNKNOWN:
        return None
    if check.op == "present":
        return state == PRESENT
    if state == ABSENT:
        return False            # nothing there to compare: "is Y" / "is true" etc. do not hold
    return _compare(check.op, ctx.value(check.key), check.value)


def eval_check(ctx: LineContext, check: Check) -> Optional[bool]:
    """True / False, or None when the field(s) needed are unknown."""
    if not check.any_of:
        return _simple(ctx, check)
    results = [_simple(ctx, c) for c in check.any_of]
    if any(r is True for r in results):
        return True
    if all(r is False for r in results):
        return False
    return None


# ---- describing evidence in words -------------------------------------------------------------
def describe(ctx: LineContext, key: str) -> str:
    """The field's value as a reader should see it, e.g. 'none on the claim' or 'not provided in this file'."""
    state, value = ctx.state(key), ctx.value(key)
    if state == UNKNOWN:
        return "unknown - {}".format(ctx.why_unknown.get(key, "not provided"))
    if state == ABSENT:
        return "none on the claim"
    if key in MASKED:
        return "present"
    kind = FIELD_SPECS[key][1]
    if kind == "bool":
        return "yes" if value else "no"
    if kind == "list":
        return ", ".join(value) if value else "none in this file (paid lines are not in the file)"
    if kind == "date":
        return value.isoformat()
    if kind == "number":
        return "{:,.2f}".format(value) if isinstance(value, float) and not float(value).is_integer() else "{:,.0f}".format(value)
    return str(value)


def _check_label(check: Check) -> str:
    if check.label:
        return check.label
    if check.any_of:
        return " or ".join(_check_label(c) for c in check.any_of)
    label = FIELD_SPECS[check.key][0]
    return "{} {}{}".format(label, _OP_WORDS[check.op], "" if check.value is None else " {}".format(check.value))


def _check_evidence(ctx: LineContext, check: Check, kind: str) -> Tuple[EvidenceItem, List[MissingItem]]:
    result = eval_check(ctx, check)
    keys = check.keys
    actual = "; ".join("{}: {}".format(FIELD_SPECS[k][0], describe(ctx, k)) for k in keys) if check.any_of \
        else describe(ctx, check.key)
    state = UNKNOWN if result is None else (ABSENT if all(ctx.state(k) == ABSENT for k in keys) else PRESENT)
    item = EvidenceItem(kind, keys[0], _check_label(check), actual, result, state)
    missing = [_missing(ctx, k) for k in keys if ctx.state(k) == UNKNOWN] if result is None else []
    return item, missing


def _missing(ctx: LineContext, key: str) -> MissingItem:
    kind = "policy" if key in EXCLUDED else "field"      # policy exclusions are never "go and get it"
    return MissingItem(kind, key, FIELD_SPECS[key][0], ctx.why_unknown.get(key, "not provided"))


# ---- one hypothesis ---------------------------------------------------------------------------
def evaluate_hypothesis(ctx: LineContext, rule_id: str, hyp: Hypothesis) -> HypothesisResult:
    evidence: List[EvidenceItem] = []
    missing: List[MissingItem] = []

    def add_missing(items: Sequence[MissingItem]) -> None:
        for it in items:
            if all(it.key != x.key or it.type != x.type for x in missing):
                missing.append(it)

    supports_results: List[Optional[bool]] = []
    conflict_results: List[Optional[bool]] = []
    for chk in hyp.supports:
        item, miss = _check_evidence(ctx, chk, SUPPORTS)
        evidence.append(item)
        supports_results.append(item.result)
        add_missing(miss)
    for chk in hyp.conflicts:
        item, miss = _check_evidence(ctx, chk, CONFLICTS)
        evidence.append(item)
        conflict_results.append(item.result)
        add_missing(miss)
    for ci in hyp.context:
        evidence.append(EvidenceItem(CONTEXT, ci.key, ci.label, describe(ctx, ci.key), None, ctx.state(ci.key)))

    unknown_required = [k for k in hyp.requires if ctx.state(k) == UNKNOWN]
    for k in unknown_required:
        add_missing([_missing(ctx, k)])
    for text in hyp.not_in_file:
        missing.append(MissingItem("external", "", text, "not part of this tool's data"))
    if hyp.insufficient_reason:
        missing.append(MissingItem("external", "", hyp.insufficient_reason, "no rule"))

    if unknown_required or hyp.insufficient_reason:
        status = m.INSUFFICIENT
    elif any(r is True for r in conflict_results) or any(r is False for r in supports_results):
        status = m.CONTRADICTED
    elif supports_results and all(r is True for r in supports_results):
        status = m.SUPPORTED
    else:
        status = m.POSSIBLE
    return HypothesisResult(rule_id, hyp.id, hyp.statement, status, evidence=evidence, missing=missing)


# ---- one line ---------------------------------------------------------------------------------
def _system_rec(actions: Dict[str, ActionDef], action_id: str, seq: int, rationale: str,
                source: str = "system") -> RecommendationResult:
    a = actions[action_id]
    return RecommendationResult(seq, a.id, a.label, a.detail, a.owner, a.kind, a.draft_only, source, None, rationale)


def analyse_line(ctx: LineContext, ruleset: RuleSet) -> LineAnalysis:
    actions = ruleset.actions
    result = LineAnalysis(ctx.line_id, m.ANALYSED, warnings=list(ctx.warnings))

    if ctx.status != "mapped":
        result.outcome = m.UNMAPPED
        why = ("Equally specific mapping rows disagree on the category." if ctx.status == "ambiguous"
               else "The CARC is not in the active mapping.")
        result.recommendations.append(_system_rec(actions, "MAP_CODE", 1, why))
        return result

    if ctx.is_denial == "N":
        result.outcome = m.NON_DENIAL
        result.recommendations.append(_system_rec(
            actions, "NON_DENIAL_ADJUSTMENT", 1, "The active mapping marks CARC {} as not a denial.".format(ctx.carc)))
        result.warnings = [w for w in result.warnings if "appeal" not in w.lower()]
        return result

    rules = ruleset.matching(ctx.category_group, ctx.carc)
    if not rules and ruleset.fallback is not None:
        rules = [ruleset.fallback]
    hyps = [evaluate_hypothesis(ctx, r.id, h) for r in rules for h in r.hypotheses]

    ordered = sorted(enumerate(hyps), key=lambda t: (m.STATUS_ORDER[t[1].status], t[0]))
    best = ordered[0][1].status if ordered else None
    for rank, (_, h) in enumerate(ordered, start=1):
        h.rank = rank
        h.is_primary = h.status == best
    result.hypotheses = [h for _, h in ordered]
    if result.hypotheses:
        result.primary_status = best
        result.primary_hypothesis_id = result.hypotheses[0].hypothesis_id

    result.recommendations = _recommendations(ctx, ruleset, result.hypotheses)
    return result


def _recommendations(ctx: LineContext, ruleset: RuleSet, hyps: List[HypothesisResult]) -> List[RecommendationResult]:
    actions = ruleset.actions
    hyp_defs = {h.id: h for r in ruleset.rules for h in r.hypotheses}
    recs: List[RecommendationResult] = []
    seen = set()

    def add(action_id: str, h: Optional[HypothesisResult], rationale: str, source: str = "rule") -> None:
        if action_id in seen:
            return
        seen.add(action_id)
        a = actions[action_id]
        recs.append(RecommendationResult(
            len(recs) + 1, a.id, a.label, a.detail, a.owner, a.kind, a.draft_only, source,
            h.hypothesis_id if h else None, rationale,
            evidence=[e for e in h.evidence if e.kind != CONTEXT] if h else [],
            missing=list(h.missing) if h else []))

    primary = [h for h in hyps if h.is_primary]
    for h in primary:
        d = hyp_defs[h.hypothesis_id]
        if h.status in (m.SUPPORTED, m.POSSIBLE):
            ids, why = d.actions, "{}: {}".format(m.STATUS_LABELS[h.status], h.statement)
        elif h.status == m.INSUFFICIENT:
            ids, why = d.actions_insufficient, "Not enough data to judge: {}".format(h.statement)
        else:
            ids, why = d.actions_contradicted, "The claim data argues against every proposed cause, e.g.: {}".format(h.statement)
        for aid in ids:
            add(aid, h, why)

    if any(mi.type == "field" for h in primary for mi in h.missing):
        names = sorted({mi.label for h in primary for mi in h.missing if mi.type == "field"})
        add("GATHER_MISSING_INFO", primary[0], "Fields that could not be evaluated: {}.".format(", ".join(names)))
    if ctx.needs_rarc_rule:
        add("ADD_RARC_RULE", None, "RARC {} is on a generic CARC with no CARC+RARC mapping row.".format(ctx.rarc or "(none)"))
    if ctx.suggested_action:
        recs.append(RecommendationResult(
            len(recs) + 1, "MAPPING-PLAYBOOK", "Playbook step from your mapping file", ctx.suggested_action,
            "Denials analyst", "none", False, "mapping", None,
            "Generic step your mapping file lists for CARC {}. It is not evidence about this claim.".format(ctx.carc)))
    return recs


def analyse_all(contexts: Sequence[LineContext], ruleset: RuleSet) -> List[LineAnalysis]:
    return [analyse_line(c, ruleset) for c in contexts]
