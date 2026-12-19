from __future__ import annotations

import io
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import func, select

from denial_agent.classification import engine
from denial_agent.classification import service as classify
from denial_agent.db.models import AuditLog, CarcMapping, Classification, MappingVersion
from denial_agent.db.session import session_scope
from denial_agent.ingestion import service as ingest
from denial_agent.ingestion.loader import LoadError
from denial_agent.reference import mapping_import as mi
from denial_agent.reference import service as reference

from conftest import base_row, csv_bytes, prepare

ROOT = Path(__file__).resolve().parents[1]
REAL_FILE = ROOT / "X12_CARC_Denial_Category_Mapping.xlsx"
REAL_V2 = ROOT / "X12_CARC_Denial_Category_Mapping_v2.xlsx"


def mapping(*rows) -> pd.DataFrame:
    cols = ["carc", "group_code", "rarc", "category", "subcategory", "suggested_action", "category_group",
            "is_denial", "is_generic", "priority"]
    return pd.DataFrame([dict(zip(cols, r + ("",) * (len(cols) - len(r)))) for r in rows], columns=cols)


def lines(*rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["carc", "group_code", "rarc"])


def mapping_csv(rows, extra_cols=None) -> bytes:
    return pd.DataFrame(rows).to_csv(index=False).encode()


# ---- engine ---------------------------------------------------------------------------------
def test_carc_only_row_matches_any_group_and_rarc():
    out = engine.classify_lines(lines(("50", "CO", ""), ("50", "PR", "N290")),
                                mapping(("50", "", "", "Medical Necessity", "x")))
    assert list(out["status"]) == ["mapped", "mapped"]
    assert set(out["category"]) == {"Medical Necessity"} and set(out["matched_by"]) == {"carc"}


def test_unmapped_is_never_guessed():
    out = engine.classify_lines(lines(("999", "CO", "")), mapping(("50", "", "", "Medical Necessity")))
    row = out.iloc[0]
    assert row["status"] == "unmapped" and pd.isna(row["category"]) and pd.isna(row["matched_by"])


@pytest.mark.parametrize("claim, expected_cat, expected_by", [
    (("16", "CO", "N290"), "Provider data", "carc+rarc+group"),
    (("16", "CO", "MA130"), "Unprocessable", "carc+rarc"),
    (("16", "PR", ""), "Patient-side", "carc+group"),
    (("16", "CO", ""), "Registration", "carc"),
    (("16", "CO", "N290;MA130"), "Provider data", "carc+rarc+group"),
])
def test_most_specific_row_wins(claim, expected_cat, expected_by):
    m = mapping(("16", "", "", "Registration"), ("16", "PR", "", "Patient-side"),
                ("16", "", "MA130", "Unprocessable"), ("16", "CO", "N290", "Provider data"))
    out = engine.classify_lines(lines(claim), m).iloc[0]
    assert (out["category"], out["matched_by"]) == (expected_cat, expected_by)


def test_equally_specific_disagreement_is_ambiguous_not_picked():
    m = mapping(("16", "", "N290", "Provider data"), ("16", "", "MA130", "Unprocessable"))
    out = engine.classify_lines(lines(("16", "CO", "N290;MA130")), m).iloc[0]
    assert out["status"] == "ambiguous" and pd.isna(out["category"])
    assert "Provider data" in out["candidates"] and "Unprocessable" in out["candidates"]


def test_equally_specific_agreement_is_not_ambiguous():
    m = mapping(("16", "", "N290", "Same"), ("16", "", "MA130", "Same"))
    assert engine.classify_lines(lines(("16", "CO", "N290;MA130")), m).iloc[0]["status"] == "mapped"


def test_group_specific_row_does_not_apply_to_other_groups():
    out = engine.classify_lines(lines(("45", "PR", "")), mapping(("45", "CO", "", "Contractual")))
    assert out.iloc[0]["status"] == "unmapped"


def test_result_is_aligned_to_input_index():
    ln = lines(("50", "CO", ""), ("999", "CO", "")).set_index(pd.Index([10, 20]))
    out = engine.classify_lines(ln, mapping(("50", "", "", "MN")))
    assert list(out.index) == [10, 20] and list(out["status"]) == ["mapped", "unmapped"]


