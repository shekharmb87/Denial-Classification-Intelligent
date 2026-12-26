from __future__ import annotations

import datetime as dt

import pandas as pd
import streamlit as st
import ai_ui
import cached
import theme
from ui_common import csv_download, current_user, md_escape, md_safe, require, show_rows

from denial_agent.auth import users
from denial_agent.classification import service as classify
from denial_agent.db import repository
from denial_agent.db.session import session_scope
from denial_agent.review import workflow as wf
from denial_agent.rootcause import model as m
from denial_agent.rootcause import service as rc
from denial_agent.rootcause.rules import RuleConfigError, get_ruleset

require("view")
username, role = current_user()

theme.page_banner("rootcause", "Root cause & next steps",
                  "Why each denial likely happened, the evidence for it, and what to do next.")
theme.human_review_banner()
st.caption("A CARC/RARC says what the payer reported, not why. Each denial line is tested against the claim's own data. "
           "**Supported** means the data corroborates the cause; **Possible** means the code points to it but nothing "
           "confirms or rules it out; **Insufficient evidence** means a needed field is missing; **Contradicted** means the "
           "data argues against it. Payer policies are never assumed: filing and appeal limits come only from your file or "
           "your Payer rules table.")

try:
    ruleset = get_ruleset()
except RuleConfigError as exc:
    st.error("The root-cause rule files have a problem and cannot be used: {}".format(exc))
    st.stop()

with session_scope() as session:
    batches = repository.list_batches(session)
    options = {"#{} · {} · {:%Y-%m-%d %H:%M}".format(b.id, b.file_name, b.uploaded_at): b.id for b in batches}
if not batches:
    st.info("No batches loaded yet. Use **Upload & validate** first.")
    st.stop()

batch_id = options[st.selectbox("Batch", list(options))]

with session_scope() as session:
    pending = classify.unclassified_line_count(session, batch_id)
    run = rc.latest_run(session, batch_id)
    run_info = None if run is None else (run.id, run.run_at, run.as_of, run.run_by)
    reasons = rc.staleness(session, run) if run else []

if pending:
    st.warning("{:,} line(s) in this batch are not classified yet. Run classification first (page **Classification**).".format(pending))
    st.stop()

c_date, c_btn = st.columns([1, 2])
as_of = c_date.date_input("Deadlines as of", value=dt.date.today(),
                          help="Appeal-deadline checks are measured against this date.")
with c_btn:
    st.write("")
    if users.can(role, "analyze"):
        label = "Run root-cause analysis" if run_info is None else "Re-run analysis"
        if st.button(label, type="primary", key="run_rc"):
            try:
                with session_scope() as session:
                    res = rc.run_analysis(session, batch_id, username, as_of)
                st.success("Analysed {:,} lines.".format(res.lines))
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))
    else:
        st.caption("Your role can view results but not run the analysis.")

if run_info is None:
    st.info("This batch has not been analysed yet.")
    st.stop()

st.caption("Showing analysis run #{} by {} · {:%Y-%m-%d %H:%M} UTC · deadlines as of {}.".format(
    run_info[0], run_info[3], run_info[1], run_info[2].isoformat()))
for reason in reasons:
    st.warning(reason + " Re-run the analysis to refresh these results.")

with session_scope() as session:
    key = cached.token(session, batch_id)
df = cached.line_results(key, batch_id, run_info[0])
missing = cached.missing_info(key, batch_id, run_info[0])
recs_all = cached.recommendations(key, batch_id, run_info[0])

