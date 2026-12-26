from __future__ import annotations

import pandas as pd
import streamlit as st
import cached
import theme
from ui_common import csv_download, current_user, require, show_rows

from denial_agent.auth import users
from denial_agent.db import repository
from denial_agent.db.session import session_scope
from denial_agent.prioritization import scoring
from denial_agent.prioritization import service as pz
from denial_agent.prioritization.policy import PolicyError, get_policy
from denial_agent.rootcause import service as rc

require("view")
username, role = current_user()

theme.page_banner("worklist", "Worklist", "Which denials to work first, and why.")
theme.human_review_banner()
st.caption("Ranked by the money at stake, the time left to appeal, and how well the claim data explains the denial. "
           "The ranking is a way to order people's time, not a prediction that an appeal will succeed: the tool has no "
           "outcome history. Every score is broken down below so you can see why a line is where it is.")

try:
    policy = get_policy()
except PolicyError as exc:
    st.error("The prioritisation policy file has a problem and cannot be used: {}".format(exc))
    st.stop()

with session_scope() as session:
    batches = repository.list_batches(session)
    options = {"#{} · {} · {:%Y-%m-%d %H:%M}".format(b.id, b.file_name, b.uploaded_at): b.id for b in batches}
if not batches:
    st.info("No batches loaded yet. Use **Upload & validate** first.")
    st.stop()

batch_id = options[st.selectbox("Batch", list(options))]

with session_scope() as session:
    analysis = rc.latest_run(session, batch_id)
    analysis_info = None if analysis is None else (analysis.id, analysis.as_of)
    run = pz.latest_run(session, batch_id)
    run_info = None if run is None else (run.id, run.run_at, run.run_by, run.analysis_run_id)
    reasons = pz.staleness(session, run) if run else []

if analysis_info is None:
    st.warning("This batch has not been analysed yet. Run the analysis on **Root cause & actions** first; the worklist is "
               "built from it.")
    st.stop()

_, c_btn = st.columns([1, 2])
with c_btn:
    if users.can(role, "analyze"):
        label = "Build worklist" if run_info is None else "Rebuild worklist"
        if st.button(label, type="primary", key="build_wl"):
            try:
                with session_scope() as session:
                    res = pz.build_worklist(session, batch_id, username)
                st.success("Ranked {:,} denial lines.".format(res.items))
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))
    else:
        st.caption("Your role can view the worklist but not build it.")

if run_info is None:
    st.info("The worklist for this batch has not been built yet.")
    st.stop()

st.caption("Worklist #{} by {} · {:%Y-%m-%d %H:%M} UTC · from analysis run #{} · deadlines as of {}.".format(
    run_info[0], run_info[2], run_info[1], run_info[3], analysis_info[1].isoformat()))
for reason in reasons:
    st.warning(reason + " Rebuild the worklist (re-run the analysis first if it says so) to refresh the ranking.")

with session_scope() as session:
    key = cached.token(session, batch_id)
df = cached.worklist(key, batch_id, run_info[0])

money = lambda frame: "${:,.0f}".format(float(frame["outstanding_balance"].fillna(0).sum()))  # noqa: E731
urgent = df[df["tier"] == scoring.URGENT]
passed = df[df["tier"] == scoring.DEADLINE_PASSED]
active = df[df["tier"].isin([scoring.URGENT, scoring.STANDARD])]
c1, c2, c3, c4 = st.columns(4)
c1.metric("On the worklist", "{:,}".format(len(df)), help="Denial lines. Non-denial adjustments are not listed.")
c2.metric("Act now", "{:,}".format(len(urgent)), help="Appeal deadline within {} days.".format(policy.urgent_within_days))
c3.metric("Act now $", money(urgent))
c4.metric("Deadline passed", "{:,}".format(len(passed)), help="Confirm the date before any appeal work.")
st.caption("{} outstanding across the {:,} lines in the 'Act now' and 'Work next' lanes.".format(money(active), len(active)))

tab_list, tab_team, tab_how = st.tabs(["Worklist", "By team", "How the score works"])

