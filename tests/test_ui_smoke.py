"""Drive the real Streamlit scripts headlessly with streamlit.testing (AppTest)."""
from __future__ import annotations

import html
from pathlib import Path

import pandas as pd
import pytest
import streamlit as st
from sqlalchemy import func, select
from streamlit.testing.v1 import AppTest

from denial_agent.auth import users
from denial_agent.db import repository
from denial_agent.db.models import AuditLog
from denial_agent.db.models import UploadBatch
from denial_agent.db.session import session_scope
from denial_agent.ingestion import service

from conftest import base_row, csv_bytes, prepare

APP = Path(__file__).resolve().parents[1] / "app"
PASSWORD = "correct-horse-battery"


def _text(at: AppTest) -> str:
    parts = [e.value for e in at.markdown] + [e.value for e in at.error] + [e.value for e in at.warning] \
        + [e.value for e in at.info] + [e.value for e in at.success] + [e.value for e in at.title]
    return html.unescape("\n".join(parts))   # banners are HTML, so compare on the decoded text


def _as(at: AppTest, username: str, role: str) -> AppTest:
    at.session_state["username"] = username
    at.session_state["role"] = role
    return at


@pytest.fixture
def seeded(db):
    with session_scope() as s:
        users.create_user(s, "alice", "Alice Admin", PASSWORD, "admin")
        users.create_user(s, "ana", "Ana Analyst", PASSWORD, "analyst")
        users.create_user(s, "rev", "Rita Reviewer", PASSWORD, "reviewer")


# ---- login gate --------------------------------------------------------------------------------
def test_no_users_shows_setup_instructions(db):
    at = AppTest.from_file(str(APP / "main.py"), default_timeout=30).run()
    assert not at.exception
    assert "No user accounts exist" in _text(at)
    assert any("create_user.py" in c.value for c in at.code)


def test_login_form_is_shown_and_blocks_content(seeded):
    at = AppTest.from_file(str(APP / "main.py"), default_timeout=30).run()
    assert not at.exception
    assert len(at.text_input) == 2
    assert "Upload & validate denials" not in _text(at)


def test_wrong_password_is_rejected(seeded):
    at = AppTest.from_file(str(APP / "main.py"), default_timeout=30).run()
    at.text_input[0].input("alice")
    at.text_input[1].input("not-the-password")
    at.button[0].click().run()
    assert not at.exception
    assert "incorrect" in _text(at).lower()
    assert "Upload & validate denials" not in _text(at)


def test_correct_login_reaches_the_app(seeded):
    at = AppTest.from_file(str(APP / "main.py"), default_timeout=30).run()
    at.text_input[0].input("alice")
    at.text_input[1].input(PASSWORD)
    at.button[0].click().run()
    assert not at.exception
    assert at.session_state["role"] == "admin"
    assert "Upload & validate denials" in _text(at)


# ---- role gating -------------------------------------------------------------------------------
def test_admin_page_blocks_non_admins(seeded):
    at = _as(AppTest.from_file(str(APP / "views" / "admin.py"), default_timeout=30), "ana", "analyst").run()
    assert not at.exception
    assert "does not allow" in _text(at)
    assert not at.tabs


def test_upload_page_blocks_reviewers(seeded):
    at = _as(AppTest.from_file(str(APP / "views" / "upload.py"), default_timeout=30), "rev", "reviewer").run()
    assert "does not allow" in _text(at)


def test_admin_page_renders_for_admin(seeded):
    at = _as(AppTest.from_file(str(APP / "views" / "admin.py"), default_timeout=30), "alice", "admin").run()
    assert not at.exception
    assert [t.label for t in at.tabs] == ["Payer rules", "Provider enrollment", "Denial categories", "Branding", "AI", "Users", "Audit log"]


# ---- upload -> commit -> data quality -----------------------------------------------------------------
class _FakeUpload:
    def __init__(self, name: str, data: bytes):
        self.name, self._data = name, data

    def getvalue(self) -> bytes:
        return self._data


def _upload_view(monkeypatch, df: pd.DataFrame) -> AppTest:
    monkeypatch.setattr(st, "file_uploader", lambda *a, **k: _FakeUpload("claims.csv", csv_bytes(df)))
    return _as(AppTest.from_file(str(APP / "views" / "upload.py"), default_timeout=60), "ana", "analyst")


