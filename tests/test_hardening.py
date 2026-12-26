"""M8 hardening: sign-in throttling, patient-identifier screening of typed comments, upload guards, HTML escaping."""
from __future__ import annotations

import datetime as dt
import io
import sys
import zipfile
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import select
from streamlit.testing.v1 import AppTest

from denial_agent import config
from denial_agent.auth import throttle, users
from denial_agent.db.models import AuditLog, LoginThrottle
from denial_agent.db.session import session_scope
from denial_agent.ingestion import loader, phi
from denial_agent.review import service as rv

from test_review import act, _step, team, case  # noqa: F401  (fixtures)

APP = Path(__file__).resolve().parents[1] / "app"
PASSWORD = "correct-horse-battery"


def _creds(*names):
    return {"usernames": {n: {"password": "x"} for n in names}}


def audit_actions():
    with session_scope() as s:
        return [(a.username, a.action) for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]


# ---- throttle: the logic -----------------------------------------------------------------------------
def fail(username, times=1):
    """Do what a wrong password does to the form's counters, then hand them to the throttle."""
    for _ in range(times):
        with session_scope() as s:
            creds = _creds(username)
            before = throttle.seed(s, creds)
            creds["usernames"][username]["failed_login_attempts"] = before[username] + 1
            throttle.record(s, creds, before)


def test_a_few_failures_do_not_lock(db):
    fail("bob", throttle.MAX_FAILURES - 1)
    with session_scope() as s:
        assert throttle.current_failures(s, "bob") == throttle.MAX_FAILURES - 1
        assert not throttle.is_locked(s, "bob")


def test_the_fifth_failure_locks_and_is_audited(db):
    fail("bob", throttle.MAX_FAILURES)
    with session_scope() as s:
        assert throttle.is_locked(s, "bob")
        assert 1 <= throttle.minutes_left(s, "bob") <= throttle.LOCKOUT_MINUTES
    actions = audit_actions()
    assert actions.count(("bob", "login_failed")) == throttle.MAX_FAILURES
    assert actions.count(("bob", "login_locked")) == 1


def test_the_lock_expires_by_itself(db):
    fail("bob", throttle.MAX_FAILURES)
    later = dt.datetime.utcnow() + dt.timedelta(minutes=throttle.LOCKOUT_MINUTES, seconds=1)
    with session_scope() as s:
        assert throttle.is_locked(s, "bob")
        assert not throttle.is_locked(s, "bob", now=later)
        assert throttle.current_failures(s, "bob", now=later) == 0
        assert throttle.minutes_left(s, "bob", now=later) == 0


def test_a_failure_after_the_lock_expired_starts_a_fresh_count(db):
    fail("bob", throttle.MAX_FAILURES)
    with session_scope() as s:
        s.get(LoginThrottle, "bob").last_failure_at -= dt.timedelta(minutes=throttle.LOCKOUT_MINUTES + 1)
    fail("bob")
    with session_scope() as s:
        assert throttle.current_failures(s, "bob") == 1
        assert not throttle.is_locked(s, "bob")


def test_a_good_sign_in_resets_the_count(db):
    fail("bob", 3)
    with session_scope() as s:
        creds = _creds("bob")
        before = throttle.seed(s, creds)
        assert before == {"bob": 3}
        creds["usernames"]["bob"]["failed_login_attempts"] = 0          # what the form does on success
        throttle.record(s, creds, before)
    with session_scope() as s:
        assert throttle.current_failures(s, "bob") == 0


def test_seed_hands_the_form_the_stored_counts(db):
    fail("bob", 2)
    with session_scope() as s:
        creds = _creds("bob", "amy")
        throttle.seed(s, creds)
    assert creds["usernames"]["bob"]["failed_login_attempts"] == 2
    assert creds["usernames"]["amy"]["failed_login_attempts"] == 0


def test_counts_are_per_user(db):
    fail("bob", throttle.MAX_FAILURES)
    with session_scope() as s:
        assert throttle.is_locked(s, "bob") and not throttle.is_locked(s, "amy")


def test_an_unchanged_attempt_writes_nothing(db):
    with session_scope() as s:
        creds = _creds("bob")
        before = throttle.seed(s, creds)
        assert throttle.record(s, creds, before) == []
    assert audit_actions() == []


def test_admin_can_lift_a_lock_and_it_is_audited(db):
    fail("bob", throttle.MAX_FAILURES)
    with session_scope() as s:
        assert throttle.clear(s, "bob", "alice") is True
        assert throttle.clear(s, "bob", "alice") is False               # nothing left to clear
        assert not throttle.is_locked(s, "bob")
    assert ("alice", "login_unlocked") in audit_actions()


