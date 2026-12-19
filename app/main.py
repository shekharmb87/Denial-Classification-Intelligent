"""Streamlit entry point: login gate, then role-based navigation.

Run:  streamlit run app/main.py
"""
from __future__ import annotations

import streamlit as st
import streamlit_authenticator as stauth

from denial_agent import config
from denial_agent.auth import users
from denial_agent.db.session import init_db, session_scope

st.set_page_config(page_title="Denial Intelligence Agent", page_icon="🩺", layout="wide")
init_db()

with session_scope() as session:
    any_user = users.has_any_user(session)
    credentials = users.credentials(session)

if not any_user:
    st.title("Denial Intelligence Agent")
    st.warning("No user accounts exist yet. Create the first admin from a terminal in the project folder:")
    st.code('python scripts/create_user.py --username <name> --name "<Display Name>" --role admin', language="bash")
    st.stop()

authenticator = stauth.Authenticate(credentials, "denial_agent_auth", config.cookie_key(),
                                    cookie_expiry_days=1, auto_hash=False)
authenticator.login(location="main", fields={"Form name": "Sign in to Denial Intelligence Agent"})
status = st.session_state.get("authentication_status")
if status is False:
    st.error("Username or password is incorrect.")
    st.stop()
if status is None:
    st.info("Please sign in. Accounts are created by an administrator.")
    st.stop()

# The role always comes from the database, never from the cookie.
username = st.session_state["username"]
with session_scope() as session:
    role = users.get_role(session, username)
if role is None:
    st.error("This account is no longer active.")
    authenticator.logout("Sign out", location="main")
    st.stop()
st.session_state["role"] = role

with st.sidebar:
    st.markdown("**{}**  \n`{}` · {}".format(st.session_state.get("name", username), username, role))
    authenticator.logout("Sign out", location="sidebar")
    st.divider()
    st.warning("Synthetic / de-identified data only. Do not upload patient information.")

pages = [
    st.Page("views/upload.py", title="Upload & validate", icon="📤", default=True),
    st.Page("views/data_quality.py", title="Data quality", icon="🧪"),
    st.Page("views/classification.py", title="Classification", icon="🏷️"),
]
if users.can(role, "admin"):
    pages.append(st.Page("views/admin.py", title="Admin", icon="⚙️"))
st.navigation(pages).run()
