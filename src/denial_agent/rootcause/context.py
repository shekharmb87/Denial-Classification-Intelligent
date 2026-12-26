"""Turn a batch's joined line/invoice/classification frame into per-line evidence contexts.

Every fact a rule can look at is declared in FIELD_SPECS. For each line each fact has a value and a
*state*:

    present   there is a value
    absent    the field is blank here while the same column HAS values elsewhere in the batch, and a blank
              is meaningful for that field (no auth number, no modifier, no prior-payer payment, no NPI)
    unknown   we cannot tell: the field is blank and a blank is not meaningful (e.g. a Y/N flag), the whole
              column is empty in this file, a derived value lacks its inputs, or the data is excluded by policy

`unknown` is never treated as "no" - it becomes missing information in the result.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from denial_agent.ingestion.validator import npi_checksum_ok
from denial_agent.rootcause.model import ABSENT, PRESENT, UNKNOWN

# key -> (label, value kind). Kinds: text, flag (Y/N), number, bool, date, list.
FIELD_SPECS: Dict[str, Tuple[str, str]] = {
    "carc": ("CARC", "text"),
    "rarc": ("RARC", "text"),
    "group_code": ("Adjustment group code", "text"),
    "category_group": ("Category group", "text"),
    "category": ("Denial category", "text"),
    "payer_type": ("Payer type", "text"),
    "place_of_service": ("Place of service", "text"),
    "claim_frequency_code": ("Claim frequency code", "text"),
    "cpt_hcpcs": ("CPT/HCPCS", "text"),
    "outstanding_balance": ("Outstanding balance", "number"),
    "auth_required_flag": ("Authorization required flag", "flag"),
    "auth_number": ("Authorization number", "text"),
    "eligibility_verified_flag": ("Eligibility verified flag", "flag"),
    "coverage_active_flag": ("Coverage active flag", "flag"),
    "prior_payer_paid": ("Prior payer paid amount", "number"),
    "modifiers": ("Modifiers", "text"),
    "rendering_npi": ("Rendering NPI", "text"),
    "billing_npi": ("Billing NPI", "text"),
    "diagnosis_codes": ("Diagnosis codes", "text"),
    "payer_claim_number": ("Payer claim number", "text"),
    # derived
    "days_dos_to_submission": ("Days from service to submission", "number"),
    "days_submission_to_denial": ("Days from submission to denial", "number"),
    "filing_deadline": ("Timely-filing deadline", "date"),
    "filing_limit_days": ("Timely-filing limit (days)", "number"),
    "filing_limit_source": ("Source of the filing limit", "text"),
    "submitted_after_limit": ("Submitted after the filing deadline", "bool"),
    "appeal_deadline": ("Appeal deadline", "date"),
    "appeal_days_remaining": ("Days left to appeal", "number"),
    "rendering_npi_valid": ("Rendering NPI is well-formed", "bool"),
    "billing_npi_valid": ("Billing NPI is well-formed", "bool"),
    "rendering_npi_enrolled": ("Rendering NPI is on the payer's enrollment list", "bool"),
    "billing_npi_enrolled": ("Billing NPI is on the payer's enrollment list", "bool"),
    "duplicate_claim_number_matches": ("Other invoices in this file with the same payer claim number", "number"),
    "other_denied_cpts": ("Other denied lines on this invoice", "list"),
    "possible_duplicate_count": ("Other invoices in this file with the same payer, service date and CPT", "number"),
}

# Fields where a blank value *means something* once the column has values elsewhere in the file.
ABSENCE_MEANINGFUL = ("auth_number", "prior_payer_paid", "modifiers", "rendering_npi", "billing_npi")
# Never shown in evidence text (shown as "present").
MASKED = ("auth_number", "payer_claim_number")
# Excluded from the product by policy (no patient-related data), so always unknown.
EXCLUDED = {"diagnosis_codes": "Diagnosis codes are excluded from this tool by policy (no patient-related data)"}

_NPI = re.compile(r"^\d{10}$")


@dataclass
class LineContext:
    line_id: int
    invoice_number: str
    status: str                                 # classification status: mapped | unmapped | ambiguous
    is_denial: str                              # Y | N | ""
    carc: str
    rarc: str
    category_group: str
    category: str
    suggested_action: str
    needs_rarc_rule: bool
    values: Dict[str, Any] = field(default_factory=dict)
    states: Dict[str, str] = field(default_factory=dict)
    why_unknown: Dict[str, str] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    def state(self, key: str) -> str:
        return self.states.get(key, UNKNOWN)

    def value(self, key: str) -> Any:
        return self.values.get(key)


def _blank(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, str):
        return v.strip() == ""
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def _date(v: Any) -> Optional[dt.date]:
    if _blank(v):
        return None
    if isinstance(v, pd.Timestamp):
        return v.date()
    if isinstance(v, dt.datetime):
        return v.date()
    return v if isinstance(v, dt.date) else None


def _text(v: Any) -> str:
    return "" if _blank(v) else str(v).strip()


def _num(v: Any) -> Optional[float]:
    return None if _blank(v) else float(v)


def populated_columns(df: pd.DataFrame) -> Dict[str, bool]:
    """For each absence-meaningful field: does any line in the batch have a value?"""
    return {k: bool(k in df.columns and any(not _blank(v) for v in df[k])) for k in ABSENCE_MEANINGFUL}


def build_contexts(df: pd.DataFrame, payer_rules: Dict[str, Dict[str, Any]], as_of: dt.date,
                   enrollment: Optional[Dict[str, set]] = None) -> List[LineContext]:
    """One LineContext per row of `df`.

    `df` needs the invoice header columns, the line columns and the classification columns (see
    service.analysis_frame). `payer_rules` maps payer_key -> {"timely_filing_days", "appeal_days"}.
    `enrollment` maps payer_key -> set of NPIs the user says are enrolled with that payer. A payer with no entry has
    no list, so a provider's absence from it is *unknown*, never "not enrolled".
    """
    enrollment = enrollment or {}
    populated = populated_columns(df)

    # other denied lines per invoice, and other invoices sharing payer + DOS + CPT (patient is NOT known)
    invoice_cpts: Dict[Any, List[Tuple[Any, str]]] = {}
    for rec in df[["invoice_id", "line_id", "cpt_hcpcs"]].itertuples(index=False):
        invoice_cpts.setdefault(rec.invoice_id, []).append((rec.line_id, _text(rec.cpt_hcpcs)))
    same_service: Dict[Tuple[str, Optional[dt.date], str], set] = {}
    for rec in df[["invoice_id", "payer_key", "date_of_service", "cpt_hcpcs"]].itertuples(index=False):
        same_service.setdefault((_text(rec.payer_key), _date(rec.date_of_service), _text(rec.cpt_hcpcs)),
                                set()).add(rec.invoice_id)

    claim_numbers: Dict[Tuple[str, str], set] = {}
    if "payer_claim_number" in df.columns:
        for rec in df[["invoice_id", "payer_key", "payer_claim_number"]].itertuples(index=False):
            if _text(rec.payer_claim_number):
                claim_numbers.setdefault((_text(rec.payer_key), _text(rec.payer_claim_number)), set()).add(rec.invoice_id)

    out: List[LineContext] = []
    for row in df.to_dict("records"):
        ctx = LineContext(
            line_id=int(row["line_id"]), invoice_number=_text(row.get("invoice_number")),
            status=_text(row.get("status")), is_denial=_text(row.get("is_denial")),
            carc=_text(row.get("carc")), rarc=_text(row.get("rarc")),
            category_group=_text(row.get("category_group")), category=_text(row.get("category")),
            suggested_action=_text(row.get("suggested_action")),
            needs_rarc_rule=bool(row.get("needs_rarc_rule")))
        _fill(ctx, row, populated, payer_rules, as_of, invoice_cpts, same_service, claim_numbers, enrollment)
        out.append(ctx)
    return out


def _set(ctx: LineContext, key: str, value: Any, state: str, why: str = "") -> None:
    ctx.values[key] = value
    ctx.states[key] = state
    if state == UNKNOWN and why:
        ctx.why_unknown[key] = why


def _fill(ctx: LineContext, row: Dict[str, Any], populated: Dict[str, bool], payer_rules: Dict[str, Dict[str, Any]],
          as_of: dt.date, invoice_cpts: Dict[Any, List[Tuple[Any, str]]],
          same_service: Dict[Tuple[str, Optional[dt.date], str], set], claim_numbers: Dict[Tuple[str, str], set],
          enrollment: Dict[str, set]) -> None:
    # --- plain fields -------------------------------------------------------------------------
    for key in ("carc", "rarc", "group_code", "category_group", "category", "payer_type", "place_of_service",
                "claim_frequency_code", "cpt_hcpcs", "auth_required_flag", "eligibility_verified_flag",
                "coverage_active_flag"):
        v = _text(row.get(key))
        if v:
            _set(ctx, key, v, PRESENT)
        else:
            _set(ctx, key, None, UNKNOWN, "{} is blank for this line".format(FIELD_SPECS[key][0]))
    _set(ctx, "outstanding_balance", _num(row.get("outstanding_balance")), PRESENT)

    # --- absence-meaningful fields --------------------------------------------------------------
    for key in ABSENCE_MEANINGFUL:
        raw = row.get(key)
        if not _blank(raw):
            _set(ctx, key, raw if key == "prior_payer_paid" else _text(raw), PRESENT)
        elif populated.get(key):
            _set(ctx, key, None, ABSENT)
        else:
            _set(ctx, key, None, UNKNOWN,
                 "{} is empty for every line in this file, so a blank cannot be read as 'none'".format(
                     FIELD_SPECS[key][0]))

    # --- excluded by policy ---------------------------------------------------------------------
    for key, why in EXCLUDED.items():
        _set(ctx, key, None, UNKNOWN, why)

    # --- dates and intervals --------------------------------------------------------------------
    dos, sub, den = _date(row.get("date_of_service")), _date(row.get("claim_submission_date")), _date(row.get("denial_date"))
    d_sub = (sub - dos).days if dos and sub else None
    _set(ctx, "days_dos_to_submission", d_sub, PRESENT if d_sub is not None else UNKNOWN,
         "Claim submission date or date of service is missing")
    d_den = (den - sub).days if den and sub else None
    _set(ctx, "days_submission_to_denial", d_den, PRESENT if d_den is not None else UNKNOWN,
         "Claim submission date or denial date is missing")

    rule = payer_rules.get(_text(row.get("payer_key")), {})
    rule_tf = rule.get("timely_filing_days")
    rule_appeal = rule.get("appeal_days")

    file_deadline = _date(row.get("timely_filing_deadline"))
    rule_deadline = dos + dt.timedelta(days=int(rule_tf)) if dos and rule_tf else None
    if file_deadline and dos:
        deadline, limit, source = file_deadline, (file_deadline - dos).days, "deadline supplied in the claim file"
    elif rule_deadline:
        deadline, limit, source = rule_deadline, int(rule_tf), "payer rule table"
    else:
        deadline, limit, source = None, None, ""
    no_limit = "No filing deadline in the file and no timely-filing limit set for this payer (Admin > Payer rules)"
    _set(ctx, "filing_deadline", deadline, PRESENT if deadline else UNKNOWN, no_limit)
    _set(ctx, "filing_limit_days", limit, PRESENT if limit is not None else UNKNOWN, no_limit)
    _set(ctx, "filing_limit_source", source or None, PRESENT if source else UNKNOWN, no_limit)
    late = (sub > deadline) if deadline and sub else None
    _set(ctx, "submitted_after_limit", late, PRESENT if late is not None else UNKNOWN,
         no_limit if not deadline else "Claim submission date is missing")
    if file_deadline and rule_deadline and file_deadline != rule_deadline:
        ctx.warnings.append(
            "The timely-filing deadline in the file ({}) differs from the payer rule table ({}); the file's value was used."
            .format(file_deadline.isoformat(), rule_deadline.isoformat()))

    file_appeal = _date(row.get("appeal_deadline"))
    appeal = file_appeal or (den + dt.timedelta(days=int(rule_appeal)) if den and rule_appeal else None)
    _set(ctx, "appeal_deadline", appeal, PRESENT if appeal else UNKNOWN,
         "No appeal deadline in the file and no appeal window set for this payer (Admin > Payer rules)")
    remaining = (appeal - as_of).days if appeal else None
    _set(ctx, "appeal_days_remaining", remaining, PRESENT if remaining is not None else UNKNOWN,
         "No appeal deadline available")
    if ctx.is_denial != "N" and ctx.status == "mapped":
        if remaining is None:
            ctx.warnings.append("No appeal deadline is known for this line; confirm it before relying on any appeal.")
        elif remaining < 0:
            ctx.warnings.append("The appeal deadline ({}) appears to have passed as of {}. Confirm before any appeal work."
                                .format(appeal.isoformat(), as_of.isoformat()))

    # --- provider identifier format ---------------------------------------------------------------
    for key in ("rendering_npi", "billing_npi"):
        npi = ctx.value(key)
        if npi:
            _set(ctx, key + "_valid", bool(_NPI.match(npi) and npi_checksum_ok(npi)), PRESENT)
        else:
            _set(ctx, key + "_valid", None, UNKNOWN, "{} is not on the line".format(FIELD_SPECS[key][0]))

    # --- enrollment (only meaningful when the user supplied a list for this payer) ------------------
    listed = enrollment.get(_text(row.get("payer_key")))
    for key in ("rendering_npi", "billing_npi"):
        npi = ctx.value(key)
        if not npi:
            _set(ctx, key + "_enrolled", None, UNKNOWN, "{} is not on the line".format(FIELD_SPECS[key][0]))
        elif listed is None:
            _set(ctx, key + "_enrolled", None, UNKNOWN,
                 "No provider enrollment list has been loaded for this payer (Admin > Provider enrollment)")
        else:
            _set(ctx, key + "_enrolled", npi in listed, PRESENT)

    # --- payer claim number ---------------------------------------------------------------------
    number = _text(row.get("payer_claim_number"))
    if number:
        _set(ctx, "payer_claim_number", number, PRESENT)
        twins = claim_numbers.get((_text(row.get("payer_key")), number), set()) - {row.get("invoice_id")}
        _set(ctx, "duplicate_claim_number_matches", len(twins), PRESENT)
    else:
        why = "No payer claim number on this line"
        _set(ctx, "payer_claim_number", None, UNKNOWN, why)
        _set(ctx, "duplicate_claim_number_matches", None, UNKNOWN, why)

    # --- other lines ----------------------------------------------------------------------------
    others = sorted({c for lid, c in invoice_cpts.get(row.get("invoice_id"), []) if lid != ctx.line_id and c})
    _set(ctx, "other_denied_cpts", others, PRESENT)
    dup_key = (_text(row.get("payer_key")), dos, _text(row.get("cpt_hcpcs")))
    dups = len(same_service.get(dup_key, set()) - {row.get("invoice_id")})
    _set(ctx, "possible_duplicate_count", dups, PRESENT)

    if ctx.needs_rarc_rule:
        ctx.warnings.append("This generic CARC carries a RARC that has no rule in the mapping, so its category may be "
                            "broader than the real reason. Add a CARC+RARC row to the mapping.")
