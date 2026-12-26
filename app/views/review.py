from __future__ import annotations


import pandas as pd
import streamlit as st
import cached
import theme
from ui_common import csv_download, current_user, md_safe, md_escape, require, show_rows

from denial_agent.auth import users
from denial_agent.db import repository
from denial_agent.db.session import session_scope
from denial_agent.review import service as rv
from denial_agent.review import workflow as wf
from denial_agent.rootcause import service as rc

require("view")
username, role = current_user()

theme.page_banner("review", "Review", "A person checks every suggested step before it is acted on. Every decision is recorded.")
st.caption("Steps that draft an **appeal** or a **corrected claim** cannot be marked done until a reviewer approves them. "
           "'Done' means someone completed the work outside this tool: the tool never sends, files or appeals anything. "
           "Decisions are permanent entries with who, when and why; they can be followed by a later decision but never edited.")

with session_scope() as session:
    batches = repository.list_batches(session)
    options = {"#{} · {} · {:%Y-%m-%d %H:%M}".format(b.id, b.file_name, b.uploaded_at): b.id for b in batches}
if not batches:
    st.info("No batches loaded yet. Use **Upload & validate** first.")
    st.stop()

batch_id = options[st.selectbox("Batch", list(options))]
with session_scope() as session:
    run = rc.latest_run(session, batch_id)
    reasons = rc.staleness(session, run) if run else []
    separate = rv.separate_duties(session)
    key = cached.token(session, batch_id)
if run is None:
    st.info("This batch has not been analysed yet. Run the analysis on **Root cause & actions**; its suggested steps are reviewed here.")
    st.stop()
for reason in reasons:
    st.warning(reason + " Steps shown are from analysis run #{}; consider re-running the analysis.".format(run.id))

df = cached.review_queue(key, batch_id)
counts = rv.status_counts(df)
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Need a reviewer", "{:,}".format(counts["needs_review_now"]), help="Appeal and corrected-claim steps that are still pending.")
c2.metric("Approved, to do", "{:,}".format(counts[wf.APPROVED]))
c3.metric("More information needed", "{:,}".format(counts[wf.INFO_NEEDED]))
c4.metric("Rejected", "{:,}".format(counts[wf.REJECTED]))
c5.metric("Done", "{:,}".format(counts[wf.DONE]))
st.caption("Analysis run #{} · {:,} suggested step(s). {}".format(
    run.id, len(df), "The person who ran the analysis cannot approve its steps." if separate else
    "Separation of duties is off: the person who ran the analysis may approve its steps."))

tab_steps, tab_log = st.tabs(["Steps", "Decision log"])

SCOPES = {
    "Needs a reviewer": lambda d: d[(d["status"] == wf.PENDING) & d["needs_review"]],
    "More information needed": lambda d: d[d["status"] == wf.INFO_NEEDED],
    "Approved, to do": lambda d: d[d["status"] == wf.APPROVED],
    "Other pending": lambda d: d[(d["status"] == wf.PENDING) & ~d["needs_review"]],
    "Rejected": lambda d: d[d["status"] == wf.REJECTED],
    "Done": lambda d: d[d["status"] == wf.DONE],
    "All steps": lambda d: d,
}

