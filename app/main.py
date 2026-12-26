"""Streamlit entry point: login gate, then role-based navigation.

Run:  streamlit run app/main.py
"""
from __future__ import annotations

import logging

import streamlit as st
import streamlit_authenticator as stauth
from sqlalchemy.exc import OperationalError
from streamlit_authenticator.utilities.exceptions import LoginError

import theme
from denial_agent import config
from denial_agent.auth import throttle, users
from denial_agent.db import repository
from denial_agent.db.session import init_db, session_scope

st.set_page_config(page_title=config.APP_NAME, page_icon=":material/health_and_safety:", layout="wide")
init_db()

with session_scope() as session:
    any_user = users.has_any_user(session)
    credentials = users.credentials(session)
    failures_before = throttle.seed(session, credentials)      # failed-attempt counts persist across sessions
    provider = repository.get_provider_name(session)

theme.inject_css()
st.logo(theme.logo_lockup_svg(provider), icon_image=theme.logo_mark_svg(), size="large")

if not any_user:
    left, right = st.columns([1.2, 1], gap="large")
    with left:
        theme.sign_in_hero(provider)
    with right:
        st.markdown('<div class="di-signin-title">Set up your first account</div>', unsafe_allow_html=True)
        st.warning("No user accounts exist yet. Create the first admin from a terminal in the project folder:")
        st.code('python scripts/create_user.py --username <name> --name "<Display Name>" --role admin', language="bash")
    st.stop()

authenticator = stauth.Authenticate(credentials, "denial_agent_auth", config.cookie_key(),
                                    cookie_expiry_days=1, auto_hash=False)

# The sign-in screen lives in a placeholder so it disappears completely once the user is authenticated.
gate = st.empty()
with gate.container():
    left, right = st.columns([1.2, 1], gap="large")
    with right:
        st.markdown('<div class="di-signin-title">Welcome back</div>'
                    '<div class="di-muted">Sign in to continue. Accounts are created by an administrator.</div>',
                    unsafe_allow_html=True)
        try:
            authenticator.login(location="main", fields={"Form name": "Sign in"},
                                max_login_attempts=throttle.MAX_FAILURES)
        except LoginError:                                      # too many wrong passwords for this username
            st.session_state["authentication_status"] = False
            st.session_state["_locked_notice"] = True
        finally:                                                # keep what the form counted, and audit it
            with session_scope() as session:
                throttle.record(session, credentials, failures_before)
    status = st.session_state.get("authentication_status")
    if status is not True:
        with left:
            theme.sign_in_hero(provider)
        with right:
            if st.session_state.pop("_locked_notice", False):
                st.error("Too many failed attempts for that account. Try again in {} minutes, or ask an administrator "
                         "to unlock it.".format(throttle.LOCKOUT_MINUTES))
            elif status is False:
                st.error("Username or password is incorrect.")
        st.stop()
gate.empty()

# The role always comes from the database, never from the cookie.
username = st.session_state["username"]
with session_scope() as session:
    role = users.get_role(session, username)
if role is None:
    st.error("This account is no longer active.")
    authenticator.logout("Sign out", location="main")
    st.stop()
st.session_state["role"] = role
if not st.session_state.get("_login_audited"):      # once per browser session, not on every rerun
    with session_scope() as session:
        repository.audit(session, username, "login", "role={}".format(role))
    st.session_state["_login_audited"] = True

with st.sidebar:
    theme.user_card(st.session_state.get("name", username), username, role)
    authenticator.logout("Sign out", location="sidebar")
    st.divider()
    theme.synthetic_notice()

pages = [
    st.Page("views/upload.py", title="Upload & validate", icon=theme.NAV_ICONS["upload"], default=True),
    st.Page("views/data_quality.py", title="Data quality", icon=theme.NAV_ICONS["quality"]),
    st.Page("views/classification.py", title="Classification", icon=theme.NAV_ICONS["classify"]),
    st.Page("views/root_cause.py", title="Root cause & actions", icon=theme.NAV_ICONS["rootcause"]),
    st.Page("views/worklist.py", title="Worklist", icon=theme.NAV_ICONS["worklist"]),
    st.Page("views/review.py", title="Review", icon=theme.NAV_ICONS["review"]),
    st.Page("views/analytics.py", title="Analytics", icon=theme.NAV_ICONS["analytics"]),
    st.Page("views/ai_summary.py", title="Executive summary", icon=theme.NAV_ICONS["summary"]),
]
if users.can(role, "admin"):
    pages.append(st.Page("views/admin.py", title="Admin", icon=theme.NAV_ICONS["admin"]))
try:
    st.navigation(pages).run()
except OperationalError:                 # e.g. "database is locked" while someone else is writing
    logging.getLogger("denial_agent").exception("database error on a page")
    st.error("The database is busy or unavailable right now. Wait a moment and try again; if it keeps happening, tell an administrator.")
