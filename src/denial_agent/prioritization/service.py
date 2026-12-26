"""Build the prioritised worklist for a batch from its latest root-cause analysis, store it, read it back."""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from denial_agent.db import repository
from denial_agent.db.models import (AnalysisLine, AnalysisRun, Invoice, InvoiceLineDenial, PriorityItem, PriorityRun,
                                    Recommendation)
from denial_agent.ingestion.schema import GROUP_CODE_LABELS
from denial_agent.prioritization import scoring
from denial_agent.prioritization.policy import Policy, get_policy
from denial_agent.rootcause import context as ctx_mod
from denial_agent.rootcause import model as m
from denial_agent.rootcause import service as rc


class NotAnalysed(ValueError):
    """The batch has no root-cause analysis yet; the worklist is built from one."""


@dataclass
class PrioritySummary:
    run_id: int
    items: int
    counts: Dict[str, int]


def _inputs(session: Session, analysis_run: AnalysisRun) -> List[scoring.LineInput]:
    """Scoring inputs for every denial line in the analysis. Deadlines use the analysis' own as-of date and the
    same context code the root-cause engine used, so the two pages can never disagree about a deadline."""
    df = rc.analysis_frame(session, analysis_run.batch_id)
    contexts = {c.line_id: c for c in ctx_mod.build_contexts(df, rc.payer_rules(session), analysis_run.as_of)}
    first = {r.line_id: r for r in session.scalars(select(Recommendation).where(
        Recommendation.run_id == analysis_run.id, Recommendation.seq == 1))}
    out = []
    for al in session.scalars(select(AnalysisLine).where(AnalysisLine.run_id == analysis_run.id)):
        if al.outcome == m.NON_DENIAL or al.line_id not in contexts:
            continue
        ctx = contexts[al.line_id]
        rec = first.get(al.line_id)
        out.append(scoring.LineInput(
            line_id=al.line_id, outcome=al.outcome, primary_status=al.primary_status,
            outstanding_balance=ctx.value("outstanding_balance"), appeal_deadline=ctx.value("appeal_deadline"),
            appeal_days_remaining=ctx.value("appeal_days_remaining"),
            first_action=rec.label if rec else "", owner=rec.owner if rec else ""))
    return out


def build_worklist(session: Session, batch_id: int, username: str, policy: Optional[Policy] = None) -> PrioritySummary:
    analysis_run = rc.latest_run(session, batch_id)
    if analysis_run is None:
        raise NotAnalysed("This batch has not been analysed yet. Run the root-cause analysis first.")
    policy = policy or get_policy()
    inputs = _inputs(session, analysis_run)
    if not inputs:
        raise ValueError("Batch {} has no denial lines to prioritise.".format(batch_id))
    keys = {row.id: (row.invoice_number, row.line_number) for row in session.execute(
        select(InvoiceLineDenial.id, Invoice.invoice_number, InvoiceLineDenial.line_number)
        .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id).where(Invoice.batch_id == batch_id))}
    scored = scoring.rank_lines(inputs, policy, keys)
    by_id = {i.line_id: i for i in inputs}

    counts = Counter(s.tier for s in scored)
    run = PriorityRun(batch_id=batch_id, analysis_run_id=analysis_run.id, run_by=username, policy_hash=policy.fingerprint,
                      items=len(scored), counts_json=json.dumps(dict(counts)))
    session.add(run)
    session.flush()
    for s in scored:
        i = by_id[s.line_id]
        session.add(PriorityItem(
            run_id=run.id, line_id=s.line_id, rank=s.rank, tier=s.tier, score=s.score,
            outstanding_balance=i.outstanding_balance, appeal_deadline=i.appeal_deadline,
            appeal_days_remaining=i.appeal_days_remaining, primary_status=i.primary_status,
            first_action=i.first_action or None, owner=i.owner or None,
            components_json=json.dumps(s.components(policy)), reasons_json=json.dumps(s.reasons)))
    repository.audit(session, username, "worklist_built", "batch {} priority run {} from analysis run {} items={} {}".format(
        batch_id, run.id, analysis_run.id, len(scored), dict(counts)))
    session.flush()
    return PrioritySummary(run.id, len(scored), dict(counts))


