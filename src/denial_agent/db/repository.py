"""Small query helpers used by the UI and services."""
from __future__ import annotations

import json
from typing import Dict, List, Optional

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from denial_agent.db.models import (
    AuditLog,
    Invoice,
    InvoiceLineDenial,
    PayerRule,
    UploadBatch,
    ValidationIssue,
    utcnow,
)


def audit(session: Session, username: str, action: str, detail: str = "") -> None:
    session.add(AuditLog(username=username, action=action, detail=detail))


# ---- batches ------------------------------------------------------------------------------
def list_batches(session: Session) -> List[UploadBatch]:
    return list(session.scalars(select(UploadBatch).order_by(UploadBatch.id.desc())))


def batch_issues_df(session: Session, batch_id: int) -> pd.DataFrame:
    rows = session.scalars(select(ValidationIssue).where(ValidationIssue.batch_id == batch_id)
                           .order_by(ValidationIssue.id)).all()
    return pd.DataFrame(
        [{"severity": r.severity, "code": r.code, "row": r.source_row, "invoice_number": r.invoice_number,
          "field": r.field, "message": r.message} for r in rows],
        columns=["severity", "code", "row", "invoice_number", "field", "message"])


def batch_summary(batch: UploadBatch) -> Dict:
    return json.loads(batch.summary_json) if batch.summary_json else {}


def batch_lines_df(session: Session, batch_id: int) -> pd.DataFrame:
    """Line-level view joined with invoice header (used by later analytics milestones)."""
    stmt = (select(Invoice, InvoiceLineDenial).join(InvoiceLineDenial, InvoiceLineDenial.invoice_id == Invoice.id)
            .where(Invoice.batch_id == batch_id))
    records = []
    for inv, line in session.execute(stmt):
        rec = {c.name: getattr(inv, c.name) for c in Invoice.__table__.columns}
        rec.update({c.name: getattr(line, c.name) for c in InvoiceLineDenial.__table__.columns})
        records.append(rec)
    return pd.DataFrame(records)


# ---- payer rules --------------------------------------------------------------------------
def payer_rules_df(session: Session) -> pd.DataFrame:
    rows = session.scalars(select(PayerRule).order_by(PayerRule.payer_name)).all()
    return pd.DataFrame(
        [{"payer_name": r.payer_name, "payer_type": r.payer_type or "",
          "timely_filing_days": r.timely_filing_days, "appeal_days": r.appeal_days,
          "source_note": r.source_note or ""} for r in rows],
        columns=["payer_name", "payer_type", "timely_filing_days", "appeal_days", "source_note"])


def payer_rule_keys(session: Session) -> List[str]:
    return list(session.scalars(select(PayerRule.payer_key)))


def normalize_payer_key(name: str) -> str:
    return " ".join(name.upper().split())


def replace_payer_rules(session: Session, df: pd.DataFrame, username: str) -> int:
    """Replace the whole payer-rule table with `df`. Returns the number of rules saved."""
    required = {"payer_name", "timely_filing_days"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError("Missing column(s): {}".format(", ".join(sorted(missing))))
    cleaned: Dict[str, PayerRule] = {}
    for rec in df.to_dict("records"):
        name = str(rec.get("payer_name") or "").strip()
        if not name:
            continue
        key = normalize_payer_key(name)
        if key in cleaned:
            raise ValueError("Payer '{}' appears more than once.".format(name))
        cleaned[key] = PayerRule(
            payer_key=key, payer_name=name,
            payer_type=(str(rec.get("payer_type") or "").strip() or None),
            timely_filing_days=_pos_int(rec.get("timely_filing_days"), "timely_filing_days", name),
            appeal_days=_pos_int(rec.get("appeal_days"), "appeal_days", name),
            source_note=(str(rec.get("source_note") or "").strip() or None),
            updated_by=username, updated_at=utcnow())
    for existing in session.scalars(select(PayerRule)):
        session.delete(existing)
    session.flush()
    session.add_all(cleaned.values())
    audit(session, username, "payer_rules_replaced", "{} rule(s)".format(len(cleaned)))
    return len(cleaned)


def _pos_int(value: object, column: str, payer: str) -> Optional[int]:
    if value is None or (isinstance(value, float) and pd.isna(value)) or str(value).strip() == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("{} for '{}' must be a whole number of days.".format(column, payer))
    if number != int(number) or number <= 0:
        raise ValueError("{} for '{}' must be a positive whole number of days.".format(column, payer))
    return int(number)
