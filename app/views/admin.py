from __future__ import annotations

import io

import pandas as pd
import streamlit as st
from sqlalchemy import select
import mapping_panel
from ui_common import current_user, require

from denial_agent import config
from denial_agent.auth import users
from denial_agent.db import repository
from denial_agent.db.models import AuditLog
from denial_agent.db.session import session_scope
from denial_agent.ingestion.schema import PAYER_TYPES

require("admin")
actor, _role = current_user()

st.title("Admin")
tab_rules, tab_map, tab_users, tab_audit = st.tabs(["Payer rules", "Denial categories", "Users", "Audit log"])

# ---- payer rules -------------------------------------------------------------------------
with tab_rules:
    st.caption("Timely-filing and appeal limits are **supplied by you**; the app never assumes them. "
               "A payer without a rule shows deadlines as Unknown unless the file carries its own.")
    with session_scope() as session:
        current = repository.payer_rules_df(session)

    edited = st.data_editor(
        current, num_rows="dynamic", hide_index=True, width="stretch", key="rules_editor",
        column_config={
            "payer_name": st.column_config.TextColumn("Payer name", required=True),
            "payer_type": st.column_config.SelectboxColumn("Payer type", options=[""] + list(PAYER_TYPES)),
            "timely_filing_days": st.column_config.NumberColumn("Timely filing (days from DOS)", min_value=1, step=1),
            "appeal_days": st.column_config.NumberColumn("Appeal window (days from denial)", min_value=1, step=1),
            "source_note": st.column_config.TextColumn("Source / note"),
        })
    if st.button("Save payer rules", type="primary"):
        try:
            with session_scope() as session:
                saved = repository.replace_payer_rules(session, edited, actor)
            st.success("Saved {} payer rule(s).".format(saved))
        except ValueError as exc:
            st.error(str(exc))

    st.markdown("**Or replace from a CSV** (columns: payer_name, payer_type, timely_filing_days, appeal_days, source_note)")
    rules_file = st.file_uploader("Payer rules CSV", type=["csv"], key="rules_csv")
    if rules_file is not None and st.button("Replace all rules with this CSV"):
        try:
            frame = pd.read_csv(io.BytesIO(rules_file.getvalue()), dtype={"payer_name": str, "payer_type": str,
                                                                          "source_note": str})
            with session_scope() as session:
                saved = repository.replace_payer_rules(session, frame, actor)
            st.success("Replaced with {} payer rule(s). Reload the page to see them in the table.".format(saved))
        except (ValueError, pd.errors.ParserError) as exc:
            st.error(str(exc))

# ---- denial categories -------------------------------------------------------------------
with tab_map:
    mapping_panel.render(actor)

# ---- users --------------------------------------------------------------------------------
with tab_users:
    with session_scope() as session:
        rows = [{"username": u.username, "name": u.display_name, "role": u.role, "active": u.active,
                 "created": u.created_at.strftime("%Y-%m-%d")} for u in users.list_users(session)]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    st.subheader("Create user")
    with st.form("create_user", clear_on_submit=True):
        new_username = st.text_input("Username (lowercase)")
        new_name = st.text_input("Display name")
        new_role = st.selectbox("Role", config.ROLES, index=0)
        new_password = st.text_input("Temporary password", type="password",
                                     help="At least {} characters.".format(users.MIN_PASSWORD_LEN))
        if st.form_submit_button("Create user"):
            try:
                with session_scope() as session:
                    users.create_user(session, new_username, new_name, new_password, new_role, actor)
                st.success("Created '{}'.".format(new_username.strip().lower()))
            except ValueError as exc:
                st.error(str(exc))

    st.subheader("Reset password / activate / deactivate")
    names = [r["username"] for r in rows]
    if names:
        target = st.selectbox("User", names, key="target_user")
        reset_pw = st.text_input("New password", type="password", key="reset_pw")
        b1, b2, b3 = st.columns(3)
        try:
            if b1.button("Reset password"):
                with session_scope() as session:
                    users.set_password(session, target, reset_pw, actor)
                st.success("Password reset for '{}'.".format(target))
            if b2.button("Deactivate"):
                with session_scope() as session:
                    users.set_active(session, target, False, actor)
                st.success("Deactivated '{}'.".format(target))
            if b3.button("Activate"):
                with session_scope() as session:
                    users.set_active(session, target, True, actor)
                st.success("Activated '{}'.".format(target))
        except ValueError as exc:
            st.error(str(exc))

# ---- audit --------------------------------------------------------------------------------
with tab_audit:
    with session_scope() as session:
        entries = session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(200)).all()
        log = pd.DataFrame([{"when (UTC)": e.at.strftime("%Y-%m-%d %H:%M:%S"), "user": e.username,
                             "action": e.action, "detail": e.detail} for e in entries])
    st.caption("Most recent 200 entries.")
    st.dataframe(log, hide_index=True, width="stretch")