# ---- reading back ----------------------------------------------------------------------------
def latest_run(session: Session, batch_id: int) -> Optional[PriorityRun]:
    return session.scalar(select(PriorityRun).where(PriorityRun.batch_id == batch_id)
                          .order_by(PriorityRun.id.desc()).limit(1))


def staleness(session: Session, run: PriorityRun) -> List[str]:
    """Reasons the stored worklist may no longer match the current analysis or policy (empty = current)."""
    reasons: List[str] = []
    newest = session.scalar(select(func.max(AnalysisRun.id)).where(AnalysisRun.batch_id == run.batch_id))
    if newest and newest != run.analysis_run_id:
        reasons.append("The root-cause analysis was re-run after this worklist was built.")
    else:
        analysis = session.get(AnalysisRun, run.analysis_run_id)
        if analysis is not None:
            reasons.extend(rc.staleness(session, analysis))
    if run.policy_hash != get_policy().fingerprint:
        reasons.append("The prioritisation policy changed after this worklist was built.")
    return reasons


def _loads(text: Optional[str]) -> Any:
    return json.loads(text) if text else []


def worklist_df(session: Session, run_id: int) -> pd.DataFrame:
    """One row per ranked line, in rank order, for tables and export."""
    stmt = (select(PriorityItem, Invoice, InvoiceLineDenial)
            .join(InvoiceLineDenial, InvoiceLineDenial.id == PriorityItem.line_id)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .where(PriorityItem.run_id == run_id).order_by(PriorityItem.rank))
    cause: Dict[int, str] = {}
    group: Dict[int, str] = {}
    run = session.get(PriorityRun, run_id)
    results = rc.line_results_df(session, run.analysis_run_id) if run else pd.DataFrame()
    if not results.empty:
        cause = dict(zip(results["line_id"], results["most_likely_cause"]))
        group = dict(zip(results["line_id"], results["category_group"]))
    records = []
    for item, inv, line in session.execute(stmt):
        records.append({
            "rank": item.rank, "lane": scoring.TIER_LABELS[item.tier], "tier": item.tier, "score": item.score,
            "invoice_number": inv.invoice_number, "line_number": line.line_number, "cpt_hcpcs": line.cpt_hcpcs,
            "payer_name": inv.payer_name, "carc": line.carc, "rarc": line.rarc or "",
            "adjustment_group": GROUP_CODE_LABELS.get(line.group_code, line.group_code),
            "category_group": group.get(line.id, ""), "outstanding_balance": item.outstanding_balance,
            "appeal_deadline": item.appeal_deadline, "days_left": item.appeal_days_remaining,
            "cause_status": item.primary_status or "", "most_likely_cause": cause.get(line.id, ""),
            "first_step": item.first_action or "", "owner": item.owner or "",
            "why": " | ".join(_loads(item.reasons_json)), "line_id": line.id})
    return pd.DataFrame(records)


def line_breakdown(session: Session, run_id: int, line_id: int) -> Optional[Dict[str, Any]]:
    item = session.scalar(select(PriorityItem).where(PriorityItem.run_id == run_id, PriorityItem.line_id == line_id))
    if item is None:
        return None
    return {"rank": item.rank, "tier": item.tier, "score": item.score, "components": _loads(item.components_json),
            "reasons": _loads(item.reasons_json)}


def lane_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Lines and dollars per lane, in working order."""
    rows = []
    for tier in sorted(scoring.TIER_ORDER, key=scoring.TIER_ORDER.get):
        part = df[df["tier"] == tier]
        rows.append({"lane": scoring.TIER_LABELS[tier], "lines": len(part),
                     "outstanding $": float(part["outstanding_balance"].fillna(0).sum()), "what it means": scoring.TIER_HELP[tier]})
    return pd.DataFrame(rows)


def owner_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Workload per team (the owner of each line's first suggested step), excluding low-value lines."""
    work = df[~df["tier"].isin([scoring.LOW_VALUE])].copy()
    work["owner"] = work["owner"].replace("", "(no owner)")
    work["act_now"] = work["tier"] == scoring.URGENT
    grouped = work.groupby("owner").agg(lines=("line_id", "size"), act_now=("act_now", "sum"),
                                        outstanding=("outstanding_balance", "sum"), top_score=("score", "max"))
    return (grouped.reset_index().rename(columns={"outstanding": "outstanding $", "act_now": "act now"})
            .sort_values(["act now", "outstanding $"], ascending=False))