analysed = df[df["outcome"] == m.ANALYSED]
counts = analysed["primary_status"].value_counts()
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Denial lines", "{:,}".format(len(analysed)))
c2.metric("Supported", "{:,}".format(int(counts.get(m.SUPPORTED, 0))), help="The claim data corroborates the most likely cause.")
c3.metric("Possible", "{:,}".format(int(counts.get(m.POSSIBLE, 0))), help="The code points to a cause but nothing in the data confirms it.")
c4.metric("Insufficient", "{:,}".format(int(counts.get(m.INSUFFICIENT, 0))), help="A field needed to judge the cause is missing.")
c5.metric("Contradicted", "{:,}".format(int(counts.get(m.CONTRADICTED, 0))), help="The data argues against every proposed cause.")
other = df[df["outcome"] != m.ANALYSED]
if len(other):
    st.caption("Not analysed for a cause: {:,} non-denial adjustment line(s) and {:,} unmapped/ambiguous line(s).".format(
        int((other["outcome"] == m.NON_DENIAL).sum()), int((other["outcome"] == m.UNMAPPED).sum())))
warned = df[df["outcome"] == m.ANALYSED]["warnings"]
has_warning = warned != ""
if has_warning.any():
    passed = warned.str.contains("appears to have passed", regex=False)
    unknown = warned.str.contains("No appeal deadline is known", regex=False)
    st.info("{:,} denial line(s) carry a warning: {:,} with an appeal deadline that appears to have passed as of {}, "
            "{:,} with no known appeal deadline, {:,} for other reasons. Use 'Only lines with warnings' in the Lines tab."
            .format(int(has_warning.sum()), int(passed.sum()), run_info[2].isoformat(), int(unknown.sum()),
                    int((has_warning & ~passed & ~unknown).sum())))

tab_sum, tab_lines, tab_miss = st.tabs(["Summary", "Lines & evidence", "Missing information"])

with tab_sum:
    if analysed.empty:
        st.info("No denial lines were analysed.")
    else:
        st.subheader("By category group")
        pivot = (analysed.pivot_table(index="category_group", columns="primary_status", values="line_id",
                                      aggfunc="count", fill_value=0)
                 .reindex(columns=[s for s in m.STATUS_ORDER], fill_value=0))
        pivot["lines"] = pivot.sum(axis=1)
        pivot["outstanding $"] = analysed.groupby("category_group")["outstanding_balance"].sum()
        st.dataframe(pivot.sort_values("outstanding $", ascending=False).reset_index(), hide_index=True, width="stretch",
                     column_config={"outstanding $": st.column_config.NumberColumn(format="$%.2f")})
        st.subheader("Most likely causes")
        causes = (analysed.groupby(["primary_hypothesis", "primary_status"])
                  .agg(lines=("line_id", "size"), outstanding=("outstanding_balance", "sum"),
                       cause=("most_likely_cause", "first")).reset_index().sort_values("outstanding", ascending=False))
        st.dataframe(causes, hide_index=True, width="stretch", column_config={
            "outstanding": st.column_config.NumberColumn("outstanding $", format="$%.2f")})
        st.caption("'Most likely' means the best-supported hypothesis for the line, not a confirmed cause. "
                   "An invoice with several lines is counted once per line.")

