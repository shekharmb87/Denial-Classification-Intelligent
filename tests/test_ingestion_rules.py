"""Row-level and invoice-level validation rules, one behaviour per test."""
from __future__ import annotations

import io

import pandas as pd
import pytest

from denial_agent.ingestion import loader, service
from denial_agent.ingestion.validator import npi_checksum_ok

from conftest import base_row, codes, csv_bytes, prepare


# ---- header mapping and the patient-information policy ----------------------------------------
def test_alias_headers_are_mapped():
    raw = pd.DataFrame([{"Invoice No": "A1", "Payer": "Payer Alpha", "DOS": "03/01/2026", "Date Denied": "04/05/2026",
                         "CPT Code": "99213", "Billed": "$1,234.50", "Balance": "$1,234.50",
                         "Group": "CO", "Denial Code": "50"}])
    p = service.prepare_batch("t.csv", csv_bytes(raw))
    assert not p.counts["error"], p.issues
    assert p.mapped["Denial Code"] == "carc"
    rec = p.valid_df.iloc[0]
    assert rec["billed_amount"] == 1234.50
    assert rec["date_of_service"] == pd.Timestamp("2026-03-01")


@pytest.mark.parametrize("header", ["Patient Name", "patient_account", "DOB", "Member ID", "Subscriber ID", "SSN",
                                    "MRN", "Phone", "Street Address", "ICD-10", "Diagnosis Code", "dx1"])
def test_patient_like_columns_are_dropped_and_reported(header):
    row = base_row()
    row[header] = "SENSITIVE-VALUE"
    p = prepare([row])
    assert header in [h for h, _ in p.dropped]
    assert "BLOCKED_COLUMN" in codes(p, "warning")
    # the value must not be present anywhere that could be stored or exported
    stored = pd.concat([p.valid_df.astype(str), p.rejected_df.astype(str)]).to_string()
    assert "SENSITIVE-VALUE" not in stored


def test_patient_responsibility_is_a_financial_column_not_blocked():
    p = prepare([base_row(patient_responsibility="25.00")])
    assert "BLOCKED_COLUMN" not in codes(p)
    assert p.valid_df.iloc[0]["patient_responsibility"] == 25.0


def test_unknown_columns_are_ignored_not_stored():
    p = prepare([base_row(internal_flag="x")])
    assert "UNMAPPED_COLUMN" in codes(p, "info")
    assert "internal_flag" not in p.valid_df.columns


# ---- required values and formats -------------------------------------------------------------
@pytest.mark.parametrize("field", ["invoice_number", "payer_name", "date_of_service", "denial_date", "cpt_hcpcs",
                                   "billed_amount", "outstanding_balance", "group_code", "carc"])
def test_missing_required_value_is_an_error(field):
    p = prepare([base_row(**{field: ""})])
    assert "MISSING_REQUIRED" in codes(p, "error")
    assert p.valid_df.empty


