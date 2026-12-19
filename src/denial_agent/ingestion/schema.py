"""Input schema: the single source of truth for accepted columns.

Grain: one row per invoice line (invoice + CPT/HCPCS) per denial adjustment.
Only columns listed here are ever stored. Everything else is dropped on upload,
and columns that look like patient identifiers are dropped *and reported*.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Tuple

REQUIRED = "required"
RECOMMENDED = "recommended"
OPTIONAL = "optional"

INVOICE = "invoice"
LINE = "line"

GROUP_CODES = ("CO", "PR", "OA", "PI", "CR")
# Standard X12 claim-adjustment group code meanings (also stated in the mapping workbook's Read Me).
GROUP_CODE_LABELS = {
    "CO": "Contractual Obligation", "PR": "Patient Responsibility", "OA": "Other Adjustment",
    "PI": "Payer Initiated Reduction", "CR": "Correction / Reversal",
}
PAYER_TYPES = ("Commercial", "Medicare", "Medicaid", "Other")


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    level: str          # INVOICE or LINE
    kind: str           # text | id | date | amount | flag | int | code | codelist | npi | free_text
    tier: str           # REQUIRED | RECOMMENDED | OPTIONAL
    description: str
    aliases: Tuple[str, ...] = ()
    impact: str = ""    # what the analysis can't do when this is missing


COLUMNS: List[ColumnSpec] = [
    # ---- invoice-level (repeated on each line of the invoice) ----
    ColumnSpec("invoice_number", INVOICE, "id", REQUIRED, "Invoice / claim number",
               ("invoice", "invoice_no", "invoice_num", "invoice_id", "claim_id",
                "claim_number", "claim_no", "claim_num")),
    ColumnSpec("payer_name", INVOICE, "text", REQUIRED, "Payer name",
               ("payer", "insurance", "insurance_company", "carrier", "primary_payer")),
    ColumnSpec("payer_type", INVOICE, "text", RECOMMENDED,
               "Commercial / Medicare / Medicaid / Other",
               ("payer_class", "financial_class", "insurance_type", "payer_category"),
               "Payer-type-specific checks (e.g. wrong-payer, coverage) are limited."),
    ColumnSpec("date_of_service", INVOICE, "date", REQUIRED, "Date of service",
               ("dos", "service_date", "from_dos", "dos_from")),
    ColumnSpec("claim_submission_date", INVOICE, "date", RECOMMENDED, "Date claim was submitted",
               ("submission_date", "submit_date", "claim_submitted_date", "date_submitted", "billed_date"),
               "Timely-filing evidence cannot be computed."),
    ColumnSpec("denial_date", INVOICE, "date", REQUIRED, "Date of denial",
               ("date_denied", "denied_date", "denial_received_date")),
    ColumnSpec("claim_frequency_code", INVOICE, "code", OPTIONAL, "Claim frequency (1 original, 7 replacement, 8 void)",
               ("frequency_code", "claim_frequency", "bill_frequency"),
               "Cannot tell original claims from corrected claims."),
    ColumnSpec("payer_claim_number", INVOICE, "id", OPTIONAL, "Payer claim control number (ICN/DCN)",
               ("payer_claim_no", "payer_icn", "icn", "claim_control_number", "payer_control_number", "dcn"),
               "Appeal drafts will lack the payer reference number."),
    ColumnSpec("place_of_service", INVOICE, "code", OPTIONAL, "Place of service (2 digits)",
               ("pos", "place_of_service_code")),
    ColumnSpec("rendering_npi", INVOICE, "npi", OPTIONAL, "Rendering provider NPI",
               ("rendering_provider_npi",),
               "Provider-identifier root causes (e.g. CO-16 missing NPI) cannot be supported."),
    ColumnSpec("billing_npi", INVOICE, "npi", OPTIONAL, "Billing provider NPI",
               ("billing_provider_npi",),
               "Provider-identifier root causes cannot be supported."),
    ColumnSpec("auth_required_flag", INVOICE, "flag", OPTIONAL, "Was prior authorization required (Y/N)",
               ("auth_required", "authorization_required", "prior_auth_required", "pa_required"),
               "Authorization root causes (CO-197) cannot be supported or ruled out."),
    ColumnSpec("auth_number", INVOICE, "id", OPTIONAL, "Authorization number on the claim",
               ("authorization_number", "auth_no", "prior_auth_number", "pa_number"),
               "Authorization root causes (CO-197) cannot be supported or ruled out."),
    ColumnSpec("eligibility_verified_flag", INVOICE, "flag", OPTIONAL, "Eligibility verified before service (Y/N)",
               ("eligibility_verified", "elig_verified"),
               "Eligibility root causes cannot be supported."),
    ColumnSpec("coverage_active_flag", INVOICE, "flag", OPTIONAL, "Coverage active on DOS (Y/N)",
               ("coverage_active", "active_coverage", "eligibility_active", "coverage_active_on_dos"),
               "Eligibility root causes cannot be supported."),
    ColumnSpec("prior_payer_paid", INVOICE, "amount", OPTIONAL, "Amount paid by a prior/primary payer",
               ("primary_paid", "primary_payer_paid", "other_payer_paid"),
               "Coordination-of-benefits root causes cannot be supported."),
    ColumnSpec("timely_filing_deadline", INVOICE, "date", OPTIONAL, "Timely-filing deadline from source system",
               ("filing_deadline", "tf_deadline"),
               "Deadline falls back to your payer_rules limit; otherwise Unknown."),
    ColumnSpec("appeal_deadline", INVOICE, "date", OPTIONAL, "Appeal deadline from source system",
               ("appeal_due_date", "appeal_by"),
               "Appeal urgency falls back to your payer_rules limit; otherwise Unknown."),
    # ---- line-level ----
    ColumnSpec("line_number", LINE, "int", RECOMMENDED, "Line number within the invoice (derived from row order if the column is absent)",
               ("line", "line_no", "line_num", "service_line", "line_item")),
    ColumnSpec("cpt_hcpcs", LINE, "code", REQUIRED, "CPT / HCPCS procedure code",
               ("cpt", "cpt_code", "hcpcs", "hcpcs_code", "procedure_code", "proc_code", "cpt_hcpcs_code")),
    ColumnSpec("modifiers", LINE, "codelist", RECOMMENDED, "Procedure modifiers (separated by ; , or space)",
               ("modifier", "mod", "mods"),
               "Modifier-related root causes (e.g. CO-4) cannot be supported."),
    ColumnSpec("billed_amount", LINE, "amount", REQUIRED, "Billed charge for the line",
               ("billed", "charge", "charges", "charge_amount", "billed_charge")),
    ColumnSpec("denied_amount", LINE, "amount", RECOMMENDED, "Amount denied on the line",
               ("denied", "denial_amount", "amount_denied")),
    ColumnSpec("allowed_amount", LINE, "amount", OPTIONAL, "Allowed amount", ("allowed",)),
    ColumnSpec("paid_amount", LINE, "amount", OPTIONAL, "Paid amount",
               ("paid", "payment", "payment_amount", "amount_paid")),
    ColumnSpec("patient_responsibility", LINE, "amount", OPTIONAL, "Patient responsibility amount (financial only)",
               ("patient_resp", "pt_resp", "pr_amount", "patient_balance")),
    ColumnSpec("outstanding_balance", LINE, "amount", REQUIRED, "Outstanding balance for the line",
               ("balance", "ar_balance", "open_balance", "outstanding", "remaining_balance", "balance_due")),
    ColumnSpec("group_code", LINE, "code", REQUIRED, "Claim adjustment group code (CO/PR/OA/PI/CR)",
               ("group", "adjustment_group", "adj_group", "claim_adjustment_group_code", "cas_group")),
    ColumnSpec("carc", LINE, "code", REQUIRED, "Claim Adjustment Reason Code",
               ("carc_code", "denial_code", "reason_code", "adjustment_reason_code",
                "denial_reason_code", "adj_reason_code")),
    ColumnSpec("rarc", LINE, "codelist", RECOMMENDED, "Remittance Advice Remark Code(s), ';'-separated",
               ("rarc_code", "remark_code", "remark_codes", "remittance_advice_remark_code"),
               "Root-cause rules that depend on RARC detail cannot narrow the cause."),
    ColumnSpec("remark_text", LINE, "free_text", OPTIONAL, "Payer remark text",
               ("remark_description", "denial_description", "reason_description")),
    ColumnSpec("denial_notes", LINE, "free_text", OPTIONAL, "Free-text follow-up notes (no patient information)",
               ("notes", "comments", "note", "follow_up_notes")),
]

COLUMN_BY_NAME: Dict[str, ColumnSpec] = {c.name: c for c in COLUMNS}
COLUMN_NAMES: List[str] = [c.name for c in COLUMNS]
INVOICE_COLUMNS: List[str] = [c.name for c in COLUMNS if c.level == INVOICE]
LINE_COLUMNS: List[str] = [c.name for c in COLUMNS if c.level == LINE]
REQUIRED_COLUMNS: List[str] = [c.name for c in COLUMNS if c.tier == REQUIRED]


def normalize_header(header: object) -> str:
    return re.sub(r"[^0-9a-z]+", "_", str(header).strip().lower()).strip("_")


def _build_alias_map() -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for col in COLUMNS:
        mapping[col.name] = col.name
        for alias in col.aliases:
            mapping.setdefault(normalize_header(alias), col.name)
    return mapping


ALIAS_MAP: Dict[str, str] = _build_alias_map()

# Columns that are never stored. Checked only for headers that did not map to
# a schema column, so e.g. `patient_responsibility` (a financial amount) is fine.
BLOCKED_HEADER_PATTERNS: List[Tuple["re.Pattern[str]", str]] = [
    (re.compile(r"(^|_)(patient|pt)(_|$)"), "patient-related column"),
    (re.compile(r"(^|_)(member|subscriber|insured|beneficiary|guarantor)(_|$)"), "member/subscriber identifier"),
    (re.compile(r"(^|_)(mrn|ssn|dob)(_|$)|medical_record|social_security|birth"), "patient identifier"),
    (re.compile(r"(first|last|middle|full)_?name|^name$"), "person name"),
    (re.compile(r"address|street|(^|_)(city|zip|postal|phone|fax|email)(_|$)"), "contact information"),
    (re.compile(r"diagnos|(^|_)icd|(^|_)dx\d*(_|$)"), "diagnosis codes are excluded by policy"),
]
