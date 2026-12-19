from __future__ import annotations

import pandas as pd
import pytest
from sqlalchemy import func, select

from denial_agent.auth import users
from denial_agent.db import repository
from denial_agent.db.models import AuditLog, Invoice, InvoiceLineDenial, UploadBatch, ValidationIssue
from denial_agent.db.session import session_scope
from denial_agent.ingestion import service
from denial_agent.ingestion.export import to_safe_csv

from conftest import base_row, csv_bytes, prepare


# ---- committing batches ---------------------------------------------------------------------
def test_commit_round_trip_matches_source(db, synthetic_clean):
    clean, _ = synthetic_clean
    p = service.prepare_batch("clean.csv", csv_bytes(clean))
    with session_scope() as s:
        batch_id = service.commit_batch(s, p, "alice").id
    with session_scope() as s:
        assert s.scalar(select(func.count(Invoice.id))) == 300
        assert s.scalar(select(func.count(InvoiceLineDenial.id))) == len(clean)
        total = s.scalar(select(func.sum(InvoiceLineDenial.outstanding_balance)))
        assert abs(total - clean["outstanding_balance"].astype(float).sum()) < 0.01
        batch = s.get(UploadBatch, batch_id)
        assert (batch.source_rows, batch.loaded_rows, batch.rejected_rows) == (len(clean), len(clean), 0)
        assert batch.uploaded_by == "alice"
        assert any(a.action == "upload_committed" for a in s.scalars(select(AuditLog)))
        lines = repository.batch_lines_df(s, batch_id)
        assert len(lines) == len(clean) and lines["invoice_number"].nunique() == 300


def test_messy_commit_stores_issues_and_only_valid_rows(db, synthetic_messy):
    messy, _ = synthetic_messy
    p = service.prepare_batch("messy.csv", csv_bytes(messy))
    with session_scope() as s:
        batch_id = service.commit_batch(s, p, "alice").id
    with session_scope() as s:
        assert s.scalar(select(func.count(InvoiceLineDenial.id))) == len(p.valid_df)
        assert s.scalar(select(func.count(ValidationIssue.id))) == len(p.issues)
        issues = repository.batch_issues_df(s, batch_id)
        assert set(issues["severity"]) == {"error", "warning", "info"}
        summary = repository.batch_summary(s.get(UploadBatch, batch_id))
        assert "Patient Name" in [c for c, _ in summary["dropped_columns"]]


def test_header_blank_on_one_line_is_filled_from_sibling_line(db):
    p = prepare([base_row(line_number="1", rendering_npi="1234567893"),
                 base_row(line_number="2", rendering_npi="", cpt_hcpcs="99214")])
    with session_scope() as s:
        service.commit_batch(s, p, "alice")
    with session_scope() as s:
        assert s.scalar(select(Invoice.rendering_npi)) == "1234567893"


def test_nothing_to_commit_raises(db):
    p = prepare([base_row(group_code="ZZ")])
    with session_scope() as s:
        with pytest.raises(ValueError):
            service.commit_batch(s, p, "alice")


def test_failed_commit_leaves_no_partial_batch(db):
    p = prepare([base_row()])
    p.valid_df.loc[0, "carc"] = None  # NOT NULL column -> DB error mid-commit
    with pytest.raises(Exception):
        with session_scope() as s:
            service.commit_batch(s, p, "alice")
    with session_scope() as s:
        assert s.scalar(select(func.count(UploadBatch.id))) == 0
        assert s.scalar(select(func.count(Invoice.id))) == 0


# ---- payer rules ------------------------------------------------------------------------
def _rules(*rows):
    return pd.DataFrame(rows, columns=["payer_name", "payer_type", "timely_filing_days", "appeal_days", "source_note"])


def test_payer_rules_save_and_replace(db):
    with session_scope() as s:
        repository.replace_payer_rules(s, _rules(("Payer  Alpha", "Commercial", 90, 180, "contract")), "admin1")
    with session_scope() as s:
        assert repository.payer_rule_keys(s) == ["PAYER ALPHA"]  # whitespace/case normalised
        repository.replace_payer_rules(s, _rules(("Payer Beta", "Medicare", 365, None, "")), "admin1")
    with session_scope() as s:
        df = repository.payer_rules_df(s)
        assert list(df["payer_name"]) == ["Payer Beta"] and df.iloc[0]["timely_filing_days"] == 365


