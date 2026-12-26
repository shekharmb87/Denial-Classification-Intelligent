"""Synthetic denial data with *planted* root causes. No real PHI, no real payers.

Everything here is invented: payers are "Payer Alpha..." etc., payer limits are
placeholders (NOT real payer policy), identifiers are random, and the schema has
no patient fields. `truth` records the scenario planted on each line so later
milestones can assert the rule engine finds (or correctly refuses to find) it.
"""
from __future__ import annotations

import datetime as dt
import random
from typing import Callable, Dict, List, Optional, Tuple

import pandas as pd

from denial_agent.ingestion.schema import COLUMN_NAMES, INVOICE_COLUMNS
from denial_agent.ingestion.validator import npi_checksum_ok

AS_OF = dt.date(2026, 12, 1)

# name, payer_type, timely_filing_days, appeal_days   (PLACEHOLDER limits, not real policy)
SYNTHETIC_PAYERS = [
    ("Payer Alpha", "Commercial", 90, 180),
    ("Payer Beta", "Medicare", 365, 120),
    ("Payer Gamma", "Medicaid", 180, 90),
    ("Payer Delta", "Commercial", 120, 180),
    ("Payer Epsilon", "Other", 90, 60),
]

CPT_PRICES = {
    "99213": 110, "99214": 165, "99203": 140, "93000": 45, "71046": 95, "80053": 40, "85025": 30,
    "36415": 12, "97110": 75, "97140": 70, "20610": 180, "11102": 160, "29881": 2400,
    "70553": 1500, "43239": 950, "45378": 1200,
}


def payer_rules_sample() -> pd.DataFrame:
    return pd.DataFrame(
        [{"payer_name": n, "payer_type": t, "timely_filing_days": tf, "appeal_days": ap,
          "source_note": "SYNTHETIC placeholder - not real payer policy"} for n, t, tf, ap in SYNTHETIC_PAYERS])


def enrollment_sample(claims: pd.DataFrame, drop_every: int = 12) -> pd.DataFrame:
    """A SYNTHETIC enrollment list built from the NPIs in `claims`: every payer/NPI pair seen, except every
    `drop_every`-th one, so a demo shows both enrolled and not-enrolled providers. Not real enrollment data."""
    seen: list = []
    seen_set: set = set()                 # a set for the membership test: a list made this quadratic on big files
    for payer, rendering, billing in claims[["payer_name", "rendering_npi", "billing_npi"]].itertuples(index=False):
        for npi in (rendering, billing):
            if npi and (payer, npi) not in seen_set:
                seen_set.add((payer, npi))
                seen.append((payer, npi))
    kept = [pair for i, pair in enumerate(seen, start=1) if not (drop_every and i % drop_every == 0)]
    return pd.DataFrame([{"payer_name": p, "npi": n, "note": "SYNTHETIC placeholder - not real enrollment data"}
                         for p, n in kept], columns=["payer_name", "npi", "note"])


def _npi(rng: random.Random) -> str:
    base = str(rng.choice([1, 2])) + "".join(str(rng.randint(0, 9)) for _ in range(8))
    for check in range(10):
        candidate = base + str(check)
        if npi_checksum_ok(candidate):
            return candidate
    raise AssertionError("unreachable: a check digit always exists")


# ---- scenarios -----------------------------------------------------------------------------
# Each returns (group, carc, rarc, expectation). They mutate the invoice header `h` in place.
Scenario = Callable[[Dict, random.Random, Tuple], Tuple[str, str, str, str]]


def _auth_missing(h, rng, payer):
    h.update(auth_required_flag="Y", auth_number="")
    return "CO", "197", "", "Authorization required (Y) but no auth number on claim: supports 'authorization not on claim'."


def _auth_on_file(h, rng, payer):
    h.update(auth_required_flag="Y", auth_number="AUTH{}".format(rng.randint(100000, 999999)))
    return "CO", "197", "", "Auth number IS on the claim: contradicts 'authorization missing'; payer-side issue possible."


