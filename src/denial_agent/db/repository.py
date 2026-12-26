"""Small query helpers used by the UI and services."""
from __future__ import annotations

import json
from typing import Dict, List, Optional

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from denial_agent import config
from denial_agent.ingestion.validator import npi_checksum_ok
from denial_agent.db.models import (
    AppSetting,
    AuditLog,
    Invoice,
    InvoiceLineDenial,
    PayerRule,
    ProviderEnrollment,
    UploadBatch,
    ValidationIssue,
    utcnow,
)


def audit(session: Session, username: str, action: str, detail: str = "") -> None:
    session.add(AuditLog(username=username, action=action, detail=detail))


def audit_export(session: Session, username: str, file_name: str, rows: int) -> None:
    """Record that a person downloaded data from the app (the file name and row count, never the content)."""
    audit(session, username, "export_downloaded", "{} ({:,} rows)".format(file_name, rows))


# ---- settings -----------------------------------------------------------------------------
def get_setting(session: Session, key: str, default: Optional[str] = None) -> Optional[str]:
    row = session.get(AppSetting, key)
    return row.value if row else default


def set_setting(session: Session, key: str, value: str, username: str) -> None:
    row = session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value, updated_by=username))
    else:
        row.value, row.updated_by, row.updated_at = value, username, utcnow()
    audit(session, username, "setting_changed", "{}={}".format(key, value[:80]))


def get_provider_name(session: Session) -> str:
    return get_setting(session, "provider_name", config.DEFAULT_PROVIDER_NAME) or config.DEFAULT_PROVIDER_NAME


def clean_provider_name(raw: str) -> str:
    """Normalise whitespace; reject empty, over-long, or control-character names."""
    name = " ".join(raw.split())
    if not name:
        raise ValueError("Provider name can't be empty.")
    if len(name) > config.MAX_PROVIDER_NAME_LEN:
        raise ValueError("Provider name must be at most {} characters.".format(config.MAX_PROVIDER_NAME_LEN))
    if any(ord(ch) < 32 for ch in name):
        raise ValueError("Provider name can't contain control characters.")
    return name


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


# ---- provider enrollment ---------------------------------------------------------------------
ENROLLMENT_COLUMNS = ["payer_name", "npi", "note"]
MAX_ENROLLMENT_ROWS = 200_000


def provider_enrollment_df(session: Session) -> pd.DataFrame:
    rows = session.scalars(select(ProviderEnrollment).order_by(ProviderEnrollment.payer_name, ProviderEnrollment.npi)).all()
    return pd.DataFrame([{"payer_name": r.payer_name, "npi": r.npi, "note": r.note or ""} for r in rows],
                        columns=ENROLLMENT_COLUMNS)


def enrollment_by_payer(session: Session) -> Dict[str, set]:
    """payer_key -> set of enrolled NPIs. A payer with no entry has NO list (absence then means nothing)."""
    out: Dict[str, set] = {}
    for key, npi in session.execute(select(ProviderEnrollment.payer_key, ProviderEnrollment.npi)):
        out.setdefault(key, set()).add(npi)
    return out


def replace_provider_enrollment(session: Session, df: pd.DataFrame, username: str) -> int:
    """Replace the whole enrollment list. Every row is checked; one bad row rejects the lot (nothing is half-saved)."""
    missing = {"payer_name", "npi"} - set(df.columns)
    if missing:
        raise ValueError("Missing column(s): {}. Expected: {}.".format(", ".join(sorted(missing)), ", ".join(ENROLLMENT_COLUMNS)))
    if len(df) > MAX_ENROLLMENT_ROWS:
        raise ValueError("Too many rows ({:,}); the limit is {:,}.".format(len(df), MAX_ENROLLMENT_ROWS))
    cleaned: Dict[tuple, ProviderEnrollment] = {}
    problems: List[str] = []
    for i, rec in enumerate(df.to_dict("records"), start=2):          # row 1 is the header
        name = "" if pd.isna(rec.get("payer_name")) else str(rec.get("payer_name")).strip()
        npi = "" if pd.isna(rec.get("npi")) else str(rec.get("npi")).strip()
        note = "" if pd.isna(rec.get("note")) else str(rec.get("note", "")).strip()
        if not name and not npi:
            continue                                                  # fully blank row (spreadsheet padding)
        if not name:
            problems.append("row {}: payer_name is blank".format(i))
        elif not (npi.isdigit() and len(npi) == 10 and npi_checksum_ok(npi)):
            problems.append("row {}: '{}' is not a valid 10-digit NPI".format(i, npi))
        else:
            key = (normalize_payer_key(name), npi)
            if key in cleaned:
                problems.append("row {}: NPI {} is listed twice for '{}'".format(i, npi, name))
            else:
                cleaned[key] = ProviderEnrollment(payer_key=key[0], payer_name=name, npi=npi, note=note[:255] or None,
                                                  updated_by=username, updated_at=utcnow())
        if len(problems) >= 10:
            break
    if problems:
        raise ValueError("Nothing was saved. " + "; ".join(problems[:10]) + (" ..." if len(problems) >= 10 else ""))
    for existing in session.scalars(select(ProviderEnrollment)):
        session.delete(existing)
    session.flush()
    session.add_all(cleaned.values())
    audit(session, username, "provider_enrollment_replaced",
          "{} row(s), {} payer(s)".format(len(cleaned), len({k[0] for k in cleaned})))
    return len(cleaned)