@pytest.mark.parametrize("overrides, code, severity", [
    ({"group_code": "ZZ"}, "INVALID_GROUP_CODE", "error"),
    ({"carc": "9999"}, "INVALID_CARC_FORMAT", "error"),
    ({"denial_date": "garbage"}, "INVALID_DATE", "error"),
    ({"billed_amount": "12x"}, "INVALID_AMOUNT", "error"),
    ({"outstanding_balance": "-5"}, "NEGATIVE_AMOUNT", "error"),
    ({"outstanding_balance": "(5.00)"}, "NEGATIVE_AMOUNT", "error"),
    ({"line_number": "0"}, "INVALID_LINE_NUMBER", "error"),
    ({"line_number": "1.5"}, "INVALID_LINE_NUMBER", "error"),
    ({"denial_date": "2026-02-01"}, "DATE_ORDER", "error"),  # before DOS 2026-03-01
    ({"cpt_hcpcs": "ABC"}, "INVALID_CPT_FORMAT", "warning"),
    ({"modifiers": "X"}, "INVALID_MODIFIER", "warning"),
    ({"rarc": "bad!"}, "INVALID_RARC_FORMAT", "warning"),
    ({"rendering_npi": "123"}, "INVALID_NPI", "warning"),
    ({"rendering_npi": "1234567890"}, "NPI_CHECKSUM", "warning"),
    ({"place_of_service": "1"}, "INVALID_POS", "warning"),
    ({"coverage_active_flag": "maybe"}, "INVALID_FLAG", "warning"),
    ({"payer_type": "Government"}, "INVALID_PAYER_TYPE", "warning"),
    ({"outstanding_balance": "250.00"}, "BALANCE_EXCEEDS_BILLED", "warning"),
    ({"denied_amount": "250.00"}, "DENIED_EXCEEDS_BILLED", "warning"),
    ({"claim_submission_date": "2026-02-01"}, "DATE_ORDER", "warning"),
    ({"outstanding_balance": "0"}, "ZERO_BALANCE", "info"),
])
def test_value_rules(overrides, code, severity):
    p = prepare([base_row(**overrides)])
    assert code in codes(p, severity), p.issues
    if severity == "error":
        assert p.valid_df.empty
    else:
        assert len(p.valid_df) == 1, "warnings/info must not hold a row back"


def test_valid_row_has_no_issues():
    p = prepare([base_row()])
    assert p.issues == []
    assert len(p.valid_df) == 1


def test_npi_checksum_known_values():
    assert npi_checksum_ok("1234567893")      # the standard documented example
    assert not npi_checksum_ok("1234567890")


@pytest.mark.parametrize("text, expected", [("$1,234.50", 1234.50), ("1,234", 1234.0), ("100", 100.0),
                                            ("$0.10", 0.10)])
def test_amount_formats(text, expected):
    p = prepare([base_row(billed_amount=text, outstanding_balance="0.01", denied_amount="")])
    assert p.valid_df.iloc[0]["billed_amount"] == expected


@pytest.mark.parametrize("text", ["2026-03-01", "03/01/2026", "3/1/2026", "2026-03-01 00:00:00"])
def test_date_formats(text):
    p = prepare([base_row(date_of_service=text)])
    assert p.valid_df.iloc[0]["date_of_service"] == pd.Timestamp("2026-03-01")


# ---- lines and invoices -------------------------------------------------------------------
def test_invoice_with_multiple_lines_loads_together():
    rows = [base_row(line_number="1"), base_row(line_number="2", cpt_hcpcs="99214")]
    p = prepare(rows)
    assert len(p.valid_df) == 2 and p.invoices_loaded == 1


def test_one_bad_line_holds_back_the_whole_invoice():
    rows = [base_row(line_number="1"), base_row(line_number="2", cpt_hcpcs="99214", group_code="ZZ"),
            base_row(invoice_number="INV2")]
    p = prepare(rows)
    assert list(p.valid_df["invoice_number"]) == ["INV2"]
    assert set(p.rejected_df["invoice_number"]) == {"INV1"}
    assert "INVOICE_HELD_BACK" in codes(p, "info")
    assert p.rejected_df["issues"].str.contains("INVALID_GROUP_CODE|INVOICE_HELD_BACK").all()


def test_header_conflict_across_lines_is_an_error():
    p = prepare([base_row(line_number="1"), base_row(line_number="2", payer_name="Payer Beta")])
    assert "HEADER_CONFLICT" in codes(p, "error")
    assert p.valid_df.empty


def test_header_value_blank_on_one_line_is_not_a_conflict():
    p = prepare([base_row(line_number="1", rendering_npi="1234567893"),
                 base_row(line_number="2", rendering_npi="")])
    assert "HEADER_CONFLICT" not in codes(p)
    assert len(p.valid_df) == 2


def test_duplicate_line_is_an_error():
    p = prepare([base_row(), base_row()])
    assert "DUPLICATE_KEY" in codes(p, "error")


def test_same_line_with_two_different_carcs_is_not_a_duplicate():
    p = prepare([base_row(carc="50"), base_row(carc="97")])
    assert "DUPLICATE_KEY" not in codes(p)
    assert len(p.valid_df) == 2


