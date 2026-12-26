"""Assemble one row per line of a batch for the analytics page: invoice header + line + classification, plus the
latest root-cause analysis and worklist when they exist. Read-only."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from denial_agent.analytics import metrics
from denial_agent.db.frames import read_frame
from denial_agent.db.models import (AnalysisLine, AnalysisRun, Classification, Invoice, InvoiceLineDenial, PriorityItem,
                                    PriorityRun, RootCauseHypothesis)
from denial_agent.ingestion.schema import GROUP_CODE_LABELS
from denial_agent.prioritization import service as pz
from denial_agent.rootcause import service as rc


@dataclass
class BatchData:
    frame: pd.DataFrame
    analysis_run: Optional[AnalysisRun]
    priority_run: Optional[PriorityRun]
    analysis_stale: list
    priority_stale: list


def _category_group(status: Optional[str], group: Optional[str]) -> str:
    if status is None:
        return metrics.UNCLASSIFIED_LABEL
    if status != "mapped":
        return metrics.UNMAPPED_LABEL
    return group or metrics.UNMAPPED_LABEL


def build_frame(session: Session, batch_id: int) -> pd.DataFrame:
    """The lines with their classification (the expensive part; pages cache it)."""
    stmt = (select(InvoiceLineDenial.id.label("line_id"), Invoice.invoice_number, Invoice.payer_name, Invoice.payer_type,
                   Invoice.date_of_service, Invoice.denial_date, InvoiceLineDenial.line_number, InvoiceLineDenial.cpt_hcpcs,
                   InvoiceLineDenial.group_code, InvoiceLineDenial.carc, InvoiceLineDenial.rarc, InvoiceLineDenial.denied_amount,
                   InvoiceLineDenial.outstanding_balance, Classification.status.label("_status"),
                   Classification.is_denial, Classification.category.label("_category"),
                   Classification.category_group.label("_group"))
            .select_from(Invoice)
            .join(InvoiceLineDenial, InvoiceLineDenial.invoice_id == Invoice.id)
            .outerjoin(Classification, Classification.line_id == InvoiceLineDenial.id)
            .where(Invoice.batch_id == batch_id).order_by(Invoice.invoice_number, InvoiceLineDenial.line_number))
    raw = read_frame(session, stmt)
    status = raw["_status"]
    raw["adjustment_group"] = [GROUP_CODE_LABELS.get(g, g) for g in raw["group_code"]]
    raw["rarc"] = raw["rarc"].fillna("")
    raw["class_status"] = status.fillna("not classified")
    raw["category"] = raw["_category"].where(status == "mapped", None)
    none_if_na = lambda v: None if pd.isna(v) else v                     # noqa: E731  (None, never NaN: None means "not classified")
    raw["category_group"] = [_category_group(none_if_na(st), none_if_na(grp)) for st, grp in zip(status, raw["_group"])]
    frame = raw[["line_id", "invoice_number", "payer_name", "payer_type", "date_of_service", "denial_date", "line_number",
                 "cpt_hcpcs", "group_code", "adjustment_group", "carc", "rarc", "denied_amount", "outstanding_balance",
                 "class_status", "is_denial", "category", "category_group"]]
    analysis = rc.latest_run(session, batch_id)
    priority = pz.latest_run(session, batch_id)
    return _with_results(session, frame, analysis, priority)


def line_frame(session: Session, batch_id: int, frame: Optional[pd.DataFrame] = None) -> BatchData:
    """Everything the analytics page needs. Pass `frame` (from build_frame, possibly cached) to skip rebuilding it."""
    if frame is None:
        frame = build_frame(session, batch_id)
    analysis = rc.latest_run(session, batch_id)
    priority = pz.latest_run(session, batch_id)
    a_stale = rc.staleness(session, analysis) if analysis else []
    p_stale = pz.staleness(session, priority) if priority else []
    return BatchData(frame, analysis, priority, a_stale, p_stale)


def _with_results(session: Session, frame: pd.DataFrame, analysis, priority) -> pd.DataFrame:
    if analysis is not None:
        al = pd.DataFrame([(a.line_id, a.outcome, a.primary_status, a.primary_hypothesis_id) for a in session.scalars(
            select(AnalysisLine).where(AnalysisLine.run_id == analysis.id))],
            columns=["line_id", "outcome", "primary_status", "primary_hypothesis"])
        text = pd.DataFrame([(h.line_id, h.statement) for h in session.scalars(select(RootCauseHypothesis).where(
            RootCauseHypothesis.run_id == analysis.id, RootCauseHypothesis.rank == 1))],
            columns=["line_id", "most_likely_cause"])
        frame = frame.merge(al, on="line_id", how="left").merge(text, on="line_id", how="left")
    if priority is not None:
        pi = pd.DataFrame([(p.line_id, p.tier, p.score, p.appeal_days_remaining, p.appeal_deadline, p.owner)
                           for p in session.scalars(select(PriorityItem).where(PriorityItem.run_id == priority.id))],
                          columns=["line_id", "tier", "score", "appeal_days_remaining", "appeal_deadline", "owner"])
        frame = frame.merge(pi, on="line_id", how="left")
    return frame