def test_upload_page_validates_and_loads_only_after_confirmation(seeded, monkeypatch):
    df = pd.DataFrame([base_row(), base_row(invoice_number="INV2", group_code="ZZ"),
                       base_row(invoice_number="INV3", **{"patient_name": "SENSITIVE"})])
    at = _upload_view(monkeypatch, df).run()
    assert not at.exception, at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Rows in file"] == "3"
    assert metrics["Rows ready to load"] == "2"
    assert metrics["Rows held back"] == "1"
    assert "not stored" in _text(at)                      # patient-like column warning
    load = next(b for b in at.button if b.label.startswith("Load"))
    assert load.disabled                                   # confirmation required first

    at.checkbox[0].check().run()
    load = next(b for b in at.button if b.label.startswith("Load"))
    assert not load.disabled
    load.click().run()
    assert not at.exception, at.exception
    assert "Loaded as batch #1" in _text(at)
    with session_scope() as s:
        batch = s.scalar(select(UploadBatch))
        assert (batch.loaded_rows, batch.rejected_rows, batch.uploaded_by) == (2, 1, "ana")


def test_upload_page_with_no_valid_rows_offers_no_load_button(seeded, monkeypatch):
    at = _upload_view(monkeypatch, pd.DataFrame([base_row(group_code="ZZ")])).run()
    assert not at.exception
    assert not any(b.label.startswith("Load") for b in at.button)
    assert "no valid rows" in _text(at).lower()


def test_data_quality_page_shows_a_loaded_batch(seeded, synthetic_messy):
    messy, _ = synthetic_messy
    p = service.prepare_batch("messy.csv", csv_bytes(messy))
    with session_scope() as s:
        service.commit_batch(s, p, "ana")
    at = _as(AppTest.from_file(str(APP / "views" / "data_quality.py"), default_timeout=60), "rev", "reviewer").run()
    assert not at.exception, at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Rows in file"] == "{:,}".format(p.source_rows)
    assert metrics["Rows loaded"] == "{:,}".format(len(p.valid_df))


def test_data_quality_page_handles_no_batches(seeded):
    at = _as(AppTest.from_file(str(APP / "views" / "data_quality.py"), default_timeout=30), "rev", "reviewer").run()
    assert not at.exception
    assert "No batches loaded yet" in _text(at)


# ---- denial categories (admin) and classification ------------------------------------------------
from denial_agent.db.models import MappingVersion  # noqa: E402
from denial_agent.reference import service as reference_service  # noqa: E402
from test_mapping_and_classification import USER_LAYOUT, mapping_csv  # noqa: E402
from denial_agent.reference import mapping_import  # noqa: E402


def _admin_with_mapping_upload(monkeypatch, data: bytes, name: str = "map.csv") -> AppTest:
    fake = _FakeUpload(name, data)
    monkeypatch.setattr(st, "file_uploader", lambda *a, **k: fake if k.get("key") == "mapping_file" else None)
    return _as(AppTest.from_file(str(APP / "views" / "admin.py"), default_timeout=60), "alice", "admin")


def test_admin_uploads_previews_and_activates_a_mapping(seeded, monkeypatch):
    at = _admin_with_mapping_upload(monkeypatch, mapping_csv(USER_LAYOUT)).run()
    assert not at.exception, at.exception
    assert "No mapping is active yet" in _text(at)
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Valid rows"] == "3" and metrics["Categories"] == "3"
    activate = next(b for b in at.button if b.label == "Activate this mapping")
    assert not activate.disabled
    activate.click().run()
    assert not at.exception, at.exception
    assert "now active" in _text(at)
    with session_scope() as s:
        assert reference_service.active_version(s).row_count == 3


def test_mapping_with_errors_cannot_be_activated(seeded, monkeypatch):
    bad = mapping_csv(dict(USER_LAYOUT, CARC=["", "45", "197"]))
    at = _admin_with_mapping_upload(monkeypatch, bad).run()
    assert not at.exception, at.exception
    assert next(b for b in at.button if b.label == "Activate this mapping").disabled
    assert "never activated" in _text(at)


def test_second_mapping_shows_a_diff_against_the_active_one(seeded, monkeypatch):
    with session_scope() as s:
        reference_service.activate_mapping(s, mapping_import.prepare_mapping("a.csv", mapping_csv(USER_LAYOUT)), "alice")
    changed = {k: list(v) for k, v in USER_LAYOUT.items()}
    changed["Primary Denial Category"][0] = "Renamed category"
    at = _admin_with_mapping_upload(monkeypatch, mapping_csv(changed), "b.csv").run()
    assert not at.exception, at.exception
    assert "1 changed" in _text(at)
    assert "Active: version 1" in _text(at)