def test_a_password_reset_lifts_the_lock(db):
    with session_scope() as s:
        users.create_user(s, "bob", "Bob", PASSWORD, "analyst")
    fail("bob", throttle.MAX_FAILURES)
    with session_scope() as s:
        users.set_password(s, "bob", "another-long-password", "alice")
    with session_scope() as s:
        assert not throttle.is_locked(s, "bob")


def test_locked_users_lists_only_locked_accounts(db):
    with session_scope() as s:
        users.create_user(s, "bob", "Bob", PASSWORD, "analyst")
        users.create_user(s, "amy", "Amy", PASSWORD, "analyst")
    fail("bob", throttle.MAX_FAILURES)
    fail("amy", 1)
    with session_scope() as s:
        assert throttle.locked_users(s) == ["bob"]


# ---- throttle: through the real sign-in form ---------------------------------------------------------
def _attempt(at, username, password):
    at.text_input[0].set_value(username)
    at.text_input[1].set_value(password)
    at.button[0].click()
    return at.run()


@pytest.fixture
def signin(db):
    with session_scope() as s:
        users.create_user(s, "alice", "Alice Admin", PASSWORD, "admin")
    return AppTest.from_file(str(APP / "main.py"), default_timeout=60).run()


def test_wrong_passwords_are_audited_and_the_account_then_locks(signin):
    at = signin
    for _ in range(throttle.MAX_FAILURES):
        at = _attempt(at, "alice", "not-the-password")
        assert not at.exception
    actions = audit_actions()
    assert actions.count(("alice", "login_failed")) == throttle.MAX_FAILURES
    assert ("alice", "login_locked") in actions
    # even the right password is refused while locked, and the person is told why
    at = _attempt(at, "alice", PASSWORD)
    assert not at.exception
    assert at.session_state["authentication_status"] is not True
    assert any("Too many failed attempts" in e.value for e in at.error)
    assert ("alice", "login") not in audit_actions()


def test_the_lock_survives_a_brand_new_session(signin):
    at = signin
    for _ in range(throttle.MAX_FAILURES):
        at = _attempt(at, "alice", "nope-nope-nope")
    fresh = AppTest.from_file(str(APP / "main.py"), default_timeout=60).run()      # e.g. a new browser tab
    fresh = _attempt(fresh, "alice", PASSWORD)
    assert fresh.session_state["authentication_status"] is not True


def test_a_good_password_signs_in_and_clears_earlier_failures(signin):
    at = _attempt(signin, "alice", "nope-nope-nope")
    at = _attempt(at, "alice", PASSWORD)
    assert at.session_state["authentication_status"] is True
    with session_scope() as s:
        assert throttle.current_failures(s, "alice") == 0


def test_unknown_usernames_are_not_tracked(signin):
    at = signin
    for _ in range(throttle.MAX_FAILURES + 1):
        at = _attempt(at, "nobody", "nope-nope-nope")
        assert not at.exception
    with session_scope() as s:
        assert s.scalars(select(LoginThrottle)).all() == []
    assert not any(a == "login_failed" for _u, a in audit_actions())


# ---- typed comments are screened for patient identifiers ---------------------------------------------
@pytest.mark.parametrize("text", ["Patient SSN 123-45-6789 on file", "call her on 555-123-4567", "mail jo.smith@example.com",
                                  "MRN 00123456 was wrong", "DOB 04/12/1980", "Member ID: ABC12345 not found", "see Mrs. Jones"])
def test_comments_with_identifiers_are_flagged(text):
    assert phi.find_identifier_in_comment(text)


@pytest.mark.parametrize("text", ["Member ID missing from the claim", "Waiting on the payer to confirm the auth number",
                                  "Filed the appeal on 2026-12-01", "Checked eligibility; coverage ended before service",
                                  "Needs a DOB check", "Called payer, reference 9 of 10 steps done"])
def test_ordinary_comments_pass(text):
    assert phi.find_identifier_in_comment(text) is None


def test_the_review_service_refuses_a_comment_with_an_identifier_and_saves_nothing(case):
    rec = _step(case, kind_needs_review=False)
    with pytest.raises(rv.UnsafeComment):
        act(rec, "mark_done", "ana", "Called on 555-123-4567")
    from test_review import status
    assert status(rec) == "pending"
    act(rec, "mark_done", "ana", "Called the payer; auth confirmed")           # a clean comment is fine
    assert status(rec) == "done"