def _coverage_inactive(h, rng, payer):
    h.update(coverage_active_flag="N", eligibility_verified_flag="N")
    return "CO", "27", "", "Coverage inactive on DOS and eligibility not verified: supports eligibility cause."


def _eligibility_conflict(h, rng, payer):
    h.update(coverage_active_flag="Y", eligibility_verified_flag="Y")
    return "CO", "27", "", "Coverage active and verified: CARC alone does NOT establish cause; evidence conflicts."


def _timely_late(h, rng, payer):
    # Older DOS so that DOS + limit + slack still lands before AS_OF.
    h["date_of_service"] = AS_OF - dt.timedelta(days=payer[2] + 60 + rng.randint(0, 200))
    h["claim_submission_date"] = h["date_of_service"] + dt.timedelta(days=payer[2] + rng.randint(5, 30))
    h["denial_date"] = h["claim_submission_date"] + dt.timedelta(days=rng.randint(14, 30))
    return "CO", "29", "", "Submitted after the payer's (placeholder) filing limit: supports timely-filing cause."


def _timely_within(h, rng, payer):
    submitted = h["date_of_service"] + dt.timedelta(days=max(1, payer[2] - rng.randint(15, 40)))
    h["claim_submission_date"] = min(submitted, AS_OF - dt.timedelta(days=45))
    h["denial_date"] = h["claim_submission_date"] + dt.timedelta(days=rng.randint(14, 30))
    return "CO", "29", "", "Submitted within the filing limit: contradicts timely-filing; possible payer error or proof-of-timely-filing case."


def _modifier_missing(h, rng, payer):
    return "CO", "4", "", "Modifiers blank: supports missing-modifier cause (check the procedure actually needs one)."


def _bundled(h, rng, payer):
    return "CO", "97", "N20", "Bundling denial: needs the other line(s) on the same date to confirm; not in this file."


def _duplicate(h, rng, payer):
    return "CO", "18", "", "Duplicate-claim denial: needs the original claim status; not in this file."


def _med_necessity(h, rng, payer):
    return "CO", "50", "", "Medical necessity: diagnosis data is excluded by design, so evidence is insufficient."


def _cob_blank(h, rng, payer):
    h["prior_payer_paid"] = ""
    return "CO", "22", "", "COB denial with no prior-payer payment on the claim: possible that the primary payer was never billed; cannot be confirmed from this file."


def _cob_prior_paid(h, rng, payer):
    h["prior_payer_paid"] = round(rng.uniform(20, 300), 2)
    return "CO", "22", "", "Prior payer paid: supports COB cause (primary payment should be on the claim)."


def _missing_npi(h, rng, payer):
    h["rendering_npi"] = ""
    return "CO", "16", "N290", "Rendering NPI blank with RARC N290: supports missing-provider-identifier cause."


def _missing_info_other(h, rng, payer):
    return "CO", "16", "MA130", "CARC 16 with all provider data present: cause cannot be narrowed from this file."


def _patient_resp(h, rng, payer):
    return "PR", rng.choice(["1", "2", "3"]), "", "Patient-responsibility adjustment: not an appealable denial."


def _wrong_payer(h, rng, payer):
    return "CO", "109", "", "Claim not covered by this payer: possible wrong payer / COB; payer type is the only evidence."