def _classification_setup(rows=None, mapping_rows=USER_LAYOUT):
    p = prepare(rows or [base_row(carc="197"), base_row(invoice_number="INV2", carc="99")])
    with session_scope() as s:
        batch_id = service.commit_batch(s, p, "ana").id
        if mapping_rows is not None:
            reference_service.activate_mapping(s, mapping_import.prepare_mapping("a.csv", mapping_csv(mapping_rows)), "alice")
    return batch_id


def test_classification_page_runs_for_analyst_and_reports_unmapped(seeded):
    _classification_setup()
    at = _as(AppTest.from_file(str(APP / "views" / "classification.py"), default_timeout=60), "ana", "analyst").run()
    assert not at.exception, at.exception
    run = next(b for b in at.button if b.label == "Run classification")
    run.click().run()
    assert not at.exception, at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert (metrics["Lines"], metrics["Denials"], metrics["Non-denials"], metrics["Needs mapping"]) == ("2", "1", "0", "1")
    assert "unmapped/ambiguous" in _text(at)


def test_classification_page_hides_run_button_from_reviewers(seeded):
    _classification_setup()
    at = _as(AppTest.from_file(str(APP / "views" / "classification.py"), default_timeout=60), "rev", "reviewer").run()
    assert not at.exception, at.exception
    assert not any(b.label.endswith("classification") for b in at.button)
    assert "can view results but not run" in "\n".join(c.value for c in at.caption)


def test_classification_page_warns_when_no_mapping_is_active(seeded):
    _classification_setup(mapping_rows=None)
    at = _as(AppTest.from_file(str(APP / "views" / "classification.py"), default_timeout=60), "ana", "analyst").run()
    assert not at.exception, at.exception
    assert "No CARC mapping is active" in _text(at)
    assert not any(b.label.endswith("classification") for b in at.button)


def test_classification_page_flags_a_stale_run_after_mapping_changes(seeded):
    _classification_setup()
    at = _as(AppTest.from_file(str(APP / "views" / "classification.py"), default_timeout=60), "ana", "analyst").run()
    next(b for b in at.button if b.label == "Run classification").click().run()
    changed = {k: list(v) for k, v in USER_LAYOUT.items()}
    changed["Primary Denial Category"][2] = "Auth v2"
    with session_scope() as s:
        reference_service.activate_mapping(s, mapping_import.prepare_mapping("b.csv", mapping_csv(changed)), "alice")
    at = _as(AppTest.from_file(str(APP / "views" / "classification.py"), default_timeout=60), "ana", "analyst").run()
    assert "active mapping changed" in _text(at)
    assert any(b.label == "Re-run classification" for b in at.button)


def test_classification_page_separates_non_denials_and_asks_for_rarc_rules(seeded):
    rows = {"CARC": ["16", "45", "197"],
            "Primary Denial Category": ["Registration / Billing", "Contractual / Pricing", "Authorization / Referral"],
            "Category Group": ["Billing & Claim Data", "Contractual Adjustment", "Authorization"],
            "Is Denial": ["Y", "N", "Y"], "Generic CARC": ["Y", "N", "N"]}
    batch = [base_row(carc="16", rarc="N290"), base_row(invoice_number="INV2", carc="45"),
             base_row(invoice_number="INV3", carc="197")]
    _classification_setup(batch, rows)
    at = _as(AppTest.from_file(str(APP / "views" / "classification.py"), default_timeout=60), "ana", "analyst").run()
    next(b for b in at.button if b.label == "Run classification").click().run()
    assert not at.exception, at.exception
    m = {x.label: x.value for x in at.metric}
    assert (m["Lines"], m["Denials"], m["Non-denials"], m["Needs mapping"]) == ("3", "2", "1", "0")
    assert m["RARC rule needed"] == "1"
    assert "RARC" in _text(at) and "no rule" in _text(at)
    assert [t.label for t in at.tabs] == ["Denials by category group", "Non-denials", "Needs mapping", "Lines"]


def test_admin_preview_shows_groups_and_flags(seeded, monkeypatch):
    rows = dict(USER_LAYOUT, **{"Category Group": ["Patient Responsibility", "Contractual Adjustment", "Authorization"],
                                "Is Denial": ["N", "N", "Y"], "Generic CARC": ["N", "N", "N"]})
    at = _admin_with_mapping_upload(monkeypatch, mapping_csv(rows)).run()
    assert not at.exception, at.exception
    m = {x.label: x.value for x in at.metric}
    assert m["Category groups"] == "3"
    assert "non-denials (Is Denial = N): 1, 45" in "\n".join(c.value for c in at.caption)


