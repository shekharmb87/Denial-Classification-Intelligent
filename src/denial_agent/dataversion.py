"""A cheap fingerprint of everything a batch's result tables are built from. Pages cache their big frames under it: while the
token is unchanged the cached frame is exactly what a fresh query would return, and any re-classification, re-analysis,
re-ranking or review decision changes the token, so the next view reloads. Computing it takes a few aggregate queries."""
from __future__ import annotations

from typing import Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from denial_agent.db.models import (AnalysisRun, Classification, Invoice, InvoiceLineDenial, PriorityRun, ReviewDecision)


def batch_token(session: Session, batch_id: int) -> Tuple:
    cls = session.execute(
        select(func.count(Classification.id), func.max(Classification.id), func.max(Classification.classified_at),
               func.max(Classification.mapping_version_id))
        .join(InvoiceLineDenial, InvoiceLineDenial.id == Classification.line_id)
        .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id).where(Invoice.batch_id == batch_id)).one()
    analysis = session.scalar(select(func.max(AnalysisRun.id)).where(AnalysisRun.batch_id == batch_id))
    priority = session.scalar(select(func.max(PriorityRun.id)).where(PriorityRun.batch_id == batch_id))
    decisions = session.scalar(select(func.max(ReviewDecision.id)).where(ReviewDecision.run_id == analysis)) if analysis else None
    return (tuple(cls), analysis, priority, decisions)
