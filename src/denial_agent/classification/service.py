"""Run classification for an uploaded batch and read the results back."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict

import pandas as pd
from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from denial_agent.classification import engine
from denial_agent.db import repository
from denial_agent.db.frames import read_frame
from denial_agent.db.models import Classification, Invoice, InvoiceLineDenial
from denial_agent.ingestion.schema import GROUP_CODE_LABELS
from denial_agent.reference import service as reference


class NoActiveMapping(ValueError):
    """No CARC mapping has been activated yet."""


@dataclass
class ClassifyResult:
    mapping_version_id: int
    lines: int
    counts: Dict[str, int]


def classify_batch(session: Session, batch_id: int, username: str) -> ClassifyResult:
    version = reference.active_version(session)
    if version is None:
        raise NoActiveMapping("No CARC mapping is active. An administrator must upload one first (Admin > Denial categories).")

    stmt = (select(InvoiceLineDenial.id, InvoiceLineDenial.carc, InvoiceLineDenial.group_code, InvoiceLineDenial.rarc)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id).where(Invoice.batch_id == batch_id))
    lines = pd.DataFrame(session.execute(stmt).all(), columns=["line_id", "carc", "group_code", "rarc"])
    if lines.empty:
        raise ValueError("Batch {} has no lines.".format(batch_id))
    lines["rarc"] = lines["rarc"].fillna("")

    result = engine.classify_lines(lines, reference.mapping_df(session, version.id))

    line_ids = select(InvoiceLineDenial.id).join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id) \
        .where(Invoice.batch_id == batch_id)
    session.execute(delete(Classification).where(Classification.line_id.in_(line_ids)))
    rows = [dict(line_id=int(lid), mapping_version_id=version.id, classified_by=username, **{
                k: (None if v is None or (not isinstance(v, (bool, str)) and pd.isna(v)) else v) for k, v in rec.items()})
            for lid, rec in zip(lines["line_id"], result.to_dict("records"))]
    for i in range(0, len(rows), 10_000):                    # bulk insert in chunks; one ORM object per line was slow on big files
        session.execute(insert(Classification.__table__), rows[i:i + 10_000])
    counts = result["status"].value_counts().to_dict()
    repository.audit(session, username, "classification_run",
                     "batch {} mapping v{} lines={} {}".format(batch_id, version.id, len(lines), counts))
    session.flush()
    return ClassifyResult(version.id, len(lines), {k: int(counts.get(k, 0)) for k in
                                                   (engine.MAPPED, engine.UNMAPPED, engine.AMBIGUOUS)})


def classified_lines_df(session: Session, batch_id: int) -> pd.DataFrame:
    """One row per denial line with its classification (empty frame if never classified)."""
    stmt = (select(Invoice.invoice_number, Invoice.payer_name, InvoiceLineDenial.line_number, InvoiceLineDenial.cpt_hcpcs,
                   InvoiceLineDenial.group_code, InvoiceLineDenial.carc, InvoiceLineDenial.rarc,
                   InvoiceLineDenial.outstanding_balance, Classification.status, Classification.category_group,
                   Classification.category, Classification.subcategory, Classification.is_denial, Classification.matched_by,
                   Classification.generic, Classification.needs_rarc_rule, Classification.suggested_action,
                   Classification.candidates, Classification.mapping_version_id.label("mapping_version"))
            .select_from(Invoice)
            .join(InvoiceLineDenial, InvoiceLineDenial.invoice_id == Invoice.id)
            .join(Classification, Classification.line_id == InvoiceLineDenial.id)
            .where(Invoice.batch_id == batch_id).order_by(Invoice.invoice_number, InvoiceLineDenial.line_number))
    df = read_frame(session, stmt)
    if df.empty:
        return pd.DataFrame()
    df["adjustment_group"] = [GROUP_CODE_LABELS.get(g, g) for g in df["group_code"]]
    df["rarc"] = df["rarc"].fillna("")
    df["is_denial"] = df["is_denial"].fillna("")
    df["generic"] = df["generic"].eq(True)
    df["needs_rarc_rule"] = df["needs_rarc_rule"].eq(True)
    return df[["invoice_number", "payer_name", "line_number", "cpt_hcpcs", "group_code", "adjustment_group", "carc", "rarc",
               "outstanding_balance", "status", "category_group", "category", "subcategory", "is_denial", "matched_by", "generic",
               "needs_rarc_rule", "suggested_action", "candidates", "mapping_version"]]


def unclassified_line_count(session: Session, batch_id: int) -> int:
    """Lines in the batch that have no classification yet."""
    stmt = (select(func.count()).select_from(InvoiceLineDenial)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .outerjoin(Classification, Classification.line_id == InvoiceLineDenial.id)
            .where(Invoice.batch_id == batch_id, Classification.id.is_(None)))
    return int(session.scalar(stmt) or 0)