# ---- engine: generic CARCs, RARC priority, denial flag ---------------------------------------------
GENERIC_MAP = mapping(
    ("16", "", "", "Registration / Billing", "", "", "Billing & Claim Data", "Y", "Y"),
    ("16", "", "N290", "Provider Data / Claim Data", "", "", "Provider Credentialing", "Y", "Y"),
    ("16", "", "MA130", "Unprocessable claim", "", "", "Billing & Claim Data", "Y", "Y"),
    ("45", "", "", "Contractual / Pricing", "", "", "Contractual Adjustment", "N", "N"),
    ("50", "", "", "Medical Necessity", "", "", "Medical Necessity", "Y", "N"),
)


def test_rarc_rule_beats_the_generic_carc_row_and_is_not_flagged():
    out = engine.classify_lines(lines(("16", "CO", "N290")), GENERIC_MAP).iloc[0]
    assert (out["category"], out["category_group"], out["matched_by"]) == (
        "Provider Data / Claim Data", "Provider Credentialing", "carc+rarc")
    assert not out["needs_rarc_rule"]


def test_generic_carc_with_unruled_rarc_is_flagged_for_a_rarc_rule():
    out = engine.classify_lines(lines(("16", "CO", "N999")), GENERIC_MAP).iloc[0]
    assert out["status"] == "mapped" and out["category"] == "Registration / Billing"
    assert out["generic"] and out["needs_rarc_rule"]


def test_generic_carc_without_any_rarc_is_not_flagged():
    out = engine.classify_lines(lines(("16", "CO", "")), GENERIC_MAP).iloc[0]
    assert out["generic"] and not out["needs_rarc_rule"]


def test_non_generic_carc_with_rarc_is_not_flagged():
    out = engine.classify_lines(lines(("50", "CO", "N290")), GENERIC_MAP).iloc[0]
    assert not out["generic"] and not out["needs_rarc_rule"]


def test_denial_flag_and_group_are_carried_through_and_group_defaults_to_category():
    out = engine.classify_lines(lines(("45", "CO", ""), ("50", "CO", "")), GENERIC_MAP)
    assert list(out["is_denial"]) == ["N", "Y"] and list(out["category_group"]) == ["Contractual Adjustment", "Medical Necessity"]
    bare = engine.classify_lines(lines(("50", "CO", "")), mapping(("50", "", "", "Medical Necessity")))
    assert bare.iloc[0]["category_group"] == "Medical Necessity" and bare.iloc[0]["is_denial"] is None


def test_priority_breaks_ties_between_rarc_rows_only_when_given():
    base = [("16", "", "N290", "Provider", "", "", "G1", "Y", "Y", "2"), ("16", "", "MA130", "Unprocessable", "", "", "G2", "Y", "Y", "1")]
    out = engine.classify_lines(lines(("16", "CO", "N290;MA130")), mapping(*base)).iloc[0]
    assert out["status"] == "mapped" and out["category"] == "Unprocessable" and out["matched_by"] == "carc+rarc(priority)"
    same = [r[:-1] + ("1",) for r in base]
    assert engine.classify_lines(lines(("16", "CO", "N290;MA130")), mapping(*same)).iloc[0]["status"] == "ambiguous"
    only_one = [base[0][:-1] + ("",), base[1]]          # one has a priority, the other does not: priority row wins
    assert engine.classify_lines(lines(("16", "CO", "N290;MA130")), mapping(*only_one)).iloc[0]["category"] == "Unprocessable"


# ---- importer: the layout of the supplied workbook --------------------------------------------
USER_LAYOUT = {
    "CARC": ["1", "45", "197"],
    "Description (X12 wording summarized)": ["Deductible amount", "Fee schedule reduction", "Auth missing"],
    "Primary Denial Category": ["Patient Financial Responsibility", "Contractual / Pricing", "Authorization / Referral"],
    "Subcategory": ["Deductible", "Fee schedule reduction", "Authorization missing"],
    "Suggested RCM Action": ["Apply deductible.", "Post adjustment.", "Verify authorization."],
    "Mapping Provenance": ["Analyst-derived"] * 3,
    "Source": ["X12 CARC list"] * 3,
    "Source URL": ["https://x12.org/codes/claim-adjustment-reason-codes"] * 3,
}


def test_supplied_workbook_layout_is_understood():
    p = mi.prepare_mapping("m.csv", mapping_csv(USER_LAYOUT))
    assert p.can_activate and len(p.df) == 3
    assert set(p.mapped_columns.values()) == {"carc", "description", "category", "subcategory", "suggested_action",
                                              "provenance", "source", "source_url"}
    rec = p.df[p.df["carc"] == "197"].iloc[0]
    assert rec["category"] == "Authorization / Referral" and rec["suggested_action"] == "Verify authorization."


