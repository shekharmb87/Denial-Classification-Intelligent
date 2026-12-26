"""Review workflow and audit: the state machine, who may do what, permanence of history, and the audit viewer."""
from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DatabaseError

from denial_agent.auth import users
from denial_agent import auditing
from denial_agent.db import repository
from denial_agent.db.models import AuditLog, Recommendation, ReviewDecision
from denial_agent.db.session import session_scope
from denial_agent.prioritization import service as pz
from denial_agent.review import service as rv
from denial_agent.review import workflow as wf
from denial_agent.rootcause import service as rc

from test_prioritization import AS_OF, _batch

PASSWORD = "correct-horse-battery"


@pytest.fixture
def team(db):
    with session_scope() as s:
        for name, role in (("alice", "admin"), ("ana", "analyst"), ("ann", "analyst"), ("rita", "reviewer"), ("ron", "reviewer")):
            users.create_user(s, name, name.title(), PASSWORD, role)


def _step(batch_id, kind_needs_review=True):
    """A recommendation id for a step that does (or does not) need review."""
    with session_scope() as s:
        run, df = rv.queue_df(s, batch_id)
    pick = df[df["needs_review"] == kind_needs_review]
    assert not pick.empty, "scenario has no such step"
    return int(pick.iloc[0]["rec_id"])


@pytest.fixture
def case(team):
    batch_id = _batch()                      # analysed by 'ana' (see test_prioritization._batch)
    return batch_id


def act(rec_id, action, actor, comment="", expected=None, attested=False):
    with session_scope() as s:
        return rv.apply_action(s, rec_id, action, actor, comment, expected_status=expected, attested=attested)


def status(rec_id):
    with session_scope() as s:
        return s.get(Recommendation, rec_id).review_status


# ---- pure rules --------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind, draft, expected", [("appeal", True, True), ("resubmit", True, True), ("appeal", False, True),
                                                   ("gather", True, True), ("verify", False, False), ("map", False, False)])
def test_which_steps_need_a_reviewer(kind, draft, expected):
    assert wf.requires_review(kind, draft) is expected


def test_every_status_and_action_in_the_diagram_resolves_as_documented():
    table = {(wf.PENDING, "approve"): wf.APPROVED, (wf.PENDING, "request_info"): wf.INFO_NEEDED, (wf.PENDING, "reject"): wf.REJECTED,
             (wf.INFO_NEEDED, "resubmit"): wf.PENDING, (wf.INFO_NEEDED, "reject"): wf.REJECTED, (wf.APPROVED, "mark_done"): wf.DONE,
             (wf.APPROVED, "revoke"): wf.PENDING, (wf.REJECTED, "reopen"): wf.PENDING, (wf.PENDING, "mark_done"): wf.DONE}
    for (status_, action), target in table.items():
        assert wf.resolve(status_, action, needs_review=False).target == target


def test_a_step_that_needs_review_cannot_skip_approval():
    with pytest.raises(wf.NeedsReview):
        wf.resolve(wf.PENDING, "mark_done", needs_review=True)
    assert wf.resolve(wf.APPROVED, "mark_done", needs_review=True).target == wf.DONE


@pytest.mark.parametrize("status_, action", [
    (wf.DONE, "approve"), (wf.DONE, "reopen"), (wf.DONE, "mark_done"), (wf.APPROVED, "approve"), (wf.APPROVED, "reject"),
    (wf.REJECTED, "approve"), (wf.REJECTED, "mark_done"), (wf.PENDING, "resubmit"), (wf.PENDING, "revoke"), (wf.INFO_NEEDED, "approve")])
def test_impossible_transitions_are_refused(status_, action):
    with pytest.raises(wf.InvalidTransition):
        wf.resolve(status_, action, needs_review=False)
    with pytest.raises(wf.InvalidTransition):
        wf.resolve(status_, "teleport", needs_review=False)


def test_done_is_terminal():
    assert wf.available_actions(wf.DONE, True, "admin") == []
    assert wf.available_actions(wf.DONE, False, "reviewer") == []


def test_available_actions_follow_the_role():
    names = lambda st_, nr, role: [t.action for t in wf.available_actions(st_, nr, role)]            # noqa: E731
    assert names(wf.PENDING, True, "reviewer") == ["approve", "request_info", "reject"]
    assert names(wf.PENDING, True, "analyst") == []                                  # an analyst cannot approve, and cannot skip review
    assert names(wf.PENDING, False, "analyst") == ["mark_done"]
    assert names(wf.APPROVED, True, "analyst") == ["mark_done"] and names(wf.APPROVED, True, "reviewer") == ["revoke"]
    assert names(wf.INFO_NEEDED, True, "analyst") == ["resubmit"]
    assert set(names(wf.PENDING, True, "admin")) == {"approve", "request_info", "reject"}
    assert names(wf.PENDING, True, None) == [] and names(wf.PENDING, True, "stranger") == []