# ---- look & feel ---------------------------------------------------------------------------------
def test_sign_in_screen_shows_brand_and_provider_placeholder(seeded):
    at = AppTest.from_file(str(APP / "main.py"), default_timeout=30).run()
    assert not at.exception, at.exception
    page = _text(at)
    assert "Denial Intelligence" in page and "Your Health System" in page
    assert "Human review required" in page and "<style>" in "\n".join(e.value for e in at.markdown)


def test_admin_can_set_the_provider_name_and_it_shows_on_sign_in(seeded):
    at = _as(AppTest.from_file(str(APP / "views" / "admin.py"), default_timeout=30), "alice", "admin").run()
    box = next(t for t in at.text_input if t.label == "Healthcare provider name")
    box.input("  Riverside   Medical Group ")
    next(b for b in at.button if b.label == "Save provider name").click().run()
    assert not at.exception, at.exception
    assert "Saved" in _text(at)
    with session_scope() as s:
        assert repository.get_provider_name(s) == "Riverside Medical Group"       # whitespace normalised
        assert "setting_changed" in [a.action for a in s.scalars(select(AuditLog))]
    page = _text(AppTest.from_file(str(APP / "main.py"), default_timeout=30).run())
    assert "Riverside Medical Group" in page and "Your Health System" not in page


def test_provider_name_cannot_inject_markup(seeded):
    with session_scope() as s:
        repository.set_setting(s, "provider_name", '<img src=x onerror=alert(1)><script>alert(2)</script>', "alice")
    at = AppTest.from_file(str(APP / "main.py"), default_timeout=30).run()
    assert not at.exception, at.exception
    raw = "\n".join(e.value for e in at.markdown)
    assert "<img" not in raw and "<script" not in raw and "&lt;script&gt;" in raw


# ---- root cause page -------------------------------------------------------------------------------
RC_MAPPING = {"CARC": ["45", "197"],
              "Primary Denial Category": ["Contractual / Pricing", "Authorization / Referral"],
              "Category Group": ["Contractual Adjustment", "Authorization"],
              "Is Denial": ["N", "Y"], "Suggested RCM Action": ["Post adjustment.", "Verify authorization."]}


def _root_cause_setup(classify_batch=True):
    from denial_agent.classification import service as classification_service
    rows = [base_row(carc="197", auth_required_flag="Y", auth_number=""),
            base_row(invoice_number="INV2", carc="197", auth_required_flag="Y", auth_number="A123"),
            base_row(invoice_number="INV3", carc="45", group_code="CO")]
    batch_id = _classification_setup(rows, RC_MAPPING)
    if classify_batch:
        with session_scope() as s:
            classification_service.classify_batch(s, batch_id, "ana")
    return batch_id


def _rc_page(user="ana", role="analyst"):
    return _as(AppTest.from_file(str(APP / "views" / "root_cause.py"), default_timeout=60), user, role)


def test_root_cause_page_requires_classification_first(seeded):
    _root_cause_setup(classify_batch=False)
    at = _rc_page().run()
    assert not at.exception, at.exception
    assert "not classified yet" in _text(at)
    assert not any(b.label.endswith("analysis") for b in at.button)


def test_root_cause_page_handles_no_batches(seeded):
    at = _rc_page().run()
    assert not at.exception, at.exception
    assert "No batches loaded yet" in _text(at)


def test_root_cause_page_runs_and_shows_evidence_and_next_steps(seeded):
    _root_cause_setup()
    at = _rc_page().run()
    assert not at.exception, at.exception
    assert "Suggestions only" in _text(at) and "This batch has not been analysed yet" in _text(at)
    next(b for b in at.button if b.label == "Run root-cause analysis").click().run()
    assert not at.exception, at.exception
    metrics = {m.label: m.value for m in at.metric}
    # INV1: no auth number, auth required -> supported; INV2: auth number on file -> possible; INV3 non-denial
    assert (metrics["Denial lines"], metrics["Supported"], metrics["Possible"]) == ("2", "1", "1")
    assert any("1 non-denial adjustment" in c.value for c in at.caption)
    assert [t.label for t in at.tabs] == ["Summary", "Lines & evidence", "Missing information"]
    text = _text(at)
    assert "AUTH-NOT-ON-CLAIM" in text and "Supported by claim data" in text
    assert "Draft only" in text or "Suggested next steps" in text
    assert any(s.label == "Line" for s in at.selectbox)