@pytest.mark.parametrize("change, code", [
    ({"CARC": ["", "45", "197"]}, "MISSING_CARC"),
    ({"CARC": ["ZZZZ", "45", "197"]}, "INVALID_CARC"),
    ({"CARC": ["45", "45", "197"]}, "DUPLICATE_KEY"),
    ({"Primary Denial Category": ["", "x", "y"]}, "MISSING_CATEGORY"),
    ({"Group Code": ["XX", "", ""]}, "INVALID_GROUP_CODE"),
    ({"RARC": ["N290;MA130", "", ""]}, "INVALID_RARC"),
    ({"Primary Denial Category": ["c" * 201, "x", "y"]}, "TOO_LONG"),
])
def test_mapping_errors_block_activation_and_exclude_the_row(change, code):
    p = mi.prepare_mapping("m.csv", mapping_csv(dict(USER_LAYOUT, **change)))
    assert code in [i.code for i in p.issues if i.severity == "error"]
    assert not p.can_activate
    assert len(p.df) < 3


def test_soft_problems_are_warnings_and_cleaned():
    p = mi.prepare_mapping("m.csv", mapping_csv(dict(
        USER_LAYOUT, **{"Is Denial": ["maybe", "Non-denial", ""], "Source URL": ["javascript:alert(1)", "https://ok.example", ""]})))
    assert p.can_activate
    codes = {i.code for i in p.issues if i.severity == "warning"}
    assert codes == {"INVALID_IS_DENIAL", "INVALID_URL"}
    assert list(p.df["is_denial"]) == ["", "N", ""]
    assert p.df.iloc[0]["source_url"] == "" and p.df.iloc[1]["source_url"] == "https://ok.example"


def test_missing_required_column_is_a_load_error():
    with pytest.raises(LoadError):
        mi.prepare_mapping("m.csv", mapping_csv({"CARC": ["1"], "Notes": ["x"]}))
    with pytest.raises(LoadError):
        mi.prepare_mapping("m.csv", mapping_csv({"Primary Denial Category": ["x"]}))


def test_unsupported_and_empty_files_are_rejected():
    with pytest.raises(LoadError):
        mi.prepare_mapping("m.txt", b"x")
    with pytest.raises(LoadError):
        mi.prepare_mapping("m.csv", b"CARC,Primary Denial Category\n")


def test_excel_sheet_choice_and_read_me_are_captured():
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        pd.DataFrame({"Item": ["Scope warning"], "Details": ["Subset only"]}).to_excel(xw, sheet_name="Read Me", index=False)
        pd.DataFrame(USER_LAYOUT).to_excel(xw, sheet_name="CARC Mapping", index=False)
        pd.DataFrame({"Primary Denial Category": ["x"], "CARC_Count": [1]}).to_excel(xw, sheet_name="Category Summary", index=False)
    data = buf.getvalue()
    assert mi.guess_sheet(mi.sheet_names("m.xlsx", data)) == "CARC Mapping"
    p = mi.prepare_mapping("m.xlsx", data)
    assert len(p.df) == 3 and p.notes == {"Scope warning": "Subset only"}


def test_diff_reports_added_removed_changed():
    old = mi.prepare_mapping("a.csv", mapping_csv(USER_LAYOUT)).df
    changed = {k: list(v) for k, v in USER_LAYOUT.items()}
    changed["Primary Denial Category"][1] = "Pricing"          # 45 re-categorised
    new_rows = {k: v[1:] + ["x"] for k, v in changed.items()}    # drop CARC 1, add a new code
    new_rows["CARC"][-1] = "29"
    p = mi.prepare_mapping("b.csv", mapping_csv(new_rows), active=old)
    got = {(r.change, r.carc) for r in p.diff.itertuples()}
    assert got == {("removed", "1"), ("changed", "45"), ("added", "29")}


@pytest.mark.skipif(not REAL_FILE.exists(), reason="supplied mapping workbook not present")
def test_supplied_workbook_imports_cleanly():
    p = mi.prepare_mapping(REAL_FILE.name, REAL_FILE.read_bytes())
    assert p.can_activate and p.error_count == 0 and p.warning_count == 0
    assert len(p.df) == p.source_rows == 94
    summary = pd.read_excel(REAL_FILE, sheet_name="Category Summary")
    assert p.category_count == len(summary) and len(p.df) == int(summary["CARC_Count"].sum())
    assert "Scope warning" in p.notes