def test_comment_rules():
    assert wf.comment_required(wf.TRANSITIONS["reject"], False) and wf.comment_required(wf.TRANSITIONS["request_info"], False)
    assert not wf.comment_required(wf.TRANSITIONS["approve"], True)
    assert wf.comment_required(wf.TRANSITIONS["mark_done"], True) and not wf.comment_required(wf.TRANSITIONS["mark_done"], False)


# ---- the queue ---------------------------------------------------------------------------------------
def test_the_queue_lists_every_step_pending_with_the_review_flag(case):
    with session_scope() as s:
        run, df = rv.queue_df(s, case)
        n_recs = s.scalar(select(func.count()).select_from(Recommendation))
    assert run is not None and len(df) == n_recs and n_recs > 0
    assert set(df["status"]) == {wf.PENDING} and df["needs_review"].any() and (~df["needs_review"]).any()
    assert not (df[df["kind"].isin(["appeal", "resubmit"])]["needs_review"] == False).any()          # noqa: E712
    assert (df["draft_only"] <= df["needs_review"]).all()                               # every draft-only step needs review
    counts = rv.status_counts(df)
    assert counts["needs_review_now"] == int(df["needs_review"].sum()) and counts[wf.PENDING] == len(df)


def test_the_queue_follows_worklist_order_when_there_is_one(case):
    with session_scope() as s:
        pz.build_worklist(s, case, "ana")
        _, df = rv.queue_df(s, case)
    ranked = df.dropna(subset=["rank"])
    assert not ranked.empty and list(ranked["rank"]) == sorted(ranked["rank"])
    assert (df["lane"] != "").any()


def test_the_queue_for_an_unanalysed_batch_is_empty(team):
    from denial_agent.ingestion import service as ingest
    from conftest import prepare
    from test_prioritization import _line
    with session_scope() as s:
        batch_id = ingest.commit_batch(s, prepare([_line("INV1", 100)]), "ana").id
        run, df = rv.queue_df(s, batch_id)
    assert run is None and df.empty


# ---- acting ------------------------------------------------------------------------------------------
def test_approval_needs_a_reviewer_the_attestation_and_records_who_and_when(case):
    rec = _step(case)
    with pytest.raises(rv.NotAllowed, match="role"):
        act(rec, "approve", "ana", attested=True)                                    # analysts cannot approve
    with pytest.raises(rv.NotAllowed, match="reviewed the evidence"):
        act(rec, "approve", "rita")                                                   # no attestation
    assert status(rec) == wf.PENDING
    d = act(rec, "approve", "rita", "Evidence checked against the remittance.", attested=True)
    assert status(rec) == wf.APPROVED
    assert (d.actor, d.actor_role, d.from_status, d.to_status, d.attested) == ("rita", "reviewer", "pending", "approved", True)
    with session_scope() as s:
        hist = rv.history(s, rec)
        assert [h["action"] for h in hist] == ["Approve"] and hist[0]["comment"].startswith("Evidence checked")
        assert "review_approve" in [a.action for a in s.scalars(select(AuditLog))]


def test_draft_steps_cannot_be_done_before_approval_and_need_a_note_after(case):
    rec = _step(case)
    with pytest.raises(wf.NeedsReview):
        act(rec, "mark_done", "ana")
    act(rec, "approve", "rita", attested=True)
    with pytest.raises(rv.CommentRequired):
        act(rec, "mark_done", "ana")
    act(rec, "mark_done", "ana", "Appeal letter sent via the payer portal, ref 123.")
    assert status(rec) == wf.DONE
    with pytest.raises(wf.InvalidTransition):
        act(rec, "mark_done", "ana", "again")


def test_a_reviewer_cannot_do_the_work_and_an_analyst_cannot_review(case):
    rec = _step(case)
    act(rec, "approve", "rita", attested=True)
    with pytest.raises(rv.NotAllowed):
        act(rec, "mark_done", "rita", "I sent it")
    plain = _step(case, kind_needs_review=False)
    with pytest.raises(rv.NotAllowed):
        act(plain, "reject", "ann", "no")


def test_steps_that_need_no_review_can_be_done_directly(case):
    plain = _step(case, kind_needs_review=False)
    act(plain, "mark_done", "ana")
    assert status(plain) == wf.DONE