@pytest.mark.parametrize("bad", [(0,), (-5,), (1.5,), ("abc",)])
def test_payer_rules_reject_bad_days(db, bad):
    with session_scope() as s:
        with pytest.raises(ValueError):
            repository.replace_payer_rules(s, _rules(("Payer X", "", bad[0], None, "")), "admin1")


def test_payer_rules_reject_duplicate_payers(db):
    with session_scope() as s:
        with pytest.raises(ValueError):
            repository.replace_payer_rules(
                s, _rules(("Payer X", "", 90, None, ""), ("payer  x", "", 60, None, "")), "admin1")


# ---- auth ---------------------------------------------------------------------------------
def test_password_hashing_and_policy():
    h = users.hash_password("correct horse battery")
    assert h != "correct horse battery" and h.startswith("$2")
    assert users.verify_password("correct horse battery", h)
    assert not users.verify_password("wrong password!!", h)
    for bad in ("short", "x" * 80):
        with pytest.raises(ValueError):
            users.hash_password(bad)


def test_create_user_validation_and_roles(db):
    with session_scope() as s:
        u = users.create_user(s, "  Alice ", "Alice A", "long-enough-pw", "admin")
        assert u.username == "alice"
        with pytest.raises(ValueError):
            users.create_user(s, "alice", "Dup", "long-enough-pw", "analyst")
        with pytest.raises(ValueError):
            users.create_user(s, "bad name!", "X", "long-enough-pw", "analyst")
        with pytest.raises(ValueError):
            users.create_user(s, "bob", "Bob", "long-enough-pw", "superuser")


def test_permissions_matrix():
    assert users.can("analyst", "upload") and not users.can("analyst", "admin")
    assert users.can("reviewer", "review") and not users.can("reviewer", "upload")
    assert all(users.can("admin", p) for p in ("view", "upload", "review", "admin"))
    assert not users.can(None, "view") and not users.can("ghost", "view")


def test_credentials_only_include_active_users_and_never_plaintext(db):
    with session_scope() as s:
        users.create_user(s, "alice", "Alice", "long-enough-pw", "admin")
        users.create_user(s, "bob", "Bob", "long-enough-pw", "analyst")
        users.set_active(s, "bob", False, "alice")
    with session_scope() as s:
        creds = users.credentials(s)["usernames"]
        assert list(creds) == ["alice"]
        assert "long-enough-pw" not in creds["alice"]["password"]
        assert users.get_role(s, "alice") == "admin" and users.get_role(s, "bob") is None


def test_cannot_deactivate_last_admin(db):
    with session_scope() as s:
        users.create_user(s, "alice", "Alice", "long-enough-pw", "admin")
        with pytest.raises(ValueError):
            users.set_active(s, "alice", False, "alice")
        users.create_user(s, "carol", "Carol", "long-enough-pw", "admin")
        users.set_active(s, "alice", False, "carol")  # now allowed


def test_password_reset_changes_hash_and_is_audited(db):
    with session_scope() as s:
        users.create_user(s, "alice", "Alice", "long-enough-pw", "admin")
        users.set_password(s, "alice", "another-long-pw", "alice")
    with session_scope() as s:
        user = users.list_users(s)[0]
        assert users.verify_password("another-long-pw", user.password_hash)
        assert not users.verify_password("long-enough-pw", user.password_hash)
        assert "password_reset" in [a.action for a in s.scalars(select(AuditLog))]


# ---- export ---------------------------------------------------------------------------------
def test_csv_export_neutralises_formulas():
    df = pd.DataFrame({"a": ["=SUM(A1)", "+1", "-1", "@cmd", "safe"], "n": [1, 2, 3, 4, 5]})
    out = to_safe_csv(df).decode()
    assert "'=SUM(A1)" in out and "'+1" in out and "'-1" in out and "'@cmd" in out and "safe" in out