@pytest.mark.skipif(not REAL_FILE.exists(), reason="supplied mapping workbook not present")
def test_supplied_workbook_covers_every_synthetic_carc(synthetic_clean):
    clean, _ = synthetic_clean
    p = mi.prepare_mapping(REAL_FILE.name, REAL_FILE.read_bytes())
    out = engine.classify_lines(clean, p.df)
    assert (out["status"] == "mapped").all(), sorted(set(clean.loc[out["status"] != "mapped", "carc"]))


# ---- services (database) ----------------------------------------------------------------------
def _activate(session, rows=USER_LAYOUT, name="m.csv", user="admin1"):
    return reference.activate_mapping(session, mi.prepare_mapping(name, mapping_csv(rows)), user)


def test_activation_versions_and_single_active(db):
    with session_scope() as s:
        v1 = _activate(s)
        assert v1.active and reference.active_version(s).id == v1.id
        with pytest.raises(ValueError, match="already the active"):
            _activate(s)
        other = {k: list(v) for k, v in USER_LAYOUT.items()}
        other["Primary Denial Category"][0] = "Renamed"
        v2 = _activate(s, other, "m2.csv")
    with session_scope() as s:
        assert [v.active for v in reference.list_versions(s)] == [True, False]
        assert s.scalar(select(func.count(CarcMapping.id))) == 6          # both versions kept
        assert "mapping_activated" in [a.action for a in s.scalars(select(AuditLog))]
        assert set(reference.active_mapping_df(s)["category"]) >= {"Renamed"}
        assert v2.id == 2


def test_errored_mapping_cannot_be_activated(db):
    bad = mi.prepare_mapping("m.csv", mapping_csv(dict(USER_LAYOUT, CARC=["", "45", "197"])))
    with session_scope() as s:
        with pytest.raises(ValueError):
            reference.activate_mapping(s, bad, "admin1")


def _commit_batch(rows, user="ana"):
    p = prepare(rows)
    with session_scope() as s:
        return ingest.commit_batch(s, p, user).id


def test_classify_requires_an_active_mapping(db):
    batch_id = _commit_batch([base_row()])
    with session_scope() as s:
        with pytest.raises(classify.NoActiveMapping):
            classify.classify_batch(s, batch_id, "ana")


def test_classify_batch_stores_results_and_counts(db):
    batch_id = _commit_batch([base_row(carc="197", line_number="1"),
                              base_row(carc="197", line_number="2", cpt_hcpcs="99214"),
                              base_row(invoice_number="INV2", carc="45"),
                              base_row(invoice_number="INV3", carc="99")])  # 99 not in mapping
    with session_scope() as s:
        _activate(s)
        res = classify.classify_batch(s, batch_id, "ana")
    assert res.lines == 4 and res.counts == {"mapped": 3, "unmapped": 1, "ambiguous": 0}
    with session_scope() as s:
        df = classify.classified_lines_df(s, batch_id)
        by = df.set_index(["invoice_number", "line_number"])
        assert by.loc[("INV1", 1), "category"] == "Authorization / Referral"
        assert by.loc[("INV1", 1), "suggested_action"] == "Verify authorization."
        assert by.loc[("INV3", 1), "status"] == "unmapped" and pd.isna(by.loc[("INV3", 1), "category"])
        assert by.loc[("INV1", 1), "adjustment_group"] == "Contractual Obligation"
        assert classify.unclassified_line_count(s, batch_id) == 0


def test_rerun_replaces_results_and_records_new_mapping_version(db):
    batch_id = _commit_batch([base_row(carc="197")])
    with session_scope() as s:
        _activate(s)
        classify.classify_batch(s, batch_id, "ana")
    with session_scope() as s:
        other = {k: list(v) for k, v in USER_LAYOUT.items()}
        other["Primary Denial Category"][2] = "Auth v2"
        _activate(s, other, "m2.csv")
        classify.classify_batch(s, batch_id, "ana")
    with session_scope() as s:
        assert s.scalar(select(func.count(Classification.id))) == 1       # replaced, not duplicated
        df = classify.classified_lines_df(s, batch_id)
        assert df.iloc[0]["category"] == "Auth v2" and df.iloc[0]["mapping_version"] == 2


