from __future__ import annotations

import datetime as dt

import charts
import pandas as pd
import streamlit as st
import cached
import theme
from ui_common import csv_download, current_user, require

from denial_agent.analytics import metrics
from denial_agent.analytics import service as an
from denial_agent.db import repository
from denial_agent.db.session import session_scope

require("view")
username, role = current_user()

theme.page_banner("analytics", "Analytics", "Where the denied dollars are, by category, payer, code, cause and time.")
st.caption("Counts and sums of this batch's own lines. The file holds denied lines only, so there is no denial *rate*, and "
           "it has no recovery or appeal outcomes, so nothing here says what was or will be recovered. "
           "Dollars are the outstanding balance on each line unless a table says otherwise.")

with session_scope() as session:
    batches = repository.list_batches(session)
    options = {"#{} · {} · {:%Y-%m-%d %H:%M}".format(b.id, b.file_name, b.uploaded_at): b.id for b in batches}
if not batches:
    st.info("No batches loaded yet. Use **Upload & validate** first.")
    st.stop()

batch_id = options[st.selectbox("Batch", list(options))]
with session_scope() as session:
    key = cached.token(session, batch_id)
    data = an.line_frame(session, batch_id, frame=cached.analytics_frame(key, batch_id))
frame = data.frame
if frame.empty:
    st.info("This batch has no lines.")
    st.stop()

unclassified = int((frame["class_status"] == "not classified").sum())
if unclassified:
    st.warning("{:,} line(s) are not classified yet and appear as '{}'. Run classification (page **Classification**) for "
               "category views.".format(unclassified, metrics.UNCLASSIFIED_LABEL))

# ---- one filter row above everything it scopes ---------------------------------------------------------------
dates = pd.to_datetime(frame["denial_date"])
lo, hi = dates.min().date(), dates.max().date()
f1, f2, f3 = st.columns([1.2, 1, 1])
picked = f1.date_input("Denial date", value=(lo, hi), min_value=lo, max_value=hi, key="an_dates")
pick_payer = f2.multiselect("Payer", sorted(frame["payer_name"].dropna().unique()), key="an_payer")
pick_group = f3.multiselect("Category group", sorted(frame["category_group"].dropna().unique()), key="an_group")

view = frame
if isinstance(picked, (tuple, list)) and len(picked) == 2:
    start, end = picked
    d = pd.to_datetime(view["denial_date"])
    view = view[(d >= pd.Timestamp(start)) & (d <= pd.Timestamp(end))]
if pick_payer:
    view = view[view["payer_name"].isin(pick_payer)]
if pick_group:
    view = view[view["category_group"].isin(pick_group)]

denials = metrics.denial_lines(view)
if denials.empty:
    st.info("No denial lines match these filters.")
    st.stop()

ov = metrics.overview(view)
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Denial lines", "{:,}".format(ov["lines"]))
c2.metric("Outstanding $", "${:,.0f}".format(ov["outstanding"]), help="Sum of the outstanding balance on the denial lines.")
c3.metric("Denied $", "n/a" if ov["denied"] is None else "${:,.0f}".format(ov["denied"]),
          help="Sum of the denied amount where the file gives one ({:,} of {:,} lines).".format(
              ov["denied_lines_with_amount"], ov["lines"]))
c4.metric("Invoices", "{:,}".format(ov["invoices"]))
c5.metric("Payers", "{:,}".format(ov["payers"]))
notes = []
if ov["adjustment_lines"]:
    notes.append("{:,} non-denial adjustment line(s) (${:,.0f}) are left out of every chart below".format(
        ov["adjustment_lines"], ov["adjustment_dollars"]))
if ov["unmapped_lines"]:
    notes.append("{:,} line(s) (${:,.0f}) have a CARC that is not in the active mapping and are shown as '{}'".format(
        ov["unmapped_lines"], ov["unmapped_dollars"], metrics.UNMAPPED_LABEL))
if notes:
    st.caption("; ".join(notes) + ".")


def table_view(label: str, table: pd.DataFrame, file_name: str, key: str) -> None:
    """The table twin of a chart: every value reachable without hovering."""
    with st.expander("Table view: " + label):
        st.dataframe(table, hide_index=True, width="stretch", column_config={
            "outstanding $": st.column_config.NumberColumn(format="$%.2f"),
            "denied $": st.column_config.NumberColumn(format="$%.2f"),
            "share %": st.column_config.NumberColumn(format="%.1f%%"),
            "cumulative %": st.column_config.NumberColumn(format="%.1f%%")})
        csv_download("Download (CSV)", table, file_name, key=key)


def show(chart) -> None:
    st.altair_chart(chart, use_container_width=True, theme=None)


tab_cat, tab_payer, tab_code, tab_time, tab_cause = st.tabs(
    ["Categories", "Payers", "Codes", "Over time", "Causes & deadlines"])