# ---- upload guards -----------------------------------------------------------------------------------
def _csv(rows):
    return pd.DataFrame({"a": [str(i) for i in range(rows)]}).to_csv(index=False).encode()


def test_csv_over_the_row_limit_is_refused_without_reading_it_all(monkeypatch):
    monkeypatch.setattr(config, "MAX_UPLOAD_ROWS", 5)
    with pytest.raises(loader.LoadError, match="more than 5"):
        loader.load_raw("x.csv", _csv(6))
    assert len(loader.load_raw("x.csv", _csv(5))) == 5                 # exactly at the limit is allowed


def test_excel_over_the_row_limit_is_refused(monkeypatch):
    buf = io.BytesIO()
    pd.DataFrame({"a": [str(i) for i in range(8)]}).to_excel(buf, index=False)
    monkeypatch.setattr(config, "MAX_UPLOAD_ROWS", 5)
    with pytest.raises(loader.LoadError, match="more than 5"):
        loader.load_raw("x.xlsx", buf.getvalue())


def test_a_file_that_is_not_really_an_xlsx_is_refused():
    with pytest.raises(loader.LoadError, match="not a valid Excel"):
        loader.load_raw("x.xlsx", b"this is not a zip")
    with pytest.raises(loader.LoadError):
        loader.excel_sheet_names(b"this is not a zip")


