"""Drive the real Streamlit scripts headlessly with streamlit.testing (AppTest)."""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
import streamlit as st
from sqlalchemy import func, select
from streamlit.testing.v1 import AppTest

from denial_agent.auth import users
from denial_agent.db import repository
from denial_agent.db.models import UploadBatch
from denial_agent.db.session import session_scope
from denial_agent.ingestion import service

from conftest import base_row, csv_bytes, prepare

APP = Path(__file__).resolve().parents[1] / "app"
PASSWORD = "correct-horse-battery"


def _text(at: AppTest) -> str:
    parts = [e.value for e in at.markdown] + [e.value for e in at.error] + [e.value for e in at.warning] \
        + [e.value for e in at.info] + [e.value for e in at.success] + [e.value for e in at.title]
    return "\n".join(parts)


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
    assert [t.label for t in at.tabs] == ["Payer rules", "Denial categories", "Users", "Audit log"]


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
    assert (metrics["Lines"], metrics["Denials"], metrics["Non-denials"], metrics["Unmapped / ambiguous"]) == ("2", "1", "0", "1")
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
    assert (m["Lines"], m["Denials"], m["Non-denials"], m["Unmapped / ambiguous"]) == ("3", "2", "1", "0")
    assert m["Generic CARC, RARC rule needed"] == "1"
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