# name -> (weight, invoice_level, function)
SCENARIOS: Dict[str, Tuple[int, bool, Scenario]] = {
    "AUTH_MISSING": (10, True, _auth_missing),
    "AUTH_ON_FILE": (5, True, _auth_on_file),
    "COVERAGE_INACTIVE": (7, True, _coverage_inactive),
    "ELIGIBILITY_CONFLICT": (4, True, _eligibility_conflict),
    "TIMELY_FILING_LATE": (7, True, _timely_late),
    "TIMELY_FILING_WITHIN_LIMIT": (4, True, _timely_within),
    "MODIFIER_MISSING": (9, False, _modifier_missing),
    "BUNDLED": (7, False, _bundled),
    "DUPLICATE": (6, False, _duplicate),
    "MED_NECESSITY": (8, False, _med_necessity),
    "COB_NO_DATA": (4, True, _cob_blank),
    "COB_PRIOR_PAID": (4, True, _cob_prior_paid),
    "MISSING_NPI": (6, True, _missing_npi),
    "MISSING_INFO_OTHER": (4, True, _missing_info_other),
    "PATIENT_RESPONSIBILITY": (6, False, _patient_resp),
    "WRONG_PAYER": (4, True, _wrong_payer),
}


def generate(n_invoices: int = 300, seed: int = 7) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Return (claims_df, truth_df). claims_df has exactly the schema columns, as strings."""
    rng = random.Random(seed)
    names = list(SCENARIOS)
    weights = [SCENARIOS[n][0] for n in names]
    rows: List[Dict] = []
    truth: List[Dict] = []

    for i in range(n_invoices):
        payer = rng.choice(SYNTHETIC_PAYERS)
        dos = AS_OF - dt.timedelta(days=rng.randint(60, 330))  # keeps every denial date <= AS_OF
        submitted = dos + dt.timedelta(days=rng.randint(2, 20))
        h: Dict = {
            "invoice_number": "INV{}".format(100000 + i),
            "payer_name": payer[0], "payer_type": payer[1],
            "date_of_service": dos, "claim_submission_date": submitted,
            "denial_date": submitted + dt.timedelta(days=rng.randint(14, 40)),
            "claim_frequency_code": "1", "payer_claim_number": "PCN{}".format(rng.randint(10**7, 10**8 - 1)),
            "place_of_service": rng.choice(["11", "22", "21"]),
            "rendering_npi": _npi(rng), "billing_npi": _npi(rng),
            "auth_required_flag": "N", "auth_number": "",
            "eligibility_verified_flag": "Y", "coverage_active_flag": "Y",
            "prior_payer_paid": "", "timely_filing_deadline": "", "appeal_deadline": "",
        }
        scenario = rng.choices(names, weights)[0]
        _, invoice_level, fn = SCENARIOS[scenario]
        group, carc, rarc, expectation = fn(h, rng, payer)

        # Source-system deadlines on ~35% of invoices, consistent with the placeholder limits.
        if rng.random() < 0.35:
            h["timely_filing_deadline"] = h["date_of_service"] + dt.timedelta(days=payer[2])
            h["appeal_deadline"] = h["denial_date"] + dt.timedelta(days=payer[3])

        n_all = rng.randint(1, 4)
        cpts = rng.sample(list(CPT_PRICES), n_all)
        denied_lines = list(range(1, n_all + 1)) if invoice_level else sorted(
            rng.sample(range(1, n_all + 1), rng.randint(1, min(2, n_all))))
        for line_no in denied_lines:
            cpt = cpts[line_no - 1]
            billed = round(CPT_PRICES[cpt] * rng.uniform(0.9, 1.4), 2)
            modifiers = "" if scenario == "MODIFIER_MISSING" else rng.choice(["", "", "25", "59", "GP", "LT"])
            patient_resp = billed if group == "PR" else 0.0
            rows.append(dict(h, line_number=line_no, cpt_hcpcs=cpt, modifiers=modifiers,
                             billed_amount=billed, denied_amount=billed, allowed_amount=0.0, paid_amount=0.0,
                             patient_responsibility=patient_resp, outstanding_balance=billed,
                             group_code=group, carc=carc, rarc=rarc, remark_text="", denial_notes=""))
            truth.append({"invoice_number": h["invoice_number"], "line_number": line_no,
                          "scenario": scenario, "level": "invoice" if invoice_level else "line",
                          "expectation": expectation})

    df = pd.DataFrame(rows)[COLUMN_NAMES]
    return _to_strings(df), pd.DataFrame(truth)


def _to_strings(df: pd.DataFrame) -> pd.DataFrame:
    def fmt(v: object) -> str:
        if isinstance(v, dt.date):
            return v.isoformat()
        if isinstance(v, float):
            return "{:.2f}".format(v)
        return "" if v is None else str(v)
    return df.apply(lambda col: col.map(fmt))


# ---- messy variant --------------------------------------------------------------------------
_MESSY_HEADERS = {
    "invoice_number": "Invoice No", "payer_name": "Payer", "date_of_service": "DOS",
    "denial_date": "Date Denied", "cpt_hcpcs": "CPT Code", "billed_amount": "Billed",
    "outstanding_balance": "Balance", "group_code": "Group", "carc": "Denial Code", "rarc": "RARC Code",
}


def make_messy(clean: pd.DataFrame, seed: int = 11) -> Tuple[pd.DataFrame, List[Dict]]:
    """Corrupt a clean file in known ways. Returns (messy_df, manifest).

    manifest rows: {mutation, expected_code, severity, row, invoice_number}; `row` is the
    spreadsheet row (header = row 1). Whole-file expectations use row=None.
    """
    rng = random.Random(seed)
    df = clean.copy()
    invoices = list(dict.fromkeys(df["invoice_number"]))
    multi = [inv for inv in invoices if (df["invoice_number"] == inv).sum() >= 2]
    rng.shuffle(invoices)
    manifest: List[Dict] = []

    def first_row(inv: str) -> int:
        return int(df.index[df["invoice_number"] == inv][0])

    def record(mutation: str, code: str, severity: str, idx: int) -> None:
        manifest.append({"mutation": mutation, "expected_code": code, "severity": severity,
                         "row": idx + 2, "invoice_number": df.at[idx, "invoice_number"]})

    used: set = set()

    def pick(pool: List[str]) -> str:
        inv = next(x for x in pool if x not in used)
        used.add(inv)
        return inv

    def mutate(mutation: str, code: str, severity: str, apply: Callable[[int], None],
               pool: Optional[List[str]] = None) -> None:
        idx = first_row(pick(pool if pool is not None else invoices))
        apply(idx)
        record(mutation, code, severity, idx)

    def invoice_rows(i: int) -> List[int]:
        return [int(x) for x in df.index[df["invoice_number"] == df.at[i, "invoice_number"]]]

    def setv(col: str, value: str) -> Callable[[int], None]:
        """Set a value; invoice-level columns are set on every line so only the intended problem appears."""
        def _apply(i: int) -> None:
            for r in (invoice_rows(i) if col in INVOICE_COLUMNS else [i]):
                df.at[r, col] = value
        return _apply

    # errors: the invoice must be rejected

    mutate("carc blank", "MISSING_REQUIRED", "error", setv("carc", ""))
    mutate("payer blank", "MISSING_REQUIRED", "error", setv("payer_name", ""))
    mutate("invalid group code", "INVALID_GROUP_CODE", "error", setv("group_code", "ZZ"))
    mutate("unparseable denial date", "INVALID_DATE", "error", setv("denial_date", "not a date"))
    mutate("negative balance", "NEGATIVE_AMOUNT", "error", setv("outstanding_balance", "-50.00"))
    mutate("garbled billed amount", "INVALID_AMOUNT", "error", setv("billed_amount", "12x"))

    def denial_before_dos(i: int) -> None:
        dos = dt.date.fromisoformat(df.at[i, "date_of_service"])
        setv("denial_date", (dos - dt.timedelta(days=5)).isoformat())(i)
    mutate("denial before DOS", "DATE_ORDER", "error", denial_before_dos)

    def conflict(i: int) -> None:
        inv = df.at[i, "invoice_number"]
        second = int(df.index[df["invoice_number"] == inv][1])
        df.at[second, "payer_name"] = "Payer Conflict"
    mutate("payer differs across lines", "HEADER_CONFLICT", "error", conflict, pool=multi)

    dup_inv = pick(invoices)
    dup_idx = first_row(dup_inv)
    df = pd.concat([df, df.loc[[dup_idx]]], ignore_index=True)
    manifest.append({"mutation": "exact duplicate row appended", "expected_code": "DUPLICATE_KEY", "severity": "error",
                     "row": len(df) + 1, "invoice_number": dup_inv})

    # warnings: the row still loads
    mutate("short NPI", "INVALID_NPI", "warning", setv("rendering_npi", "12345"))

    def bad_checksum(i: int) -> None:
        good = _npi(rng)
        setv("billing_npi", good[:-1] + str((int(good[-1]) + 1) % 10))(i)
    mutate("NPI fails check digit", "NPI_CHECKSUM", "warning", bad_checksum)
    mutate("notes contain patient identifiers", "POSSIBLE_PHI_TEXT", "warning",
           setv("denial_notes", "Called patient at 555-123-4567, SSN 123-45-6789"))
    mutate("flag not Y/N", "INVALID_FLAG", "warning", setv("coverage_active_flag", "maybe"))

    def balance_exceeds(i: int) -> None:
        df.at[i, "outstanding_balance"] = "{:.2f}".format(float(df.at[i, "billed_amount"]) * 2)
    mutate("balance above billed", "BALANCE_EXCEEDS_BILLED", "warning", balance_exceeds)
    mutate("CPT format wrong", "INVALID_CPT_FORMAT", "warning", setv("cpt_hcpcs", "ABC"))
    mutate("payer_type outside allowed list", "INVALID_PAYER_TYPE", "warning", setv("payer_type", "Government"))

    # info: group code embedded in CARC (a CO row so no conflict arises)
    co_invoices = [x for x in invoices if x not in used and (df.loc[df["invoice_number"] == x, "group_code"] == "CO").all()]
    idx = first_row(pick(co_invoices))
    df.at[idx, "carc"] = "CO-" + df.at[idx, "carc"]
    manifest.append({"mutation": "group code embedded in carc", "expected_code": "DERIVED_GROUP_CODE", "severity": "info",
                     "row": None, "invoice_number": df.at[idx, "invoice_number"]})

    # whole-file effects: US date and currency formats, alias headers, forbidden columns
    for col in ("date_of_service", "claim_submission_date", "denial_date", "timely_filing_deadline", "appeal_deadline"):
        df[col] = df[col].map(_us_date)
    for col in ("billed_amount", "outstanding_balance", "denied_amount"):
        df[col] = df[col].map(_currency)
    df = df.rename(columns=_MESSY_HEADERS)
    df["Patient Name"] = "Test Patient {}".format("X")
    df["DOB"] = "01/01/1970"
    df["Member ID"] = "M0000000"
    df["ICD10 Primary"] = "Z00.00"
    df["Internal Code"] = "x"
    for col, code in (("Patient Name", "BLOCKED_COLUMN"), ("DOB", "BLOCKED_COLUMN"), ("Member ID", "BLOCKED_COLUMN"),
                      ("ICD10 Primary", "BLOCKED_COLUMN"), ("Internal Code", "UNMAPPED_COLUMN")):
        manifest.append({"mutation": "extra column '{}'".format(col), "expected_code": code,
                         "severity": "warning" if code == "BLOCKED_COLUMN" else "info",
                         "row": None, "invoice_number": None})
    return df, manifest


def _us_date(value: str) -> str:
    try:
        return dt.date.fromisoformat(value).strftime("%m/%d/%Y")
    except ValueError:
        return value


def _currency(value: str) -> str:
    try:
        return "${:,.2f}".format(float(value))
    except ValueError:
        return value