with tab_lines:
    f1, f2, f3, f4 = st.columns(4)
    pick_group = f1.multiselect("Category group", sorted(analysed["category_group"].dropna().unique()))
    pick_status = f2.multiselect("Status", list(m.STATUS_ORDER), format_func=lambda s: m.STATUS_LABELS[s])
    pick_payer = f3.multiselect("Payer", sorted(analysed["payer_name"].dropna().unique()))
    only_warn = f4.checkbox("Only lines with warnings")
    view = df[df["outcome"] == m.ANALYSED]
    if pick_group:
        view = view[view["category_group"].isin(pick_group)]
    if pick_status:
        view = view[view["primary_status"].isin(pick_status)]
    if pick_payer:
        view = view[view["payer_name"].isin(pick_payer)]
    if only_warn:
        view = view[view["warnings"] != ""]
    view = view.sort_values("outstanding_balance", ascending=False)
    st.caption("{:,} line(s), largest balance first.".format(len(view)))
    show_rows(view.drop(columns=["line_id", "outcome", "as_of"]), column_config={
        "outstanding_balance": st.column_config.NumberColumn("outstanding $", format="$%.2f")})
    d1, d2 = st.columns(2)
    with d1:
        csv_download("Download line results (CSV)", view.drop(columns=["line_id"]), "root_cause_lines.csv", key="dl_rc_lines")
    with d2:
        csv_download("Download all recommendations (CSV)", recs_all, "next_steps.csv", key="dl_rc_recs")

    st.divider()
    st.subheader("Inspect a line")
    if view.empty:
        st.info("No lines match the filters.")
    else:
        top = view.head(1000)
        labels = {"{} · line {} · {} · CARC {} · ${:,.2f}".format(
            r.invoice_number, r.line_number, r.cpt_hcpcs, r.carc, r.outstanding_balance): int(r.line_id)
            for r in top.itertuples()}
        if len(view) > len(top):
            st.caption("The picker lists the 1,000 largest of the filtered lines; narrow the filters to reach the rest.")
        line_id = labels[st.selectbox("Line", list(labels))]
        row = top[top["line_id"] == line_id].iloc[0]
        with session_scope() as session:
            detail = rc.line_detail(session, run_info[0], int(line_id))

        st.markdown("**{}** · line {} · {} · {} · CARC {}{} · {} ({})".format(*(md_escape(v) for v in (
            row["invoice_number"], row["line_number"], row["cpt_hcpcs"], row["payer_name"], row["carc"],
            " / RARC " + row["rarc"] if row["rarc"] else "", row["category_group"], row["category"]))))
        for w in detail["warnings"]:
            st.warning(md_safe(w))

        st.markdown("#### Likely causes, with the evidence")
        primary = [h for h in detail["hypotheses"] if h["is_primary"]]
        others = [h for h in detail["hypotheses"] if not h["is_primary"]]

        def show(h):
            st.markdown(
                '<div class="di-hyp {s}">{pill}<span class="di-hid">{hid}</span><div class="di-stmt">{stmt}</div>{ev}{miss}</div>'.format(
                    s=theme.esc(h["status"]), pill=theme.status_pill(h["status"]), hid=theme.esc(h["id"]), stmt=theme.esc(h["statement"]),
                    ev=theme.evidence_table(h["evidence"]),
                    miss=("<div style='margin-top:8px'><b>Missing information</b></div>" + theme.missing_list(h["missing"]))
                    if h["missing"] else ""),
                unsafe_allow_html=True)

        for h in primary:
            show(h)
        if others:
            with st.expander("Other hypotheses considered ({})".format(len(others))):
                for h in others:
                    show(h)

        st.markdown("#### Suggested next steps")
        st.caption("In order. Each is a suggestion for a person; steps marked *draft only* are never sent by this tool.")
        for rec in detail["recommendations"]:
            st.markdown(theme.action_card(rec["seq"], rec), unsafe_allow_html=True)
            st.caption("Review: {}{}".format(
                wf.STATUS_LABELS.get(rec["review_status"], rec["review_status"]),
                " · a reviewer must approve this before it can be actioned (page Review)"
                if wf.requires_review(rec["kind"], rec["draft_only"]) and rec["review_status"] != wf.DONE else ""))
            if rec["evidence"]:
                with st.expander("Evidence behind step {}".format(rec["seq"])):
                    st.markdown(theme.evidence_table(rec["evidence"]), unsafe_allow_html=True)

        st.divider()
        ai_ui.line_panel(batch_id, int(line_id), username, role)

with tab_miss:
    if missing.empty:
        st.success("Every check that applied could be evaluated.")
    else:
        st.caption("Fields that stopped the analysis from judging a likely cause, with the number of lines affected. "
                   "Adding these to your extract (or to Payer rules) lets more lines reach Supported or Contradicted.")
        st.dataframe(missing, hide_index=True, width="stretch")
        csv_download("Download missing information (CSV)", missing, "root_cause_missing_information.csv", key="dl_rc_miss")