def test_the_person_who_ran_the_analysis_cannot_approve_it_unless_an_admin_allows_it(case):
    with session_scope() as s:
        rc.run_analysis(s, case, "alice", as_of=AS_OF)                              # the admin ran the current analysis
    first, second = _step(case), None
    with pytest.raises(rv.NotAllowed, match="ran this analysis"):
        act(first, "approve", "alice", attested=True)
    assert status(first) == wf.PENDING
    act(first, "approve", "rita", attested=True)                                    # a different person can
    with session_scope() as s:
        _, df = rv.queue_df(s, case)
    second = int(df[(df["status"] == wf.PENDING) & df["needs_review"]].iloc[0]["rec_id"])
    with session_scope() as s:
        rv.set_separate_duties(s, False, "alice")
        assert rv.separate_duties(s) is False
    act(second, "approve", "alice", attested=True)                                  # allowed once the setting is off
    assert status(second) == wf.APPROVED


def test_rejecting_and_asking_for_information_need_a_reason(case):
    rec = _step(case)
    for action in ("reject", "request_info"):
        with pytest.raises(rv.CommentRequired):
            act(rec, action, "rita", "   ")
    act(rec, "request_info", "rita", "Please attach the authorization letter.")
    assert status(rec) == wf.INFO_NEEDED
    with pytest.raises(rv.CommentRequired):
        act(rec, "resubmit", "ana")
    act(rec, "resubmit", "ana", "Letter attached to the claim file.")
    assert status(rec) == wf.PENDING
    act(rec, "reject", "rita", "Not supported by the evidence.")
    act(rec, "reopen", "ron", "Reconsidering after the payer called back.")
    assert status(rec) == wf.PENDING
    with session_scope() as s:
        assert [h["action"] for h in rv.history(s, rec)] == [
            "Ask for more information", "Send back for review", "Reject", "Reopen for review"]


def test_approval_can_be_withdrawn_before_the_work_is_done(case):
    rec = _step(case)
    act(rec, "approve", "rita", attested=True)
    act(rec, "revoke", "ron", "New denial letter changes the picture.")
    assert status(rec) == wf.PENDING
    with pytest.raises(wf.NeedsReview):
        act(rec, "mark_done", "ana", "x")


def test_a_stale_screen_cannot_overwrite_a_newer_decision(case):
    rec = _step(case)
    act(rec, "approve", "rita", attested=True)
    with pytest.raises(rv.Conflict):
        act(rec, "reject", "ron", "I still saw it pending", expected="pending")
    assert status(rec) == wf.APPROVED


def test_steps_from_an_older_analysis_cannot_be_decided(case):
    rec = _step(case)
    with session_scope() as s:
        rc.run_analysis(s, case, "ana", as_of=AS_OF)
    with pytest.raises(rv.StaleRun):
        act(rec, "approve", "rita", attested=True)


def test_inactive_and_unknown_accounts_cannot_act(case):
    rec = _step(case)
    with session_scope() as s:
        users.set_active(s, "rita", False, "alice")
    for who in ("rita", "ghost"):
        with pytest.raises(rv.NotAllowed, match="not active"):
            act(rec, "approve", who, attested=True)


def test_the_role_comes_from_the_database_not_the_caller(case):
    rec = _step(case)
    # there is no way to pass a role: an analyst's name always resolves to the analyst role
    with pytest.raises(rv.NotAllowed):
        act(rec, "approve", "ana", attested=True)
    assert "role" not in rv.apply_action.__code__.co_varnames[:rv.apply_action.__code__.co_argcount]


def test_comments_are_tidied_and_length_limited(case):
    rec = _step(case)
    with pytest.raises(ValueError, match="too long"):
        act(rec, "reject", "rita", "x" * (rv.MAX_COMMENT_LEN + 1))
    act(rec, "reject", "rita", "  needs \n\n  more   work ")
    with session_scope() as s:
        assert rv.history(s, rec)[0]["comment"] == "needs more work"


def test_unknown_steps_are_a_clear_error(case):
    with pytest.raises(ValueError, match="does not exist"):
        act(987654, "approve", "rita", attested=True)


def test_the_approval_notes_what_was_out_of_date_at_the_time(case):
    rec = _step(case)
    with session_scope() as s:
        repository.replace_payer_rules(s, pd.DataFrame(
            {"payer_name": ["Payer Alpha"], "payer_type": ["Commercial"], "timely_filing_days": [90], "appeal_days": [45],
             "source_note": ["x"]}), "alice")
    act(rec, "approve", "rita", attested=True)
    with session_scope() as s:
        assert any("Payer rules" in r for r in rv.history(s, rec)[0]["out_of_date_at_the_time"])


