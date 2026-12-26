"""Two-step ingestion: prepare (parse + validate in memory) then commit (write to DB)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd
from sqlalchemy import insert
from sqlalchemy.orm import Session

from denial_agent import config
from denial_agent.db import repository
from denial_agent.db.models import Invoice, InvoiceLineDenial, UploadBatch, ValidationIssue
from denial_agent.ingestion import loader, standardizer, validator
from denial_agent.ingestion.issues import ERROR, INFO, WARNING, Issue
from denial_agent.ingestion.schema import INVOICE_COLUMNS, LINE_COLUMNS


@dataclass
class PreparedBatch:
    file_name: str
    source_rows: int
    valid_df: pd.DataFrame            # typed rows that will be loaded
    rejected_df: pd.DataFrame         # cleaned canonical strings + 'issues' column (no blocked columns)
    issues: List[Issue]
    completeness: pd.DataFrame        # computed on valid rows
    mapped: Dict[str, str]
    dropped: List[Tuple[str, str]]
    derived: List[str] = field(default_factory=list)

    @property
    def counts(self) -> Dict[str, int]:
        return {
            "error": sum(1 for i in self.issues if i.severity == ERROR),
            "warning": sum(1 for i in self.issues if i.severity == WARNING),
            "info": sum(1 for i in self.issues if i.severity == INFO),
        }

    @property
    def invoices_loaded(self) -> int:
        return int(self.valid_df["invoice_number"].nunique()) if len(self.valid_df) else 0

    def issues_df(self) -> pd.DataFrame:
        return pd.DataFrame(
            [{"severity": i.severity, "code": i.code, "row": i.row, "invoice_number": i.invoice_number,
              "field": i.field, "message": i.message} for i in self.issues],
            columns=["severity", "code", "row", "invoice_number", "field", "message"])


def prepare_batch(file_name: str, file_bytes: bytes, sheet_name: Optional[str] = None,
                  payer_rule_keys: Optional[Iterable[str]] = None) -> PreparedBatch:
    raw_df = loader.load_raw(file_name, file_bytes, sheet_name)
    std = standardizer.standardize(raw_df)

    issues: List[Issue] = list(std.issues)
    issues += validator.validate(std.df, std.parse_failed, payer_rule_keys)
    rejected_rows, held_back = validator.reject_whole_invoices(issues, std.df)
    issues += held_back

    keep = ~std.df["source_row"].isin(rejected_rows)
    valid_df = std.df[keep].reset_index(drop=True)

    # Rejected-row export uses the cleaned canonical strings (never the original file),
    # so dropped patient-like columns can't leak back out.
    rejected_df = std.raw[~keep].copy()
    by_row: Dict[int, List[str]] = {}
    for i in issues:
        if i.row is not None and i.severity in (ERROR, INFO) and i.row in rejected_rows:
            by_row.setdefault(i.row, []).append("{}: {}".format(i.code, i.message))
    rejected_df["issues"] = rejected_df["source_row"].map(lambda r: " | ".join(by_row.get(int(r), [])))

    return PreparedBatch(
        file_name=file_name, source_rows=len(raw_df), valid_df=valid_df, rejected_df=rejected_df,
        issues=issues, completeness=standardizer.completeness(valid_df), mapped=std.mapped,
        dropped=std.dropped, derived=std.derived)


def _none_if_blank(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, str):
        return value or None
    if pd.isna(value):
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if hasattr(value, "item"):
        return value.item()
    return value


def commit_batch(session: Session, prepared: PreparedBatch, username: str) -> UploadBatch:
    if prepared.valid_df.empty:
        raise ValueError("There are no valid rows to load.")
    counts = prepared.counts
    summary = {
        "mapped_columns": prepared.mapped,
        "dropped_columns": prepared.dropped,
        "derived": prepared.derived,
        "completeness": prepared.completeness.to_dict("records"),
    }
    batch = UploadBatch(
        file_name=prepared.file_name, uploaded_by=username, schema_version=config.SCHEMA_VERSION,
        source_rows=prepared.source_rows, loaded_rows=len(prepared.valid_df),
        rejected_rows=prepared.source_rows - len(prepared.valid_df),
        invoices_loaded=prepared.invoices_loaded, error_count=counts["error"],
        warning_count=counts["warning"], info_count=counts["info"],
        summary_json=json.dumps(summary, default=str))
    session.add(batch)
    session.flush()

    # One pass over plain Python records, then one flush for the invoices and bulk inserts for the rest. (Grouping with pandas
    # and flushing per invoice took minutes on a 100,000-line file.)
    by_invoice: Dict[object, List[Dict[str, object]]] = {}
    for rec in prepared.valid_df.to_dict("records"):
        by_invoice.setdefault(rec["invoice_number"], []).append(rec)

    invoices: List[Invoice] = []
    for recs in by_invoice.values():
        header: Dict[str, object] = {}
        for col in INVOICE_COLUMNS:
            # Blank on one line but present on a sibling line: take the first non-blank value.
            non_blank = [v for v in (_none_if_blank(r[col]) for r in recs) if v is not None]
            header[col] = non_blank[0] if non_blank else None
        invoices.append(Invoice(batch_id=batch.id, payer_key=recs[0]["payer_key"], **header))
    session.add_all(invoices)
    session.flush()                                          # gives every invoice its id in one round of inserts

    line_rows = []
    for invoice, recs in zip(invoices, by_invoice.values()):
        for rec in recs:
            fields = {col: _none_if_blank(rec[col]) for col in LINE_COLUMNS}
            line_rows.append(dict(invoice_id=invoice.id, source_row=int(rec["source_row"]), **fields))
    if line_rows:
        session.execute(insert(InvoiceLineDenial.__table__), line_rows)
    if prepared.issues:
        session.execute(insert(ValidationIssue.__table__), [dict(
            batch_id=batch.id, source_row=i.row, invoice_number=i.invoice_number, field=i.field,
            severity=i.severity, code=i.code, message=i.message) for i in prepared.issues])
    repository.audit(session, username, "upload_committed",
                     "batch {} file={} loaded={} rejected={}".format(
                         batch.id, prepared.file_name, batch.loaded_rows, batch.rejected_rows))
    session.flush()
    return batch