with tab_cat:
    cats = metrics.by_dimension(denials, "category_group")
    st.subheader("Outstanding dollars by category group")
    conc = metrics.concentration(cats, 3)
    if conc:
        st.caption("The top {} of {} groups hold {:.0f}% of the outstanding dollars.".format(conc["top_n"], conc["of"], conc["share"]))
    show(charts.ranked_bars(cats, "category_group", "outstanding $", label_title="Category group"))
    if len(cats) > 12:
        st.caption("The chart shows the 12 largest of {} groups; the table has all of them.".format(len(cats)))
    table_view("category groups", cats, "analytics_category_groups.csv", "dl_an_cat")
    st.subheader("Adjustment group")
    st.caption("CO = contractual, PR = patient responsibility, OA = other, PI = payer initiated, as sent by the payer.")
    adj = metrics.adjustment_groups(denials)
    show(charts.ranked_bars(adj, "adjustment_group", "outstanding $", label_title="Adjustment group"))
    table_view("adjustment groups", adj, "analytics_adjustment_groups.csv", "dl_an_adj")

with tab_payer:
    payers = metrics.by_dimension(denials, "payer_name")
    st.subheader("Outstanding dollars by payer")
    conc = metrics.concentration(payers, 3)
    if conc:
        st.caption("The top {} of {} payers hold {:.0f}% of the outstanding dollars.".format(conc["top_n"], conc["of"], conc["share"]))
    show(charts.ranked_bars(payers, "payer_name", "outstanding $", label_title="Payer"))
    table_view("payers", payers, "analytics_payers.csv", "dl_an_payer")
    st.subheader("Payer by category group")
    st.caption("Darker means more outstanding dollars. The largest 10 payers and 8 groups are shown; everything else is folded "
               "into 'All other' so no dollars disappear.")
    grid = metrics.heatmap(denials, "payer_name", "category_group")
    show(charts.heatmap(grid, "payer_name", "category_group"))
    table_view("payer by category group", grid, "analytics_payer_by_category.csv", "dl_an_grid")

with tab_code:
    st.subheader("Codes holding the most dollars")
    st.caption("A code says what the payer reported, not why. Use **Root cause & actions** for the likely cause.")
    codes = metrics.top_codes(denials, 15)
    show(charts.ranked_bars(codes, "code", "outstanding $", label_title="Code", limit=15))
    table_view("top codes", codes, "analytics_top_codes.csv", "dl_an_codes")

with tab_time:
    st.subheader("Denials by month")
    st.caption("By denial date. The first and last months may be partial, depending on where the file starts and ends.")
    by_month = metrics.monthly(denials, "denial_date")
    show(charts.monthly_columns(by_month))
    table_view("denials by month", by_month, "analytics_by_denial_month.csv", "dl_an_month")
    st.subheader("Denials by month of service")
    by_dos = metrics.monthly(denials, "date_of_service")
    show(charts.monthly_columns(by_dos))
    table_view("denials by month of service", by_dos, "analytics_by_service_month.csv", "dl_an_dos")

with tab_cause:
    if data.analysis_run is None:
        st.info("This batch has not been analysed yet. Run the analysis on **Root cause & actions** to see how well the data "
                "explains each denial.")
    else:
        for reason in data.analysis_stale:
            st.warning(reason + " Re-run the analysis to refresh this view.")
        st.subheader("How well the claim data explains the denials")
        st.caption("Analysis run #{} · deadlines as of {}. 'Supported' means the claim's own data corroborates the likely cause; "
                   "it is still a hypothesis for a person to check.".format(data.analysis_run.id, data.analysis_run.as_of.isoformat()))
        status = metrics.cause_status(denials)
        st.dataframe(status, hide_index=True, width="stretch", column_config={
            "outstanding $": st.column_config.NumberColumn(format="$%.2f"),
            "share %": st.column_config.NumberColumn(format="%.1f%%")})
        csv_download("Download (CSV)", status, "analytics_cause_evidence.csv", key="dl_an_status")
        st.subheader("Most likely causes by dollars")
        causes = metrics.top_causes(denials, 15)
        if causes.empty:
            st.info("No denial line has a most-likely cause yet.")
        else:
            show(charts.ranked_bars(causes, "hypothesis", "outstanding $", label_title="Hypothesis", limit=15))
            table_view("most likely causes", causes, "analytics_top_causes.csv", "dl_an_causes")

    st.subheader("Time left to appeal")
    if data.priority_run is None:
        st.info("Build the worklist on the **Worklist** page to see how many dollars are close to, or past, their appeal deadline.")
    else:
        for reason in data.priority_stale:
            st.warning(reason + " Rebuild the worklist to refresh this view.")
        st.caption("From worklist #{}. Deadlines come from your file or your Payer rules table; a line with neither is "
                   "'No deadline known'. The bands are fixed display bands, not a policy.".format(data.priority_run.id))
        exposure = metrics.deadline_exposure(denials)
        if exposure.empty:
            st.info("None of the filtered lines are on the worklist.")
        else:
            show(charts.ordered_columns(exposure, "time left to appeal", "outstanding $", list(metrics.DEADLINE_BANDS)))
            table_view("time left to appeal", exposure, "analytics_deadline_exposure.csv", "dl_an_deadline")
