"""Build the prioritised worklist for a batch from its latest root-cause analysis, store it, read it back."""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pandas as pd
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from denial_agent.db import repository
from denial_agent.db.frames import read_frame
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
    first = {line_id: (label, owner) for line_id, label, owner in session.execute(
        select(Recommendation.line_id, Recommendation.label, Recommendation.owner).where(
            Recommendation.run_id == analysis_run.id, Recommendation.seq == 1))}
    out = []
    for line_id, outcome, primary_status in session.execute(
            select(AnalysisLine.line_id, AnalysisLine.outcome, AnalysisLine.primary_status).where(
                AnalysisLine.run_id == analysis_run.id)):
        if outcome == m.NON_DENIAL or line_id not in contexts:
            continue
        ctx = contexts[line_id]
        label, owner = first.get(line_id, ("", ""))
        out.append(scoring.LineInput(
            line_id=line_id, outcome=outcome, primary_status=primary_status,
            outstanding_balance=ctx.value("outstanding_balance"), appeal_deadline=ctx.value("appeal_deadline"),
            appeal_days_remaining=ctx.value("appeal_days_remaining"), first_action=label, owner=owner))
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
    item_rows = []
    for s in scored:
        i = by_id[s.line_id]
        item_rows.append(dict(
            run_id=run.id, line_id=s.line_id, rank=s.rank, tier=s.tier, score=s.score,
            outstanding_balance=i.outstanding_balance, appeal_deadline=i.appeal_deadline,
            appeal_days_remaining=i.appeal_days_remaining, primary_status=i.primary_status,
            first_action=i.first_action or None, owner=i.owner or None,
            components_json=json.dumps(s.components(policy)), reasons_json=json.dumps(s.reasons)))
    for start in range(0, len(item_rows), 10_000):           # bulk insert in chunks
        session.execute(insert(PriorityItem.__table__), item_rows[start:start + 10_000])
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
    run = session.get(PriorityRun, run_id)
    results = rc.line_results_df(session, run.analysis_run_id) if run else pd.DataFrame()
    cause: Dict[int, str] = {}
    group: Dict[int, str] = {}
    if not results.empty:
        cause = dict(zip(results["line_id"], results["most_likely_cause"]))
        group = dict(zip(results["line_id"], results["category_group"]))
    stmt = (select(PriorityItem.rank, PriorityItem.tier, PriorityItem.score, Invoice.invoice_number, InvoiceLineDenial.line_number,
                   InvoiceLineDenial.cpt_hcpcs, Invoice.payer_name, InvoiceLineDenial.carc, InvoiceLineDenial.rarc,
                   InvoiceLineDenial.group_code, PriorityItem.outstanding_balance, PriorityItem.appeal_deadline,
                   PriorityItem.appeal_days_remaining.label("days_left"), PriorityItem.primary_status.label("cause_status"),
                   PriorityItem.first_action.label("first_step"), PriorityItem.owner, PriorityItem.reasons_json,
                   InvoiceLineDenial.id.label("line_id"))
            .select_from(PriorityItem)
            .join(InvoiceLineDenial, InvoiceLineDenial.id == PriorityItem.line_id)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .where(PriorityItem.run_id == run_id).order_by(PriorityItem.rank))
    df = read_frame(session, stmt)
    if df.empty:
        return pd.DataFrame()
    ids = df["line_id"]
    df["lane"] = [scoring.TIER_LABELS[t] for t in df["tier"]]
    df["rarc"] = df["rarc"].fillna("")
    df["adjustment_group"] = [GROUP_CODE_LABELS.get(g, g) for g in df["group_code"]]
    df["category_group"] = [group.get(i, "") for i in ids]
    df["cause_status"] = df["cause_status"].fillna("")
    df["most_likely_cause"] = [cause.get(i, "") for i in ids]
    df["first_step"] = df["first_step"].fillna("")
    df["owner"] = df["owner"].fillna("")
    df["why"] = [" | ".join(_loads(r)) for r in df["reasons_json"]]
    return df[["rank", "lane", "tier", "score", "invoice_number", "line_number", "cpt_hcpcs", "payer_name", "carc", "rarc",
               "adjustment_group", "category_group", "outstanding_balance", "appeal_deadline", "days_left", "cause_status",
               "most_likely_cause", "first_step", "owner", "why", "line_id"]]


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