def test_root_cause_page_inspecting_a_line_shows_missing_info_and_draft_only_steps(seeded):
    _root_cause_setup()
    at = _rc_page().run()
    next(b for b in at.button if b.label == "Run root-cause analysis").click().run()
    picker = next(s for s in at.selectbox if s.label == "Line")
    picker.select_index(next(i for i, o in enumerate(picker.options) if "INV2" in o)).run()
    assert not at.exception, at.exception
    text = _text(at)
    assert "AUTH-NOT-ACCEPTED" in text and "Confirm the authorization with the payer" in text
    assert "A123" not in text                                    # the auth number is never displayed
    picker.select_index(next(i for i, o in enumerate(picker.options) if "INV1" in o)).run()
    assert "Draft only" in _text(at)                             # corrected-claim step is draft-only


def test_root_cause_page_hides_run_button_from_reviewers_but_shows_results(seeded):
    _root_cause_setup()
    with session_scope() as s:
        from denial_agent.rootcause import service as rc_service
        rc_service.run_analysis(s, 1, "ana")
    at = _rc_page("rev", "reviewer").run()
    assert not at.exception, at.exception
    assert not any(b.label.endswith("analysis") for b in at.button)
    assert any("Your role can view results" in c.value for c in at.caption)
    assert {m.label for m in at.metric} >= {"Supported", "Possible"}


def test_root_cause_page_warns_when_the_analysis_is_stale(seeded):
    from denial_agent.classification import service as classification_service
    batch_id = _root_cause_setup()
    at = _rc_page().run()
    next(b for b in at.button if b.label == "Run root-cause analysis").click().run()
    with session_scope() as s:
        classification_service.classify_batch(s, batch_id, "ana")
    at = _rc_page().run()
    assert "re-classified after this analysis" in _text(at)
    assert any(b.label == "Re-run analysis" for b in at.button)


def test_evidence_markup_is_escaped():
    import theme
    html_out = theme.evidence_table([{"kind": "context", "key": "k", "label": "<script>alert(1)</script>",
                                      "actual": "<img src=x onerror=alert(1)>", "result": None, "state": "present"}])
    assert "<script>" not in html_out and "<img" not in html_out
    card = theme.action_card(1, {"label": "<b>x</b>", "detail": "<i>y</i>", "kind": "gather", "owner": "<u>o</u>",
                                 "draft_only": True, "source": "rule", "rationale": "<s>z</s>"})
    assert "<b>x</b>" not in card and "<i>y</i>" not in card and "<u>o</u>" not in card
    miss = theme.missing_list([{"type": "field", "key": "k", "label": "<b>l</b>", "why": "<i>w</i>"}])
    assert "<b>l</b>" not in miss


# ---- provider enrollment (admin) -----------------------------------------------------------------------
def _admin_with_enrollment_upload(monkeypatch, text: str) -> AppTest:
    fake = _FakeUpload("enrol.csv", text.encode())
    monkeypatch.setattr(st, "file_uploader", lambda *a, **k: fake if k.get("key") == "enrol_csv" else None)
    return _as(AppTest.from_file(str(APP / "views" / "admin.py"), default_timeout=60), "alice", "admin")


def test_admin_loads_a_provider_enrollment_list(seeded, monkeypatch):
    from denial_agent import synthetic
    import random
    npi = synthetic._npi(random.Random(5))
    at = _admin_with_enrollment_upload(monkeypatch, "payer_name,npi,note\nPayer Alpha,{},test\n".format(npi)).run()
    assert not at.exception, at.exception
    assert "No enrollment list loaded" in _text(at)
    next(b for b in at.button if b.label.startswith("Replace the enrollment list")).click().run()
    assert not at.exception, at.exception
    assert "Saved 1 enrollment row" in _text(at)
    with session_scope() as s:
        assert repository.enrollment_by_payer(s) == {"PAYER ALPHA": {npi}}


def test_admin_rejects_a_bad_enrollment_file_without_saving(seeded, monkeypatch):
    at = _admin_with_enrollment_upload(monkeypatch, "payer_name,npi,note\nPayer Alpha,12345,\n").run()
    next(b for b in at.button if b.label.startswith("Replace the enrollment list")).click().run()
    assert "Nothing was saved" in _text(at)
    with session_scope() as s:
        assert repository.enrollment_by_payer(s) == {}


# ---- worklist page ---------------------------------------------------------------------------------
def _wl_page(user="ana", role="analyst"):
    return _as(AppTest.from_file(str(APP / "views" / "worklist.py"), default_timeout=60), user, role)


