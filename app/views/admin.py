from __future__ import annotations

import io

import pandas as pd
import streamlit as st
import ai_admin
import mapping_panel
import theme
from ui_common import csv_download, current_user, require

from denial_agent import auditing, config
from denial_agent.auth import throttle, users
from denial_agent.db import repository
from denial_agent.db.session import session_scope
from denial_agent.ingestion.schema import PAYER_TYPES
from denial_agent.review import service as rv

require("admin")
actor, _role = current_user()

theme.page_banner("admin", "Admin", "Payer rules, provider enrollment, denial categories, branding, users and the audit log.")
tab_rules, tab_enrol, tab_map, tab_brand, tab_ai, tab_review, tab_users, tab_audit = st.tabs(
    ["Payer rules", "Provider enrollment", "Denial categories", "Branding", "AI", "Review", "Users", "Audit log"])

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

# ---- provider enrollment -------------------------------------------------------------------
with tab_enrol:
    st.caption("Which provider NPIs are enrolled / credentialed with which payer, **supplied by you**. Credentialing denials are "
               "judged against this list only, and only for payers that appear in it: a provider missing from a payer with no "
               "list here is treated as unknown, never as not enrolled. Provider data only; no patient information.")
    with session_scope() as session:
        enrolled = repository.provider_enrollment_df(session)
    if enrolled.empty:
        st.info("No enrollment list loaded. Credentialing denials will show enrollment as unknown.")
    else:
        per_payer = enrolled.groupby("payer_name").size().reset_index(name="enrolled NPIs")
        st.dataframe(per_payer, hide_index=True, width="stretch")
        csv_download("Download the current list (CSV)", enrolled, "provider_enrollment.csv", key="dl_enrol")
    st.markdown("**Replace the list from a CSV** (columns: payer_name, npi, note). Every NPI is checked; one bad row rejects the "
                "whole file so nothing is half-saved.")
    enrol_file = st.file_uploader("Provider enrollment CSV", type=["csv"], key="enrol_csv")
    if enrol_file is not None and st.button("Replace the enrollment list with this CSV"):
        try:
            frame = pd.read_csv(io.BytesIO(enrol_file.getvalue()), dtype=str, keep_default_na=False)
            with session_scope() as session:
                saved = repository.replace_provider_enrollment(session, frame, actor)
            st.success("Saved {:,} enrollment row(s). Re-run the root-cause analysis to use them.".format(saved))
        except (ValueError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            st.error(str(exc))

# ---- denial categories -------------------------------------------------------------------
with tab_map:
    mapping_panel.render(actor)

# ---- branding ----------------------------------------------------------------------------
with tab_brand:
    st.caption("The provider name appears in the sidebar logo and on the sign-in screen. Use your organisation's name; "
               "no logos are uploaded or sent anywhere.")
    with session_scope() as session:
        current_name = repository.get_provider_name(session)
    with st.form("branding"):
        new_name = st.text_input("Healthcare provider name", value=current_name, max_chars=config.MAX_PROVIDER_NAME_LEN)
        if st.form_submit_button("Save provider name", type="primary"):
            try:
                cleaned = repository.clean_provider_name(new_name)
                with session_scope() as session:
                    repository.set_setting(session, "provider_name", cleaned, actor)
                st.success("Saved. The new name shows on the next page load.")
            except ValueError as exc:
                st.error(str(exc))

# ---- AI explanations -------------------------------------------------------------------------
with tab_ai:
    ai_admin.render(actor)

# ---- review policy -----------------------------------------------------------------------------
with tab_review:
    with session_scope() as session:
        separate = rv.separate_duties(session)
    st.caption("Steps that draft an appeal or a corrected claim need a reviewer's approval before they can be marked done. "
               "Reviewers and admins can approve; analysts and admins carry the work out.")
    with st.form("review_policy"):
        want = st.checkbox("The person who ran an analysis cannot approve its steps (recommended)", value=separate,
                           help="A second person looks at every appeal or corrected-claim draft. Turn off only for a team of one.")
        if st.form_submit_button("Save", type="primary"):
            with session_scope() as session:
                rv.set_separate_duties(session, want, actor)
            st.success("Saved. Separation of duties is now {}.".format("on" if want else "off"))

# ---- users --------------------------------------------------------------------------------
with tab_users:
    with session_scope() as session:
        rows = [{"username": u.username, "name": u.display_name, "role": u.role, "active": u.active,
                 "locked": throttle.is_locked(session, u.username), "created": u.created_at.strftime("%Y-%m-%d")}
                for u in users.list_users(session)]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.caption("After {} wrong passwords in a row an account is locked for {} minutes (it unlocks itself). "
               "Failures and lock-outs are in the audit log.".format(throttle.MAX_FAILURES, throttle.LOCKOUT_MINUTES))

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

    st.subheader("Reset password / activate / deactivate / unlock")
    names = [r["username"] for r in rows]
    if names:
        target = st.selectbox("User", names, key="target_user")
        reset_pw = st.text_input("New password", type="password", key="reset_pw")
        b1, b2, b3, b4 = st.columns(4)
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
            if b4.button("Unlock"):
                with session_scope() as session:
                    cleared = throttle.clear(session, target, actor)
                st.success("Unlocked '{}'.".format(target) if cleared else "'{}' is not locked out.".format(target))
        except ValueError as exc:
            st.error(str(exc))

# ---- audit --------------------------------------------------------------------------------
with tab_audit:
    st.caption("Every sign-in, upload, run, decision, setting change and download is recorded here. Entries are never edited or "
               "removed (the database refuses), and downloads record the file name and row count, not the content.")
    with session_scope() as session:
        all_users, all_actions = auditing.distinct_users(session), auditing.distinct_actions(session)
    a1, a2, a3, a4 = st.columns([1.2, 1, 1, 1.2])
    since_until = a1.date_input("Dates", value=(), help="Leave empty for all dates.", key="aud_dates")
    pick_users = a2.multiselect("User", all_users, key="aud_users")
    pick_actions = a3.multiselect("Action", all_actions, key="aud_actions")
    text = a4.text_input("Search the detail", key="aud_text")
    since = until = None
    if isinstance(since_until, (tuple, list)) and len(since_until) == 2:
        since, until = since_until
    limit = st.select_slider("Rows to show", options=[200, 500, 1000, 5000], value=500, key="aud_limit")
    with session_scope() as session:
        log, total = auditing.query(session, pick_users, pick_actions, since, until, text, limit)
    st.caption("{:,} matching entr{}{}.".format(total, "y" if total == 1 else "ies",
                                                 "; showing the newest {:,}".format(len(log)) if total > len(log) else ""))
    st.dataframe(log, hide_index=True, width="stretch")
    csv_download("Download these entries (CSV)", log, "audit_log.csv", key="dl_audit")