def test_decision_log_lists_everything_in_order(case):
    a, b = _step(case), _step(case, False)
    act(a, "approve", "rita", attested=True)
    act(b, "mark_done", "ana", "done")
    with session_scope() as s:
        log = rv.decision_log_df(s, case)
    assert list(log["action"]) == ["approve", "mark_done"] and list(log["by"]) == ["rita", "ana"]
    assert list(log["decision_id"]) == sorted(log["decision_id"])


# ---- permanence ----------------------------------------------------------------------------------------
def test_decisions_and_audit_entries_can_never_be_edited_or_deleted(case):
    rec = _step(case)
    act(rec, "approve", "rita", attested=True)
    for table in ("review_decision", "audit_log"):
        for sql in ("UPDATE {} SET id = id".format(table), "DELETE FROM {}".format(table)):
            with session_scope() as s:
                with pytest.raises(DatabaseError, match="append-only"):
                    s.execute(text(sql))
    with session_scope() as s:
        d = s.scalar(select(ReviewDecision))
        d.comment = "rewritten"
        with pytest.raises(DatabaseError, match="append-only"):
            s.flush()
        s.rollback()
    with session_scope() as s:
        assert s.scalar(select(ReviewDecision)).comment is None


def test_the_protection_is_installed_on_existing_databases_too(tmp_path):
    from denial_agent.db import session as db_session
    url = "sqlite:///" + (tmp_path / "old.db").as_posix()
    engine = db_session.make_engine(url)
    from denial_agent.db.models import Base
    Base.metadata.create_all(engine)                                         # an older database: tables but no triggers
    db_session.init_db(url)
    try:
        with session_scope() as s:
            s.add(AuditLog(username="x", action="a"))
        with session_scope() as s:
            with pytest.raises(DatabaseError, match="append-only"):
                s.execute(text("DELETE FROM audit_log"))
    finally:
        db_session._engine = None
        db_session._factory = None


# ---- audit viewer ----------------------------------------------------------------------------------------
def _seed_audit(s):
    for i, (user, action, detail) in enumerate([("ana", "upload_committed", "batch 1 file a.csv"), ("rita", "review_approve", "step 5 line 2"),
                                                ("rita", "login", "role=reviewer"), ("alice", "setting_changed", "ai_enabled=1"),
                                                ("ana", "export_downloaded", "worklist.csv (40 rows)"), ("ana", "login", "100%_sure")]):
        s.add(AuditLog(username=user, action=action, detail=detail, at=dt.datetime(2026, 12, 1 + i, 10, 0)))


def test_audit_query_filters_and_counts(db):
    with session_scope() as s:
        _seed_audit(s)
    with session_scope() as s:
        df, total = auditing.query(s)
        assert total == 6 and len(df) == 6 and list(df["id"]) == sorted(df["id"], reverse=True)       # newest first
        assert list(auditing.query(s, users=["rita"])[0]["action"]) == ["login", "review_approve"]
        assert auditing.query(s, actions=["login"])[1] == 2
        assert auditing.query(s, users=["ana"], actions=["login"])[1] == 1
        assert auditing.query(s, since=dt.date(2026, 12, 4))[1] == 3
        assert auditing.query(s, until=dt.date(2026, 12, 2))[1] == 2
        assert auditing.query(s, since=dt.date(2026, 12, 2), until=dt.date(2026, 12, 3))[1] == 2      # inclusive of the last day
        assert auditing.query(s, text="WORKLIST")[1] == 1                                             # case-insensitive
        assert auditing.query(s, text="step 5")[1] == 1
        assert auditing.query(s, text="nothing like this")[1] == 0
        limited, total = auditing.query(s, limit=2)
        assert len(limited) == 2 and total == 6


def test_audit_search_treats_wildcards_as_plain_text(db):
    with session_scope() as s:
        _seed_audit(s)
    with session_scope() as s:
        assert auditing.query(s, text="100%_sure")[1] == 1
        assert auditing.query(s, text="%")[1] == 1                    # a literal percent sign, not 'match everything'
        assert auditing.query(s, text="_")[1] >= 1 and auditing.query(s, text="'; DROP TABLE audit_log; --")[1] == 0
        assert auditing.query(s)[1] == 6


def test_distinct_users_and_actions_feed_the_filters(db):
    with session_scope() as s:
        _seed_audit(s)
    with session_scope() as s:
        assert auditing.distinct_users(s) == ["alice", "ana", "rita"] and "login" in auditing.distinct_actions(s)


def test_export_records_the_file_and_row_count_but_not_content(db):
    with session_scope() as s:
        repository.audit_export(s, "ana", "worklist.csv", 1234)
        entry = s.scalar(select(AuditLog).where(AuditLog.action == "export_downloaded"))
    assert entry.username == "ana" and entry.detail == "worklist.csv (1,234 rows)"