def _worklist_setup():
    import datetime as dt
    from denial_agent.classification import service as classification_service
    from denial_agent.rootcause import service as rc_service
    rows = [base_row(carc="197", auth_required_flag="Y", appeal_deadline="2026-12-05"),
            base_row(invoice_number="INV2", carc="197", auth_required_flag="Y", appeal_deadline="2027-03-01",
                     outstanding_balance="900.00", billed_amount="900.00", denied_amount="900.00"),
            base_row(invoice_number="INV3", carc="45", group_code="CO"),
            base_row(invoice_number="INV4", carc="99")]
    batch_id = _classification_setup(rows, RC_MAPPING)
    with session_scope() as s:
        classification_service.classify_batch(s, batch_id, "ana")
        rc_service.run_analysis(s, batch_id, "ana", as_of=dt.date(2026, 12, 1))
    return batch_id


def test_worklist_page_handles_no_batches(seeded):
    at = _wl_page().run()
    assert not at.exception, at.exception
    assert "No batches loaded yet" in _text(at)


def test_worklist_page_requires_an_analysis_first(seeded):
    _classification_setup([base_row(carc="197")], RC_MAPPING)
    at = _wl_page().run()
    assert not at.exception, at.exception
    assert "has not been analysed yet" in _text(at)
    assert not any(b.label.endswith("worklist") for b in at.button)


def test_worklist_page_builds_ranks_and_explains(seeded):
    _worklist_setup()
    at = _wl_page().run()
    assert not at.exception, at.exception
    assert "The worklist for this batch has not been built yet" in _text(at)
    next(b for b in at.button if b.label == "Build worklist").click().run()
    assert not at.exception, at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert (metrics["On the worklist"], metrics["Act now"], metrics["Deadline passed"]) == ("3", "1", "0")
    assert [t.label for t in at.tabs] == ["Worklist", "By team", "How the score works"]
    text = _text(at)
    assert "Suggestions only" in text and "Act now" in text
    assert any("not a prediction that an appeal will succeed" in c.value for c in at.caption)
    # the line picker explains the top line (INV1: 4 days left)
    assert any("4 day(s) left" in e.value for e in at.markdown)


def test_worklist_page_hides_build_button_from_reviewers_but_shows_results(seeded):
    from denial_agent.prioritization import service as pz_service
    batch_id = _worklist_setup()
    with session_scope() as s:
        pz_service.build_worklist(s, batch_id, "ana")
    at = _wl_page("rev", "reviewer").run()
    assert not at.exception, at.exception
    assert not any(b.label.endswith("worklist") for b in at.button)
    assert any("Your role can view the worklist" in c.value for c in at.caption)
    assert {m.label for m in at.metric} >= {"On the worklist", "Act now"}


def test_worklist_page_warns_when_the_analysis_was_rerun(seeded):
    from denial_agent.prioritization import service as pz_service
    from denial_agent.rootcause import service as rc_service
    batch_id = _worklist_setup()
    with session_scope() as s:
        pz_service.build_worklist(s, batch_id, "ana")
        rc_service.run_analysis(s, batch_id, "ana")
    at = _wl_page().run()
    assert not at.exception, at.exception
    assert "re-run after this worklist" in _text(at)
    assert any(b.label == "Rebuild worklist" for b in at.button)


def test_worklist_page_reports_a_broken_policy_instead_of_crashing(seeded, monkeypatch):
    from denial_agent.prioritization import policy as policy_module
    _worklist_setup()
    monkeypatch.setattr(policy_module, "POLICY_FILE", Path(__file__))     # a Python file is not a valid policy
    at = _wl_page().run()
    assert not at.exception, at.exception
    assert "policy file has a problem" in _text(at)


# ---- analytics page --------------------------------------------------------------------------------------
def _an_page(user="ana", role="analyst"):
    return _as(AppTest.from_file(str(APP / "views" / "analytics.py"), default_timeout=90), user, role)


def _charts(at):
    return [e for e in at.main if getattr(e, "type", "") in ("vega_lite_chart", "arrow_vega_lite_chart")]


def test_analytics_page_handles_no_batches(seeded):
    at = _an_page().run()
    assert not at.exception, at.exception
    assert "No batches loaded yet" in _text(at)


def test_analytics_page_before_classification_warns_and_still_renders(seeded):
    _classification_setup([base_row(carc="197"), base_row(invoice_number="INV2", carc="50")], RC_MAPPING)
    at = _an_page().run()
    assert not at.exception, at.exception
    assert any("not classified yet" in w.value for w in at.warning)
    assert {m.label: m.value for m in at.metric}["Denial lines"] == "2"


