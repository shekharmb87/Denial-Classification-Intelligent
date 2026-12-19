"""The synthetic data is itself a test asset: check it, then check the pipeline against it."""
from __future__ import annotations

import datetime as dt

import pandas as pd

from denial_agent import synthetic
from denial_agent.ingestion import service
from denial_agent.ingestion.schema import COLUMN_NAMES
from denial_agent.ingestion.validator import npi_checksum_ok

from conftest import csv_bytes

PAYER_RULES = {n: (tf, ap) for n, _t, tf, ap in synthetic.SYNTHETIC_PAYERS}


def test_generation_is_deterministic():
    a, _ = synthetic.generate(40, 3)
    b, _ = synthetic.generate(40, 3)
    c, _ = synthetic.generate(40, 4)
    assert a.equals(b) and not a.equals(c)


def test_generated_schema_and_grain(synthetic_clean):
    clean, truth = synthetic_clean
    assert list(clean.columns) == COLUMN_NAMES
    assert clean["invoice_number"].nunique() == 300
    assert clean.groupby("invoice_number").size().max() > 1, "need multi-line invoices"
    key = ["invoice_number", "line_number", "cpt_hcpcs", "group_code", "carc"]
    assert not clean.duplicated(key).any()
    assert len(truth) == len(clean)


def test_every_scenario_is_planted(synthetic_clean):
    _clean, truth = synthetic_clean
    assert set(truth["scenario"]) == set(synthetic.SCENARIOS)


def test_no_patient_columns_exist(synthetic_clean):
    clean, _ = synthetic_clean
    joined = " ".join(clean.columns).lower()
    for token in ("patient_name", "dob", "member", "ssn", "icd", "diagnos"):
        assert token not in joined


def test_dates_are_plausible(synthetic_clean):
    clean, _ = synthetic_clean
    dos = pd.to_datetime(clean["date_of_service"])
    sub = pd.to_datetime(clean["claim_submission_date"])
    den = pd.to_datetime(clean["denial_date"])
    assert (dos <= sub).all() and (sub <= den).all()
    assert (den <= pd.Timestamp(synthetic.AS_OF)).all()


def test_npis_are_valid(synthetic_clean):
    clean, _ = synthetic_clean
    for col in ("rendering_npi", "billing_npi"):
        vals = clean[col][clean[col] != ""]
        assert vals.map(npi_checksum_ok).all()


def test_timely_filing_scenarios_match_the_payer_limit(synthetic_clean):
    clean, truth = synthetic_clean
    merged = clean.merge(truth.astype({"line_number": str}), on=["invoice_number", "line_number"])
    for scenario, late in (("TIMELY_FILING_LATE", True), ("TIMELY_FILING_WITHIN_LIMIT", False)):
        sub = merged[merged["scenario"] == scenario]
        assert len(sub)
        days = (pd.to_datetime(sub["claim_submission_date"]) - pd.to_datetime(sub["date_of_service"])).dt.days
        limit = sub["payer_name"].map(lambda n: PAYER_RULES[n][0])
        assert ((days > limit) == late).all()


def test_scenario_evidence_fields_are_planted_as_documented(synthetic_clean):
    clean, truth = synthetic_clean
    m = clean.merge(truth.astype({"line_number": str}), on=["invoice_number", "line_number"])
    miss = m[m["scenario"] == "AUTH_MISSING"]
    assert (miss["auth_required_flag"] == "Y").all() and (miss["auth_number"] == "").all()
    assert (m[m["scenario"] == "AUTH_ON_FILE"]["auth_number"] != "").all()
    assert (m[m["scenario"] == "MODIFIER_MISSING"]["modifiers"] == "").all()
    assert (m[m["scenario"] == "MISSING_NPI"]["rendering_npi"] == "").all()
    assert (m[m["scenario"] == "COVERAGE_INACTIVE"]["coverage_active_flag"] == "N").all()
    assert (m[m["scenario"] == "PATIENT_RESPONSIBILITY"]["group_code"] == "PR").all()
    assert (m[m["scenario"] == "COB_PRIOR_PAID"]["prior_payer_paid"] != "").all()
    assert (m[m["scenario"] == "COB_NO_DATA"]["prior_payer_paid"] == "").all()


# ---- the pipeline against the generated files ---------------------------------------------------
def test_clean_file_loads_with_zero_issues(synthetic_clean):
    clean, _ = synthetic_clean
    p = service.prepare_batch("clean.csv", csv_bytes(clean),
                              payer_rule_keys=[n.upper() for n in PAYER_RULES])
    assert p.issues == []
    assert len(p.valid_df) == len(clean) and p.invoices_loaded == 300
    assert p.valid_df["outstanding_balance"].sum() == round(clean["outstanding_balance"].astype(float).sum(), 2) or \
        abs(p.valid_df["outstanding_balance"].sum() - clean["outstanding_balance"].astype(float).sum()) < 0.01


def test_every_planted_messy_problem_is_detected(synthetic_messy):
    messy, manifest = synthetic_messy
    p = service.prepare_batch("messy.csv", csv_bytes(messy))
    found = {(i.code, i.invoice_number) for i in p.issues}
    found_codes = {i.code for i in p.issues}
    for m in manifest:
        if m["row"] is None:
            assert m["expected_code"] in found_codes, m
        else:
            assert (m["expected_code"], m["invoice_number"]) in found, m


def test_errors_hold_back_whole_invoices_but_warnings_do_not(synthetic_messy):
    messy, manifest = synthetic_messy
    p = service.prepare_batch("messy.csv", csv_bytes(messy))
    loaded = set(p.valid_df["invoice_number"])
    for m in manifest:
        if m["invoice_number"] is None or m["row"] is None:
            continue
        if m["severity"] == "error":
            assert m["invoice_number"] not in loaded, m
        else:
            assert m["invoice_number"] in loaded, m


def test_messy_file_leaks_no_patient_data(synthetic_messy):
    messy, _ = synthetic_messy
    p = service.prepare_batch("messy.csv", csv_bytes(messy))
    everything = pd.concat([p.valid_df.astype(str), p.rejected_df.astype(str)]).to_string()
    for needle in ("Test Patient", "01/01/1970", "M0000000", "Z00.00", "555-123-4567", "123-45-6789"):
        assert needle not in everything, needle
    assert {h for h, _ in p.dropped} >= {"Patient Name", "DOB", "Member ID", "ICD10 Primary"}


def test_messy_valid_rows_have_clean_types(synthetic_messy):
    messy, _ = synthetic_messy
    p = service.prepare_batch("messy.csv", csv_bytes(messy))
    assert pd.api.types.is_datetime64_any_dtype(p.valid_df["denial_date"])
    assert pd.api.types.is_float_dtype(p.valid_df["billed_amount"])
    assert p.valid_df["carc"].str.match(r"^\d{1,3}$").all()
    assert len(p.valid_df) + len(p.rejected_df) == p.source_rows