with tab_steps:
    default = 0 if users.can(role, "review") else 2
    scope = st.radio("Show", list(SCOPES), index=default, horizontal=True)
    view = SCOPES[scope](df)
    st.caption("{:,} step(s), in worklist order where a worklist exists.".format(len(view)))
    table = view.drop(columns=["rec_id", "line_id", "status", "needs_review", "draft_only", "seq", "last_at"]).copy()
    show_rows(table, column_config={
        "outstanding_balance": st.column_config.NumberColumn("outstanding $", format="$%.2f"),
        "score": st.column_config.NumberColumn(format="%.1f"), "status_label": "status"})
    csv_download("Download these steps (CSV)", table, "review_steps.csv", key="dl_review_steps")

    st.divider()
    st.subheader("Act on a step")
    if view.empty:
        st.info("No steps in this view.")
    else:
        top = view.head(500)
        labels = {"{}{} · line {} · {} · {} ({})".format(
            "#{} · ".format(int(r.rank)) if pd.notna(r.rank) else "", r.invoice_number, r.line_number, r.cpt_hcpcs, r.step,
            r.status_label): int(r.rec_id) for r in top.itertuples()}
        if len(view) > len(top):
            st.caption("The picker lists the first 500 steps in this view; narrow the view to reach the rest.")
        rec_id = labels[st.selectbox("Step", list(labels))]
        row = top[top["rec_id"] == rec_id].iloc[0]
        with session_scope() as session:
            detail = rc.line_detail(session, run.id, int(row["line_id"]))
            hist = rv.history(session, rec_id)
        rec = next(r for r in detail["recommendations"] if r["id"] == rec_id)

        st.markdown("**{}** · line {} · {} · {} · CARC {} · {} · ${:,.2f}".format(
            *(md_escape(v) for v in (row["invoice_number"], row["line_number"], row["cpt_hcpcs"], row["payer_name"], row["carc"],
                                     row["category_group"] or "unmapped")), row["outstanding_balance"]))
        st.markdown(theme.action_card(rec["seq"], rec), unsafe_allow_html=True)
        status_now = row["status"]
        st.markdown("**Status:** {}{}".format(wf.STATUS_LABELS[status_now],
                                              " · needs a reviewer's approval before it can be marked done" if row["needs_review"] and status_now != wf.DONE else ""))
        primary = next((h for h in detail["hypotheses"] if h["id"] == rec["hypothesis_id"]), None)
        with st.expander("Evidence behind this step", expanded=status_now == wf.PENDING and bool(row["needs_review"])):
            if primary:
                st.markdown('{} <span class="di-hid">{}</span> {}'.format(
                    theme.status_pill(primary["status"]), theme.esc(primary["id"]), theme.esc(primary["statement"])),
                    unsafe_allow_html=True)
            if rec["evidence"]:
                st.markdown(theme.evidence_table(rec["evidence"]), unsafe_allow_html=True)
            for w in detail["warnings"]:
                st.warning(md_safe(w))
            if rec["missing"]:
                st.markdown("**Missing information**")
                st.markdown(theme.missing_list(rec["missing"]), unsafe_allow_html=True)
        if hist:
            with st.expander("History of this step ({})".format(len(hist))):
                st.dataframe(pd.DataFrame(hist).drop(columns=["out_of_date_at_the_time"]), hide_index=True, width="stretch")

        actions = wf.available_actions(status_now, bool(row["needs_review"]), role)
        if not actions:
            st.caption("Nothing your role can do with a step that is {}.".format(wf.STATUS_LABELS[status_now].lower()))
        else:
            with st.form("act_{}_{}".format(rec_id, status_now)):
                choice = st.radio("Decision", [t.action for t in actions], format_func=lambda a: wf.TRANSITIONS[a].label)
                comment = st.text_area("Comment", max_chars=rv.MAX_COMMENT_LEN, help="Required for most decisions; becomes part of the permanent record. Do not type patient information: it is refused.")
                attested = st.checkbox("I reviewed the evidence above and understand this is only a draft: this tool sends nothing.",
                                       help="Needed to approve.")
                if st.form_submit_button("Record decision", type="primary"):
                    try:
                        with session_scope() as session:
                            rv.apply_action(session, rec_id, choice, username, comment, expected_status=status_now, attested=attested)
                        st.success("Recorded.")
                        st.rerun()
                    except wf.WorkflowError as exc:
                        st.error(str(exc))
                    except ValueError as exc:
                        st.error(str(exc))

with tab_log:
    with session_scope() as session:
        log = rv.decision_log_df(session, batch_id)
    if log.empty:
        st.info("No decisions have been recorded for this batch yet.")
    else:
        st.caption("{:,} decision(s), oldest first. Entries are never edited or removed.".format(len(log)))
        st.dataframe(log, hide_index=True, width="stretch")
        csv_download("Download the decision log (CSV)", log, "review_decision_log.csv", key="dl_review_log")