def test_analytics_page_shows_totals_scope_notes_and_table_twins(seeded):
    _worklist_setup()
    at = _an_page().run()
    assert not at.exception, at.exception
    metrics_ = {m.label: m.value for m in at.metric}
    assert metrics_["Denial lines"] == "3" and metrics_["Invoices"] == "3" and metrics_["Payers"] == "1"
    assert metrics_["Outstanding $"] == "$1,100"                       # 100 + 900 + 100; the CARC 45 line is an adjustment
    assert any("non-denial adjustment" in c.value for c in at.caption)
    assert any("not in the active mapping" in c.value for c in at.caption)
    assert any("no denial *rate*" in c.value for c in at.caption)      # the scope statement is on the page
    assert [t.label for t in at.tabs] == ["Categories", "Payers", "Codes", "Over time", "Causes & deadlines"]
    assert len(_charts(at)) >= 6
    labels = [e.label for e in at.expander]
    assert "Table view: category groups" in labels and "Table view: payers" in labels and "Table view: top codes" in labels


def test_analytics_filters_scope_every_number(seeded):
    _worklist_setup()
    at = _an_page().run()
    group = next(w for w in at.multiselect if w.label == "Category group")
    group.select("Authorization").run()
    assert not at.exception, at.exception
    metrics_ = {m.label: m.value for m in at.metric}
    assert metrics_["Denial lines"] == "2" and metrics_["Outstanding $"] == "$1,000"
    group.unselect("Authorization").run()
    payer = next(w for w in at.multiselect if w.label == "Payer")
    payer.select("Payer Alpha").run()
    assert {m.label: m.value for m in at.metric}["Denial lines"] == "3"


def test_analytics_filter_with_no_matches_says_so(seeded):
    _worklist_setup()
    at = _an_page().run()
    next(w for w in at.multiselect if w.label == "Category group").select("Contractual Adjustment").run()
    assert not at.exception, at.exception
    assert any("No denial lines match" in i.value for i in at.info)


def test_analytics_cause_tab_prompts_for_analysis_and_worklist(seeded):
    _classification_setup([base_row(carc="197")], RC_MAPPING)
    from denial_agent.classification import service as classification_service
    with session_scope() as s:
        classification_service.classify_batch(s, 1, "ana")
    at = _an_page().run()
    assert not at.exception, at.exception
    infos = " ".join(i.value for i in at.info)
    assert "has not been analysed yet" in infos and "Build the worklist" in infos


def test_analytics_page_shows_cause_evidence_and_deadline_exposure_when_built(seeded):
    from denial_agent.prioritization import service as pz_service
    batch_id = _worklist_setup()
    with session_scope() as s:
        pz_service.build_worklist(s, batch_id, "ana")
    at = _an_page().run()
    assert not at.exception, at.exception
    labels = [e.label for e in at.expander]
    assert "Table view: time left to appeal" in labels and "Table view: most likely causes" in labels
    assert not any("re-run" in w.value for w in at.warning)


def test_analytics_page_is_readable_by_reviewers(seeded):
    _worklist_setup()
    at = _an_page("rev", "reviewer").run()
    assert not at.exception, at.exception
    assert {m.label for m in at.metric} >= {"Denial lines", "Outstanding $"}


# ---- AI explanations (a fake client stands in for the API; nothing here is sent anywhere) -----------------------------
def _ai_page(name="ai_summary.py", user="ana", role="analyst"):
    return _as(AppTest.from_file(str(APP / "views" / name), default_timeout=90), user, role)


def _ai_on():
    from denial_agent.ai import service as ai_service
    with session_scope() as s:
        ai_service.set_enabled(s, True, "alice")


def _fake_api(monkeypatch, **kw):
    from denial_agent.ai import client as ai_client_module
    from test_ai import FakeClient
    fake = FakeClient(**kw)
    monkeypatch.setattr(ai_client_module, "make_client", lambda: fake)
    return fake


def test_admin_ai_tab_switches_ai_on_and_off_and_is_audited(seeded):
    from denial_agent.ai import service as ai_service
    at = _as(AppTest.from_file(str(APP / "views" / "admin.py"), default_timeout=60), "alice", "admin").run()
    assert not at.exception, at.exception
    assert "AI" in [t.label for t in at.tabs]
    assert any("AI explanations are OFF" in m.value for m in at.markdown)
    box = next(c for c in at.checkbox if c.label.startswith("Allow AI explanations"))
    box.check()
    next(b for b in at.button if b.label == "Save").click().run()
    assert not at.exception, at.exception
    with session_scope() as s:
        assert ai_service.is_enabled(s) is True
        assert "setting_changed" in [a.action for a in s.scalars(select(AuditLog))]


def test_admin_ai_tab_says_what_is_and_is_not_sent(seeded):
    at = _as(AppTest.from_file(str(APP / "views" / "admin.py"), default_timeout=60), "alice", "admin").run()
    text = _text(at)
    assert "What is sent to the model" in text and "What is never sent" in text
    assert "Invoice, payer-claim, NPI and authorization numbers" in text