with tab_list:
    st.dataframe(pz.lane_summary(df), hide_index=True, width="stretch",
                 column_config={"outstanding $": st.column_config.NumberColumn(format="$%.2f")})
    f1, f2, f3, f4 = st.columns(4)
    pick_lane = f1.multiselect("Lane", [scoring.TIER_LABELS[t] for t in sorted(scoring.TIER_ORDER, key=scoring.TIER_ORDER.get)])
    pick_owner = f2.multiselect("Team", sorted(o for o in df["owner"].unique() if o))
    pick_payer = f3.multiselect("Payer", sorted(df["payer_name"].dropna().unique()))
    pick_group = f4.multiselect("Category group", sorted(g for g in df["category_group"].dropna().unique() if g))
    view = df
    if pick_lane:
        view = view[view["lane"].isin(pick_lane)]
    if pick_owner:
        view = view[view["owner"].isin(pick_owner)]
    if pick_payer:
        view = view[view["payer_name"].isin(pick_payer)]
    if pick_group:
        view = view[view["category_group"].isin(pick_group)]
    st.caption("{:,} line(s), in the order to work them: lane first, then score.".format(len(view)))
    shown = view.drop(columns=["tier", "line_id", "adjustment_group"])
    show_rows(shown, column_config={
        "outstanding_balance": st.column_config.NumberColumn("outstanding $", format="$%.2f"),
        "score": st.column_config.NumberColumn(format="%.1f", help="0-100"),
        "days_left": st.column_config.NumberColumn("days left to appeal", help="Negative = passed")})
    csv_download("Download worklist (CSV)", view.drop(columns=["tier", "line_id"]), "worklist.csv", key="dl_worklist")

    st.divider()
    st.subheader("Why is this line here?")
    if view.empty:
        st.info("No lines match the filters.")
    else:
        top = view.head(1000)
        labels = {"#{} · {} · line {} · {} · CARC {} · ${:,.2f}".format(
            r.rank, r.invoice_number, r.line_number, r.cpt_hcpcs, r.carc, r.outstanding_balance or 0): int(r.line_id)
            for r in top.itertuples()}
        if len(view) > len(top):
            st.caption("The picker lists the first 1,000 filtered lines; narrow the filters to reach the rest.")
        line_id = labels[st.selectbox("Line", list(labels))]
        with session_scope() as session:
            detail = pz.line_breakdown(session, run_info[0], line_id)
        row = top[top["line_id"] == line_id].iloc[0]
        st.markdown("**{}** lane · score **{:.1f}** of 100 · rank {:,} of {:,}".format(
            scoring.TIER_LABELS[detail["tier"]], detail["score"], detail["rank"], len(df)))
        st.caption(scoring.TIER_HELP[detail["tier"]])
        comp = detail["components"]
        st.dataframe(pd.DataFrame([
            {"factor": name, "how it scored (0-1)": comp[key]["factor"], "weight": comp[key]["weight"],
             "points": comp[key]["points"]}
            for key, name in (("value", "Money at stake"), ("urgency", "Time left to appeal"),
                              ("evidence", "Evidence for the cause"))]), hide_index=True, width="stretch")
        for reason in detail["reasons"]:
            st.markdown("- " + reason)
        if row["first_step"]:
            st.markdown("**First suggested step:** {} _(owner: {})_. Open the line on **Root cause & actions** for the evidence "
                        "and every step.".format(row["first_step"], row["owner"] or "unassigned"))

with tab_team:
    st.caption("Workload by the team that owns each line's first suggested step. Low-value lines are left out.")
    team = pz.owner_summary(df)
    st.dataframe(team, hide_index=True, width="stretch",
                 column_config={"outstanding $": st.column_config.NumberColumn(format="$%.2f"),
                                "top_score": st.column_config.NumberColumn("highest score", format="%.1f")})
    csv_download("Download team summary (CSV)", team, "worklist_by_team.csv", key="dl_worklist_team")

with tab_how:
    st.markdown("**score = 100 × ( {value:g} × money + {urgency:g} × time + {evidence:g} × evidence )**, each factor between 0 and 1."
                .format(**policy.weights))
    st.markdown("- **Money at stake**: the outstanding balance on a log scale; {:,.0f} or more scores 1.".format(policy.full_score_at))
    bands = ", ".join("{} day(s) or fewer: {:g}".format(d, s) for d, s in policy.bands)
    st.markdown("- **Time left to appeal**: {}; more than that: {:g}; no deadline known: {:g}; passed: {:g}.".format(
        bands, policy.beyond_bands, policy.unknown, policy.passed))
    st.markdown("- **Evidence for the cause**: " + ", ".join("{} {:g}".format(k, v) for k, v in policy.evidence.items()) + ".")
    st.markdown("- **Lanes** are decided before scores: *Act now* = deadline within {} days; *Low value* = under ${:,.0f}; "
                "*Confirm deadline* = deadline appears passed; *Needs code mapping* = CARC not in the mapping.".format(
                    policy.urgent_within_days, policy.low_value_below))
    st.info("These numbers are starting defaults, not facts about any payer. They live in "
            "`src/denial_agent/prioritization/policy.yaml`; your revenue-cycle leaders should review them. "
            "Deadlines come from your file or your Payer rules table, never from this tool.")