def test_new_lines_show_as_unclassified(db):
    batch_id = _commit_batch([base_row(carc="197")])
    with session_scope() as s:
        assert classify.unclassified_line_count(s, batch_id) == 1


def test_classify_permission_matrix():
    from denial_agent.auth import users
    assert users.can("analyst", "classify") and users.can("admin", "classify")
    assert not users.can("reviewer", "classify")


# ---- importer: roll-up, denial and generic columns --------------------------------------------------
V2_LAYOUT = dict(USER_LAYOUT, **{"Category Group": ["Patient Responsibility", "Contractual Adjustment", "Authorization"],
                                 "Is Denial": ["N", "N", "Y"], "Generic CARC": ["N", "N", "N"]})


def test_roll_up_denial_and_generic_columns_are_understood():
    p = mi.prepare_mapping("m.csv", mapping_csv(V2_LAYOUT))
    assert p.can_activate and p.group_count == 3
    assert dict(zip(p.df["carc"], p.df["is_denial"])) == {"1": "N", "45": "N", "197": "Y"}
    assert not p.warning_count


def test_missing_group_column_is_info_and_blank_groups_warn():
    p = mi.prepare_mapping("m.csv", mapping_csv(USER_LAYOUT))
    assert "NO_CATEGORY_GROUP" in [i.code for i in p.issues if i.severity == "info"] and p.group_count == 0
    partial = mi.prepare_mapping("m.csv", mapping_csv(dict(USER_LAYOUT, **{"Category Group": ["A", "", "B"]})))
    assert "CATEGORY_GROUP_BLANK" in [i.code for i in partial.issues if i.severity == "warning"]
    assert partial.can_activate


@pytest.mark.parametrize("value, code, severity", [("0", "INVALID_PRIORITY", "error"), ("x", "INVALID_PRIORITY", "error"),
                                                   ("2", "PRIORITY_WITHOUT_RARC", "warning")])
def test_priority_validation(value, code, severity):
    p = mi.prepare_mapping("m.csv", mapping_csv(dict(USER_LAYOUT, **{"RARC Priority": [value, "", ""]})))
    assert code in [i.code for i in p.issues if i.severity == severity]


def test_excel_style_priority_is_tidied_and_survives_a_database_round_trip(db):
    rows = {"CARC": ["16", "16", "16"], "Primary Denial Category": ["Generic", "Provider", "Unprocessable"],
            "RARC": ["", "N290", "MA130"], "RARC Priority": ["", "2.0", "1"], "Generic CARC": ["Y", "Y", "Y"]}
    p = mi.prepare_mapping("m.csv", mapping_csv(rows))
    assert p.can_activate and list(p.df["priority"]) == ["", "2", "1"]
    with session_scope() as s:
        v = reference.activate_mapping(s, p, "admin1")
        back = reference.mapping_df(s, v.id)
    assert list(back["priority"]) == ["", "2", "1"] and list(back["is_generic"]) == ["Y", "Y", "Y"]
    out = engine.classify_lines(lines(("16", "CO", "N290;MA130")), back).iloc[0]
    assert out["category"] == "Unprocessable"


def test_diff_notices_a_changed_group_or_denial_flag():
    old = mi.prepare_mapping("a.csv", mapping_csv(V2_LAYOUT)).df
    changed = {k: list(v) for k, v in V2_LAYOUT.items()}
    changed["Is Denial"][1] = "Y"
    changed["Category Group"][2] = "Auth & Referral"
    diff = mi.prepare_mapping("b.csv", mapping_csv(changed), active=old).diff
    assert {(r.change, r.carc) for r in diff.itertuples()} == {("changed", "45"), ("changed", "197")}


# ---- the v2 workbook built from the supplied file --------------------------------------------------
needs_v2 = pytest.mark.skipif(not REAL_V2.exists(), reason="v2 workbook not built (scripts/build_mapping_v2.py)")


@pytest.fixture(scope="module")
def v2():
    return mi.prepare_mapping(REAL_V2.name, REAL_V2.read_bytes())


@needs_v2
def test_v2_has_sixteen_groups_and_no_problems(v2):
    assert v2.can_activate and v2.error_count == 0 and v2.warning_count == 0
    assert len(v2.df) == 94 and v2.group_count == 16
    assert (v2.df["category_group"] != "").all(), "every code needs a roll-up group"