def test_summary_page_is_off_by_default_and_offers_no_generate_button(seeded):
    _worklist_setup()
    at = _ai_page().run()
    assert not at.exception, at.exception
    assert any("switched off" in i.value for i in at.info)
    assert not any("summary" in b.label.lower() for b in at.button)


def test_summary_page_generates_labels_and_offers_a_download(seeded, monkeypatch):
    from denial_agent.prioritization import service as pz_service
    batch_id = _worklist_setup()
    with session_scope() as s:
        pz_service.build_worklist(s, batch_id, "ana")
    _ai_on()
    fake = _fake_api(monkeypatch)
    at = _ai_page().run()
    assert not at.exception, at.exception
    assert "What would be sent to the model" in [e.label for e in at.expander]
    next(b for b in at.button if b.label == "Write the executive summary").click().run()
    assert not at.exception, at.exception
    assert len(fake.calls) == 1
    text = " ".join(e.value for e in at.markdown) + " ".join(c.value for c in at.caption)
    assert "Authorization is the largest group" in text and "AI-generated text" in text
    assert "Payer Alpha has the most denied dollars" in text                       # placeholder put back for the reader
    assert any(b.label == "Regenerate summary" for b in at.button)
    assert at.get("download_button")


def test_summary_page_warns_about_figures_the_model_invented(seeded, monkeypatch):
    batch_id = _worklist_setup()
    _ai_on()
    _fake_api(monkeypatch, summary={"headline": "About $77,777 is at stake.", "key_findings": [], "where_to_focus": [],
                                    "risks_and_caveats": [], "data_gaps": []})
    at = _ai_page().run()
    next(b for b in at.button if b.label == "Write the executive summary").click().run()
    assert not at.exception, at.exception
    assert any("not found in the data given to the model" in w.value and "77777" in w.value for w in at.warning)


def test_summary_page_shows_a_refusal_without_crashing_and_keeps_rule_results(seeded, monkeypatch):
    _worklist_setup()
    _ai_on()
    _fake_api(monkeypatch, stop_reason="refusal", content=[])
    at = _ai_page().run()
    next(b for b in at.button if b.label == "Write the executive summary").click().run()
    assert not at.exception, at.exception
    assert any("declined" in w.value for w in at.warning)


def test_summary_page_reports_missing_credentials_in_plain_words(seeded, monkeypatch):
    from denial_agent.ai import client as ai_client_module
    _worklist_setup()
    _ai_on()

    def no_key():
        raise ai_client_module.AiUnavailable("The Claude client could not be set up: no credentials")
    monkeypatch.setattr(ai_client_module, "make_client", no_key)
    at = _ai_page().run()
    next(b for b in at.button if b.label == "Write the executive summary").click().run()
    assert not at.exception, at.exception
    assert any("no credentials" in i.value for i in at.info)


def test_reviewers_can_read_a_summary_but_not_generate_one(seeded, monkeypatch):
    batch_id = _worklist_setup()
    _ai_on()
    from denial_agent.ai import service as ai_service
    with session_scope() as s:
        ai_service.executive_summary(s, batch_id, "ana", client=_fake_api(monkeypatch))
    at = _ai_page(user="rev", role="reviewer").run()
    assert not at.exception, at.exception
    assert not any("summary" in b.label.lower() and b.label != "Download as Markdown" for b in at.button)
    assert any("can read summaries but not generate" in c.value for c in at.caption)
    assert "Authorization is the largest group" in " ".join(e.value for e in at.markdown)


def test_root_cause_line_panel_is_off_until_enabled_then_explains_one_line(seeded, monkeypatch):
    _root_cause_setup()
    at = _rc_page().run()
    next(b for b in at.button if b.label == "Run root-cause analysis").click().run()
    assert any("Off. An admin can turn on AI explanations" in c.value for c in at.caption)
    assert not any(b.label.startswith("Explain this line") for b in at.button)
    _ai_on()
    fake = _fake_api(monkeypatch)
    at = _rc_page().run()
    assert not at.exception, at.exception
    assert "What would be sent to the model" in [e.label for e in at.expander]
    next(b for b in at.button if b.label == "Explain this line in plain language").click().run()
    assert not at.exception, at.exception
    assert len(fake.calls) == 1
    body = " ".join(e.value for e in at.markdown) + " ".join(c.value for c in at.caption)
    assert "no authorization number" in body and "AI-generated text" in body
    assert "A123" not in json.dumps(fake.calls[0]["messages"])                     # the authorization number never leaves


import json  # noqa: E402