def test_a_zip_bomb_is_refused_before_any_parser_sees_it(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", "0" * 5_000_000)         # ~5 MB of zeros compresses to a few KB
    assert len(buf.getvalue()) < 50_000
    monkeypatch.setattr(config, "MAX_XLSX_EXPANDED_MB", 1)
    with pytest.raises(loader.LoadError, match="expands to more than 1 MB"):
        loader.load_raw("x.xlsx", buf.getvalue())
    with pytest.raises(loader.LoadError, match="expands to more than 1 MB"):
        loader.excel_sheet_names(buf.getvalue())


def test_a_normal_workbook_still_opens():
    buf = io.BytesIO()
    pd.DataFrame({"a": ["1", "2"]}).to_excel(buf, index=False)
    assert loader.excel_sheet_names(buf.getvalue()) == ["Sheet1"]
    assert len(loader.load_raw("x.xlsx", buf.getvalue())) == 2


# ---- HTML built from data is escaped -----------------------------------------------------------------
@pytest.fixture
def theme():
    sys.path.insert(0, str(APP))
    try:
        import theme as t
        yield t
    finally:
        sys.path.remove(str(APP))


EVIL = '<img src=x onerror="alert(1)">'


def test_theme_helpers_escape_every_dynamic_value(theme, monkeypatch):
    ev = theme.evidence_table([{"kind": "supports", "result": True, "label": EVIL, "actual": EVIL}])
    miss = theme.missing_list([{"type": "field", "label": EVIL, "why": EVIL}, {"type": "policy", "label": EVIL, "why": EVIL},
                               {"type": "other", "label": EVIL, "why": ""}])
    card = theme.action_card(1, {"owner": EVIL, "kind": EVIL, "draft_only": True, "source": "mapping", "label": EVIL,
                                 "detail": EVIL, "rationale": EVIL})
    pill = theme.status_pill(EVIL)
    for out in (ev, miss, card, pill):
        assert "<img" not in out and "&lt;img" in out
    written = []
    monkeypatch.setattr(theme.st, "markdown", lambda body, **_kw: written.append(body))
    theme.user_card(EVIL, "bob", "admin")
    theme.page_banner("upload", EVIL, EVIL)
    theme.sign_in_hero(EVIL)
    assert written and all("<img" not in w for w in written)


# ---- cached page reads never go stale ----------------------------------------------------------------
from denial_agent import dataversion  # noqa: E402
from denial_agent.classification import service as classify  # noqa: E402
from denial_agent.prioritization import service as pz  # noqa: E402
from denial_agent.rootcause import service as rc  # noqa: E402
from conftest import prepare  # noqa: E402
from denial_agent.ingestion import service as ingest  # noqa: E402
from test_prioritization import AS_OF, _batch, _line  # noqa: E402


@pytest.fixture
def cached():
    sys.path.insert(0, str(APP))
    try:
        import cached as c
        c.classified.clear(), c.line_results.clear(), c.missing_info.clear(), c.recommendations.clear()
        c.worklist.clear(), c.review_queue.clear(), c.analytics_frame.clear()
        yield c
    finally:
        sys.path.remove(str(APP))


def token(batch_id):
    with session_scope() as s:
        return dataversion.batch_token(s, batch_id)


def test_the_token_is_stable_until_something_the_results_depend_on_changes(case):
    t0 = token(case)
    assert token(case) == t0
    with session_scope() as s:
        rc.run_analysis(s, case, "ana", as_of=AS_OF)               # a new analysis
    t1 = token(case)
    assert t1 != t0
    with session_scope() as s:
        pz.build_worklist(s, case, "ana")                          # a new ranking
    t2 = token(case)
    assert t2 != t1
    rec = _step(case, kind_needs_review=False)
    act(rec, "mark_done", "ana", "Handled by phone")                 # a review decision
    t3 = token(case)
    assert t3 != t2
    with session_scope() as s:
        classify.classify_batch(s, case, "ana")                    # re-classification
    assert token(case) != t3


def test_tokens_of_different_batches_are_independent(case):
    with session_scope() as s:
        other = ingest.commit_batch(s, prepare([_line("OTHER1", 900, "2027-03-01")]), "ana").id
        classify.classify_batch(s, other, "ana")
    before, other_before = token(case), token(other)
    with session_scope() as s:
        rc.run_analysis(s, other, "ana", as_of=AS_OF)
    assert token(case) == before
    assert token(other) != other_before


def test_a_cached_review_queue_reflects_a_new_decision_at_once(case, cached):
    def snapshot():
        with session_scope() as s:
            key = cached.token(s, case)
        return cached.review_queue(key, case)

    rec = _step(case, kind_needs_review=False)
    before = snapshot()
    assert before.loc[before["rec_id"] == rec, "status"].iloc[0] == "pending"
    assert snapshot().equals(before)                                  # a repeat read is served from the cache
    act(rec, "mark_done", "ana", "Handled by phone")
    after = snapshot()
    assert after.loc[after["rec_id"] == rec, "status"].iloc[0] == "done"


def test_cached_frames_equal_the_uncached_ones(case, cached):
    with session_scope() as s:
        res = pz.build_worklist(s, case, "ana")
        run = rc.latest_run(s, case)
        key = cached.token(s, case)
        direct = {"worklist": pz.worklist_df(s, res.run_id), "results": rc.line_results_df(s, run.id),
                  "recs": rc.recommendations_df(s, run.id), "classified": classify.classified_lines_df(s, case)}
    key = key[:2] + (token(case),)                                    # the build above changed the token
    pd.testing.assert_frame_equal(cached.worklist(key, case, res.run_id), direct["worklist"])
    pd.testing.assert_frame_equal(cached.line_results(key, case, run.id), direct["results"])
    pd.testing.assert_frame_equal(cached.recommendations(key, case, run.id), direct["recs"])
    pd.testing.assert_frame_equal(cached.classified(key, case), direct["classified"])


def test_two_databases_never_share_cache_entries(tmp_path, cached):
    from denial_agent.db import session as db_session
    keys = []
    for name in ("one.db", "two.db"):
        db_session.init_db("sqlite:///" + (tmp_path / name).as_posix())
        keys.append(cached.db_key())
    db_session._engine = None
    db_session._factory = None
    assert keys[0] != keys[1]


# ---- the setup check ---------------------------------------------------------------------------------
def test_setup_check_reports_state_and_never_prints_a_secret(tmp_path, monkeypatch, capsys):
    import importlib.util
    from denial_agent.db import session as db_session
    db_file = tmp_path / "check.db"
    monkeypatch.setenv("DENIAL_DB_PATH", str(db_file))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-this-must-never-be-printed")
    db_session.init_db("sqlite:///" + db_file.as_posix())
    with session_scope() as s:
        users.create_user(s, "alice", "Alice", PASSWORD, "admin")
    spec = importlib.util.spec_from_file_location("check_setup", Path(__file__).resolve().parents[1] / "scripts" / "check_setup.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    code = mod.main()
    out = capsys.readouterr().out
    db_session._engine = None
    db_session._factory = None
    assert code == 0
    assert "1 active admin(s)" in out and "audit log and review decisions are append-only" in out
    assert "sk-ant" not in out and "this-must-never" not in out
    assert "ANTHROPIC_API_KEY is set" in out


def test_setup_check_fails_when_there_is_no_admin(tmp_path, monkeypatch, capsys):
    import importlib.util
    from denial_agent.db import session as db_session
    db_file = tmp_path / "empty.db"
    monkeypatch.setenv("DENIAL_DB_PATH", str(db_file))
    db_session.init_db("sqlite:///" + db_file.as_posix())
    spec = importlib.util.spec_from_file_location("check_setup2", Path(__file__).resolve().parents[1] / "scripts" / "check_setup.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    code = mod.main()
    out = capsys.readouterr().out
    db_session._engine = None
    db_session._factory = None
    assert code == 1 and "0 active admin(s)" in out


# ---- uploaded text is never read as Markdown ---------------------------------------------------------
import re  # noqa: E402

MD_ATTACKS = ["![x](https://evil.example/p.png?id=1)", "[click](https://evil.example)", "**bold** and _it_", "$$\\text{x}$$",
              ":red[coloured]", "<img src=x onerror=alert(1)>", "line one\n\nline two ![](https://evil.example/q.png)",
              "https://evil.example/auto", "# heading", "| a | b |", "`code`", "Aetna & Sons"]


@pytest.fixture
def uic():
    sys.path.insert(0, str(APP))
    try:
        import ui_common as u
        yield u
    finally:
        sys.path.remove(str(APP))


@pytest.mark.parametrize("attack", MD_ATTACKS)
def test_md_escape_leaves_no_markdown_syntax_and_reads_the_same(uic, attack):
    out = uic.md_escape(attack)
    without_escapes = re.sub(r"\\.", "", out)                       # drop every escaped pair
    assert not re.search(r"[!-/:-@\[-`{-~]", without_escapes), out  # nothing syntactic is left unescaped
    assert re.sub(r"\\(.)", r"\1", out) == " ".join(attack.split())  # and the visible text is unchanged
    assert "\n" not in out


@pytest.mark.parametrize("attack", MD_ATTACKS)
def test_md_safe_breaks_links_images_and_html_but_keeps_emphasis(uic, attack):
    out = uic.md_safe(attack)
    assert not re.search(r"(?<!\\)[\[\]<>!]", out)
    if "**bold**" in attack:
        assert "**bold**" in out and "_it_" in out


@pytest.mark.parametrize("attack", MD_ATTACKS)
def test_html_helpers_collapse_whitespace_so_a_value_cannot_end_the_html_block(theme, attack):
    assert "\n" not in theme.esc(attack)
    out = theme.evidence_table([{"kind": "supports", "result": True, "label": attack, "actual": attack}])
    assert "\n\n" not in out and "<img" not in out and "<script" not in out


def test_the_root_cause_page_shows_a_hostile_payer_name_as_plain_text(db):
    from test_ui_smoke import RC_MAPPING, _classification_setup, _rc_page
    from denial_agent.classification import service as classification_service
    evil = "![x](https://evil.example/p.png) [pay](https://evil.example/pay)"
    with session_scope() as s:
        users.create_user(s, "ana", "Ana", PASSWORD, "analyst")
    from conftest import base_row
    batch_id = _classification_setup([base_row(carc="197", auth_required_flag="Y", auth_number="", payer_name=evil)], RC_MAPPING)
    with session_scope() as s:
        classification_service.classify_batch(s, batch_id, "ana")
    at = _rc_page().run()
    next(b for b in at.button if b.label == "Run root-cause analysis").click().run()
    assert not at.exception
    shown = [m.value for m in at.markdown if "evil" in m.value and "line 1" in m.value]
    assert shown, "the payer name should appear on the page"
    for value in shown:
        assert not re.search(r"(?<!\\)\]\(", value), "unescaped link syntax in: " + value        # a real link/image contains ](
        assert not re.search(r"(?<!\\)!\[", value), "unescaped image syntax in: " + value
        assert "\\!\\[x\\]" in value                                                        # shown literally instead


# ---- a busy database gives a plain message, not a crash ----------------------------------------------
def test_a_database_error_on_a_page_shows_a_plain_message(signin, monkeypatch):
    from sqlalchemy.exc import OperationalError
    at = _attempt(signin, "alice", PASSWORD)
    assert at.session_state["authentication_status"] is True and not at.exception

    def boom(*_a, **_k):
        raise OperationalError("select 1", {}, Exception("database is locked"))

    monkeypatch.setattr(sys.modules["theme"], "page_banner", boom)
    at = at.run()
    assert not at.exception
    assert any("database is busy" in e.value for e in at.error)
    assert not any("locked" in e.value or "select 1" in e.value for e in at.error)      # no internals shown
