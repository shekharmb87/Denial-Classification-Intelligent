"""Row-level and cross-row validation of standardized data."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Set, Tuple

import pandas as pd

from denial_agent.ingestion.issues import ERROR, INFO, WARNING, Issue
from denial_agent.ingestion.schema import (
    COLUMN_BY_NAME,
    GROUP_CODES,
    INVOICE_COLUMNS,
    REQUIRED,
)

_CARC_RE = re.compile(r"^(\d{1,3}|[A-Z]\d{1,2})$")
_RARC_RE = re.compile(r"^[A-Z]{1,5}\d{1,4}$")
_CPT_RE = re.compile(r"^([0-9]{4}[0-9FTU]|[A-V][0-9]{4})$")
_MODIFIER_RE = re.compile(r"^[A-Z0-9]{2}$")
_POS_RE = re.compile(r"^\d{2}$")
_FREQ_RE = re.compile(r"^\d$")
_NPI_RE = re.compile(r"^\d{10}$")

# Header facts must agree across all lines of one invoice (blank on a line is allowed).
_HEADER_CONFLICT_FIELDS = [c for c in INVOICE_COLUMNS if c != "payer_name"] + ["payer_key"]


def npi_checksum_ok(npi: str) -> bool:
    """Luhn check with the 80840 prefix used for NPIs."""
    digits = "80840" + npi
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 0:
            total += d
        else:
            d *= 2
            total += d - 9 if d > 9 else d
    return total % 10 == 0


def _blank(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    return bool(pd.isna(value))


def validate(df: pd.DataFrame, parse_failed: Set[Tuple[int, str]],
             payer_rule_keys: Optional[Iterable[str]] = None) -> List[Issue]:
    issues: List[Issue] = []
    records = df.to_dict("records")

    def add(severity: str, code: str, message: str, rec: Dict, field: Optional[str] = None) -> None:
        issues.append(Issue(severity, code, message, row=int(rec["source_row"]), field=field,
                            invoice_number=rec["invoice_number"] or None))

    # ---- per-row checks ---------------------------------------------------------------
    for rec in records:
        row = int(rec["source_row"])

        for name, spec in COLUMN_BY_NAME.items():
            if spec.tier == REQUIRED and _blank(rec[name]) and (row, name) not in parse_failed:
                add(ERROR, "MISSING_REQUIRED", "Required value '{}' is blank.".format(name), rec, name)

        if rec["group_code"] and rec["group_code"] not in GROUP_CODES:
            add(ERROR, "INVALID_GROUP_CODE", "group_code {!r} must be one of {}.".format(
                rec["group_code"], "/".join(GROUP_CODES)), rec, "group_code")
        if rec["carc"] and not _CARC_RE.match(rec["carc"]):
            add(ERROR, "INVALID_CARC_FORMAT", "CARC {!r} is not a valid code format.".format(rec["carc"]), rec, "carc")
        for token in filter(None, rec["rarc"].split(";")):
            if not _RARC_RE.match(token):
                add(WARNING, "INVALID_RARC_FORMAT", "RARC {!r} is not a valid code format.".format(token), rec, "rarc")
        if rec["cpt_hcpcs"] and not _CPT_RE.match(rec["cpt_hcpcs"]):
            add(WARNING, "INVALID_CPT_FORMAT", "CPT/HCPCS {!r} is not a valid code format.".format(rec["cpt_hcpcs"]), rec, "cpt_hcpcs")
        for token in filter(None, rec["modifiers"].split(";")):
            if not _MODIFIER_RE.match(token):
                add(WARNING, "INVALID_MODIFIER", "Modifier {!r} must be 2 letters/digits.".format(token), rec, "modifiers")
        if rec["place_of_service"] and not _POS_RE.match(rec["place_of_service"]):
            add(WARNING, "INVALID_POS", "place_of_service {!r} must be 2 digits.".format(rec["place_of_service"]), rec, "place_of_service")
        if rec["claim_frequency_code"] and not _FREQ_RE.match(rec["claim_frequency_code"]):
            add(WARNING, "INVALID_FREQUENCY", "claim_frequency_code {!r} must be 1 digit.".format(rec["claim_frequency_code"]), rec, "claim_frequency_code")
        for npi_col in ("rendering_npi", "billing_npi"):
            npi = rec[npi_col]
            if npi and not _NPI_RE.match(npi):
                add(WARNING, "INVALID_NPI", "{} {!r} must be 10 digits.".format(npi_col, npi), rec, npi_col)
            elif npi and not npi_checksum_ok(npi):
                add(WARNING, "NPI_CHECKSUM", "{} {!r} fails the NPI check digit.".format(npi_col, npi), rec, npi_col)

        for amt in ("billed_amount", "outstanding_balance", "denied_amount", "allowed_amount",
                    "paid_amount", "patient_responsibility", "prior_payer_paid"):
            v = rec[amt]
            if not _blank(v) and v < 0:
                severity = ERROR if amt in ("billed_amount", "outstanding_balance") else WARNING
                add(severity, "NEGATIVE_AMOUNT", "'{}' is negative ({:.2f}).".format(amt, v), rec, amt)
        billed, bal, denied = rec["billed_amount"], rec["outstanding_balance"], rec["denied_amount"]
        if not _blank(billed) and not _blank(bal) and bal > billed:
            add(WARNING, "BALANCE_EXCEEDS_BILLED", "outstanding_balance {:.2f} exceeds billed_amount {:.2f}.".format(bal, billed), rec, "outstanding_balance")
        if not _blank(billed) and not _blank(denied) and denied > billed:
            add(WARNING, "DENIED_EXCEEDS_BILLED", "denied_amount {:.2f} exceeds billed_amount {:.2f}.".format(denied, billed), rec, "denied_amount")
        if not _blank(bal) and bal == 0:
            add(INFO, "ZERO_BALANCE", "outstanding_balance is 0; nothing left to recover on this line.", rec, "outstanding_balance")

        dos, sub, den = rec["date_of_service"], rec["claim_submission_date"], rec["denial_date"]
        if not _blank(dos) and not _blank(den) and den < dos:
            add(ERROR, "DATE_ORDER", "denial_date is before date_of_service.", rec, "denial_date")
        if not _blank(dos) and not _blank(sub) and sub < dos:
            add(WARNING, "DATE_ORDER", "claim_submission_date is before date_of_service.", rec, "claim_submission_date")
        if not _blank(sub) and not _blank(den) and den < sub:
            add(WARNING, "DATE_ORDER", "denial_date is before claim_submission_date.", rec, "denial_date")

    # ---- duplicate lines --------------------------------------------------------------
    seen: Dict[Tuple, int] = {}
    for rec in records:
        if _blank(rec["invoice_number"]) or _blank(rec["line_number"]) or _blank(rec["carc"]):
            continue
        key = (rec["invoice_number"], int(rec["line_number"]), rec["cpt_hcpcs"], rec["group_code"], rec["carc"])
        if key in seen:
            add(ERROR, "DUPLICATE_KEY", "Duplicate of row {} (same invoice, line, CPT, group and CARC).".format(seen[key]), rec)
        else:
            seen[key] = int(rec["source_row"])

    # ---- invoice header consistency ---------------------------------------------------
    by_invoice: Dict[str, List[Dict]] = defaultdict(list)
    for rec in records:
        if rec["invoice_number"]:
            by_invoice[rec["invoice_number"]].append(rec)
    for invoice, recs in by_invoice.items():
        if len(recs) < 2:
            continue
        for col in _HEADER_CONFLICT_FIELDS:
            values = {_norm_value(r[col]) for r in recs if not _blank(r[col])}
            if len(values) > 1:
                label = "payer_name" if col == "payer_key" else col
                for r in recs:
                    add(ERROR, "HEADER_CONFLICT",
                        "Invoice {} has conflicting values for '{}' across its lines.".format(invoice, label), r, label)

    # ---- payer rules (information only) ----------------------------------------------
    if payer_rule_keys is not None:
        known = set(payer_rule_keys)
        for payer in sorted({r["payer_key"] for r in records if r["payer_key"]} - known):
            issues.append(Issue(INFO, "PAYER_RULE_MISSING",
                                "No timely-filing limit supplied for payer '{}'. Deadlines will show as Unknown "
                                "unless the file carries timely_filing_deadline.".format(payer), field="payer_name"))
    return issues


def _norm_value(value: object) -> object:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, float):
        return round(value, 2)
    return value


def reject_whole_invoices(issues: List[Issue], df: pd.DataFrame) -> Tuple[Set[int], List[Issue]]:
    """Invoice-atomic rejection: if any line has an error the whole invoice is held back.

    Returns (rejected spreadsheet rows, extra INFO issues for lines rejected only
    because a sibling line had an error).
    """
    error_rows = {i.row for i in issues if i.severity == ERROR and i.row is not None}
    bad_invoices = {i.invoice_number for i in issues if i.severity == ERROR and i.invoice_number}
    rejected = set(error_rows)
    extra: List[Issue] = []
    for rec in df[["source_row", "invoice_number"]].to_dict("records"):
        row = int(rec["source_row"])
        if row not in rejected and rec["invoice_number"] in bad_invoices:
            rejected.add(row)
            extra.append(Issue(INFO, "INVOICE_HELD_BACK",
                               "Line is valid, but another line of invoice {} has an error, so the whole "
                               "invoice was held back to avoid loading a partial invoice.".format(rec["invoice_number"]),
                               row=row, invoice_number=rec["invoice_number"]))
    return rejected, extra