@needs_v2
def test_v2_flags_exactly_the_five_non_denials_and_two_generic_carcs(v2):
    assert set(v2.df.loc[v2.df["is_denial"] == "N", "carc"]) == {"1", "2", "3", "24", "45"}
    assert (v2.df["is_denial"] != "").all()
    assert set(v2.df.loc[v2.df["is_generic"] == "Y", "carc"]) == {"16", "A1"}


@needs_v2
def test_v2_follows_the_requested_authorization_and_credentialing_rollup(v2):
    grp = dict(zip(v2.df["carc"], v2.df["category_group"]))
    for carc in ("39", "62", "197", "198", "210", "284", "287", "288", "302", "296", "243"):
        assert grp[carc] == "Authorization", carc
    for carc in ("8", "B7", "185", "170", "299", "208", "147"):
        assert grp[carc] == "Provider Credentialing", carc
    assert {grp[c] for c in ("1", "2", "3")} == {"Patient Responsibility"}
    assert not any("Referral" in g for g in set(grp.values())), "no separate Authorization & Referral group"


@needs_v2
def test_v2_keeps_the_original_columns_unchanged(v2):
    original = mi.prepare_mapping(REAL_FILE.name, REAL_FILE.read_bytes()).df.set_index("carc")
    new = v2.df.set_index("carc")
    for col in ("description", "category", "subcategory", "suggested_action"):
        assert original[col].equals(new.loc[original.index, col]), col


@needs_v2
def test_v2_classifies_the_synthetic_claims_with_non_denials_separated(v2, synthetic_clean):
    clean, truth = synthetic_clean
    out = engine.classify_lines(clean, v2.df)
    assert (out["status"] == "mapped").all()
    pr = clean["carc"].isin(["1", "2", "3"])
    assert (out.loc[pr, "is_denial"] == "N").all() and (out.loc[~pr, "is_denial"] == "Y").all()
    by_scenario = pd.concat([truth.reset_index(drop=True)["scenario"], out["category_group"].reset_index(drop=True)], axis=1)
    expected = {"AUTH_MISSING": "Authorization", "AUTH_ON_FILE": "Authorization", "TIMELY_FILING_LATE": "Timely Filing",
                "COVERAGE_INACTIVE": "Eligibility", "DUPLICATE": "Duplicate", "BUNDLED": "Bundling",
                "MED_NECESSITY": "Medical Necessity", "MODIFIER_MISSING": "Coding", "WRONG_PAYER": "Coordination of Benefits",
                "PATIENT_RESPONSIBILITY": "Patient Responsibility", "MISSING_NPI": "Billing & Claim Data"}
    for scenario, group in expected.items():
        assert set(by_scenario.loc[by_scenario["scenario"] == scenario, "category_group"]) == {group}, scenario


@needs_v2
def test_v2_generic_carc_16_with_synthetic_rarcs_asks_for_rarc_rules(v2, synthetic_clean):
    clean, truth = synthetic_clean
    out = engine.classify_lines(clean, v2.df)
    mask = clean["carc"] == "16"
    assert mask.any() and out.loc[mask, "generic"].all()
    assert out.loc[mask & (clean["rarc"] != ""), "needs_rarc_rule"].all()   # N290 / MA130 have no rules yet


def test_classification_service_persists_group_denial_and_generic_flags(db):
    rows = {"CARC": ["16", "45", "16"], "Primary Denial Category": ["Registration / Billing", "Contractual / Pricing", "Provider data"],
            "Category Group": ["Billing & Claim Data", "Contractual Adjustment", "Provider Credentialing"],
            "Is Denial": ["Y", "N", "Y"], "Generic CARC": ["Y", "N", "Y"], "RARC": ["", "", "N290"]}
    batch_id = _commit_batch([base_row(carc="16", rarc="N290"), base_row(invoice_number="INV2", carc="45", group_code="CO"),
                              base_row(invoice_number="INV3", carc="16", rarc="MA130")])
    with session_scope() as s:
        reference.activate_mapping(s, mi.prepare_mapping("m.csv", mapping_csv(rows)), "admin1")
        classify.classify_batch(s, batch_id, "ana")
    with session_scope() as s:
        by = classify.classified_lines_df(s, batch_id).set_index("invoice_number")
    assert by.loc["INV1", "category_group"] == "Provider Credentialing" and not by.loc["INV1", "needs_rarc_rule"]
    assert by.loc["INV2", "is_denial"] == "N"
    assert by.loc["INV3", "category_group"] == "Billing & Claim Data" and by.loc["INV3", "needs_rarc_rule"]