def test_line_number_is_derived_when_column_absent():
    rows = [base_row(), base_row(cpt_hcpcs="99214")]
    for r in rows:
        del r["line_number"]
    p = prepare(rows)
    assert list(p.valid_df["line_number"]) == [1, 2]
    assert "DERIVED_LINE_NUMBER" in codes(p, "info")


def test_group_code_is_split_out_of_carc():
    p = prepare([base_row(group_code="", carc="CO-50"), base_row(invoice_number="B", group_code="", carc="PR 1")])
    got = p.valid_df[["group_code", "carc"]].values.tolist()
    assert got == [["CO", "50"], ["PR", "1"]]
    assert "DERIVED_GROUP_CODE" in codes(p, "info")


def test_conflicting_group_code_keeps_explicit_value_and_warns():
    p = prepare([base_row(group_code="PR", carc="CO-50")])
    assert p.valid_df.iloc[0]["group_code"] == "PR"
    assert "GROUP_CODE_CONFLICT" in codes(p, "warning")


def test_modifiers_and_rarc_are_normalised():
    p = prepare([base_row(modifiers="25, 59", rarc="n290 ma130")])
    rec = p.valid_df.iloc[0]
    assert rec["modifiers"] == "25;59" and rec["rarc"] == "N290;MA130"


# ---- free text -----------------------------------------------------------------------------
@pytest.mark.parametrize("note", ["Called patient at 555-123-4567", "SSN 123-45-6789", "email jo@example.com",
                                  "MRN 12345 on file", "Mrs. Smith called back"])
def test_free_text_with_identifiers_is_redacted(note):
    p = prepare([base_row(denial_notes=note)])
    assert "POSSIBLE_PHI_TEXT" in codes(p, "warning")
    assert "REDACTED" in p.valid_df.iloc[0]["denial_notes"]
    assert note not in p.valid_df.iloc[0]["denial_notes"]


def test_clean_free_text_is_kept():
    p = prepare([base_row(denial_notes="Appeal packet sent to payer portal")])
    assert "POSSIBLE_PHI_TEXT" not in codes(p)
    assert p.valid_df.iloc[0]["denial_notes"] == "Appeal packet sent to payer portal"


# ---- payer rules and completeness -------------------------------------------------------
def test_payer_without_rule_is_reported_not_assumed():
    p = prepare([base_row()], payer_rule_keys=["PAYER BETA"])
    assert "PAYER_RULE_MISSING" in codes(p, "info")
    p2 = prepare([base_row()], payer_rule_keys=["PAYER ALPHA"])
    assert "PAYER_RULE_MISSING" not in codes(p2)


def test_completeness_reports_empty_columns_with_impact():
    p = prepare([base_row()])
    comp = p.completeness.set_index("column")
    assert comp.loc["auth_number", "pct"] == 0
    assert "Authorization" in comp.loc["auth_number", "impact_if_missing"]
    assert comp.loc["carc", "pct"] == 100


# ---- loader ----------------------------------------------------------------------------------
def test_unsupported_file_type_is_rejected():
    with pytest.raises(loader.LoadError):
        loader.load_raw("data.txt", b"a,b\n1,2\n")


def test_empty_file_is_rejected():
    with pytest.raises(loader.LoadError):
        loader.load_raw("x.csv", b"invoice_number,carc\n")


def test_latin1_csv_is_readable():
    df = loader.load_raw("x.csv", "invoice_number,payer_name\nA,Caf\xe9\n".encode("latin-1"))
    assert df.iloc[0]["payer_name"] == "Café"


def test_excel_numeric_identifiers_lose_trailing_dot_zero():
    df = pd.DataFrame([base_row(invoice_number=1001, line_number=1)])
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    p = service.prepare_batch("t.xlsx", buf.getvalue())
    assert not p.counts["error"], p.issues
    assert p.valid_df.iloc[0]["invoice_number"] == "1001"
