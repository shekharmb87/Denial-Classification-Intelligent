from __future__ import annotations

import pandas as pd
import streamlit as st
import cached
import theme
from ui_common import csv_download, current_user, require, show_rows

from denial_agent.auth import users
from denial_agent.classification import service as classify
from denial_agent.db import repository
from denial_agent.db.session import session_scope
from denial_agent.reference import service as reference

require("view")
username, role = current_user()

theme.page_banner("classify", "Denial classification", "Rule-based labels for every denial line, with non-denials and missing rules called out.")
st.caption("Rule-based: each line's CARC (narrowed by group code / RARC when your mapping has such rows; a RARC rule always "
           "beats the generic CARC row) is looked up in your active mapping. A category labels the **denial code**; it is not "
           "a root cause. Codes missing from the mapping are shown as Unmapped, never guessed.")

with session_scope() as session:
    batches = repository.list_batches(session)
    active = reference.active_version(session)
    active_info = None if not active else (active.id, active.file_name, active.row_count)
    options = {"#{} · {} · {:%Y-%m-%d %H:%M}".format(b.id, b.file_name, b.uploaded_at): b.id for b in batches}

if not batches:
    st.info("No batches loaded yet. Use **Upload & validate** first.")
    st.stop()
if active_info is None:
    st.warning("No CARC mapping is active. An administrator must upload one under **Admin > Denial categories**.")
else:
    st.caption("Active mapping: version {} · {} · {} rows".format(*active_info))

batch_id = options[st.selectbox("Batch", list(options))]

with session_scope() as session:
    key = cached.token(session, batch_id)
    pending = classify.unclassified_line_count(session, batch_id)
df = cached.classified(key, batch_id)

used_versions = set(df["mapping_version"]) if len(df) else set()
stale = bool(active_info) and len(df) > 0 and used_versions != {active_info[0]}
needs_run = active_info is not None and (pending > 0 or stale)

if needs_run:
    why = "This batch hasn't been classified yet." if not len(df) else (
        "The active mapping changed since the last run." if stale else "{:,} line(s) are unclassified.".format(pending))
    st.info(why)
    if users.can(role, "classify"):
        if st.button("Run classification" if not len(df) else "Re-run classification", type="primary"):
            try:
                with session_scope() as session:
                    res = classify.classify_batch(session, batch_id, username)
                st.success("Classified {:,} lines: {mapped} mapped, {unmapped} unmapped, {ambiguous} ambiguous.".format(
                    res.lines, **res.counts))
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))
    else:
        st.caption("Your role can view results but not run classification.")

if df.empty:
    st.stop()

# Only an explicit "N" in the mapping makes a line a non-denial; unmapped lines are handled in "Needs mapping".
is_mapped = df["status"] == "mapped"
non_denial = is_mapped & (df["is_denial"] == "N")
denial = is_mapped & ~non_denial
gap = ~is_mapped
needs_rarc = df["needs_rarc_rule"]

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Lines", "{:,}".format(len(df)))
c2.metric("Denials", "{:,}".format(int(denial.sum())), help="Mapped lines not flagged Is Denial = N.")
c3.metric("Non-denials", "{:,}".format(int(non_denial.sum())),
          help="Adjustments your mapping flags as not a denial (for example deductible, coinsurance, copay, capitation, contractual).")
c4.metric("Needs mapping", "{:,}".format(int(gap.sum())),
          help="Unmapped: code not in the mapping. Ambiguous: equally specific rows disagree.")
c5.metric("RARC rule needed", "{:,}".format(int(needs_rarc.sum())),
          help="A generic CARC (e.g. 16) carried a RARC but no CARC+RARC rule exists, so the line only got the generic category.")
if gap.any():
    st.warning("${:,.2f} outstanding sits on unmapped/ambiguous lines. See the 'Needs mapping' tab.".format(
        df.loc[gap, "outstanding_balance"].sum()))
if needs_rarc.any():
    st.info("{:,} line(s) use a generic CARC with a RARC that has no rule. Add CARC+RARC rows (see 'Needs mapping').".format(
        int(needs_rarc.sum())))

tab_group, tab_non, tab_gap, tab_lines = st.tabs(["Denials by category group", "Non-denials", "Needs mapping", "Lines"])

with tab_group:
    d = df[denial]
    if d.empty:
        st.info("No denial lines.")
    else:
        table = (d.groupby("category_group").agg(lines=("line_number", "size"), invoices=("invoice_number", "nunique"),
                                                 outstanding=("outstanding_balance", "sum")).reset_index()
                 .sort_values("outstanding", ascending=False))
        st.dataframe(table, hide_index=True, width="stretch", column_config={
            "outstanding": st.column_config.ProgressColumn("outstanding $", format="$%.2f", min_value=0,
                                                           max_value=float(table["outstanding"].max() or 1))})
        with st.expander("Detail by category and subcategory"):
            detail = (d.groupby(["category_group", "category", "subcategory"], dropna=False)
                      .agg(lines=("line_number", "size"), invoices=("invoice_number", "nunique"),
                           outstanding=("outstanding_balance", "sum")).reset_index()
                      .sort_values(["category_group", "outstanding"], ascending=[True, False]))
            detail["subcategory"] = detail["subcategory"].fillna("")
            st.dataframe(detail, hide_index=True, width="stretch", column_config={
                "outstanding": st.column_config.NumberColumn("outstanding $", format="$%.2f")})
        st.caption("An invoice with lines in two groups is counted in each group's row.")

with tab_non:
    n = df[non_denial]
    if n.empty:
        st.info("No lines are flagged as non-denials in the active mapping.")
    else:
        st.caption("Adjustments your mapping marks as **not a denial** (Is Denial = N). They are excluded from the denial "
                   "analysis and will not be prioritised as recoverable.")
        table = (n.groupby(["category_group", "category", "subcategory", "adjustment_group"], dropna=False)
                 .agg(lines=("line_number", "size"), outstanding=("outstanding_balance", "sum")).reset_index()
                 .sort_values("outstanding", ascending=False))
        table["subcategory"] = table["subcategory"].fillna("")
        st.dataframe(table, hide_index=True, width="stretch", column_config={
            "outstanding": st.column_config.NumberColumn("outstanding $", format="$%.2f")})

with tab_gap:
    st.subheader("Unmapped or ambiguous codes")
    g = df[gap]
    if g.empty:
        st.success("Every line matched a mapping row.")
    else:
        summary = (g.groupby(["status", "carc", "group_code", "rarc"])
                   .agg(lines=("line_number", "size"), outstanding=("outstanding_balance", "sum"),
                        candidates=("candidates", "first")).reset_index().sort_values("outstanding", ascending=False))
        st.caption("Add these codes to your mapping file and re-upload it (largest dollars first).")
        st.dataframe(summary, hide_index=True, width="stretch", column_config={
            "outstanding": st.column_config.NumberColumn("outstanding $", format="$%.2f")})
        csv_download("Download codes needing a mapping (CSV)", summary, "codes_needing_mapping.csv", key="dl_gap")

    st.subheader("Generic CARCs that need a RARC rule")
    r = df[needs_rarc].copy()
    if r.empty:
        st.success("No generic-CARC line is waiting for a RARC rule.")
    else:
        r["rarc"] = r["rarc"].str.split(";")
        r = r.explode("rarc")
        rarc_table = (r.groupby(["carc", "rarc", "category"]).agg(lines=("line_number", "size"),
                                                                   outstanding=("outstanding_balance", "sum"))
                      .reset_index().rename(columns={"category": "current_generic_category"})
                      .sort_values("outstanding", ascending=False))
        st.caption("These lines only received the generic CARC category. Add one row per CARC + RARC to your mapping with the "
                   "category you want. A line with several RARCs is counted under each, so dollars here can overlap.")
        st.dataframe(rarc_table, hide_index=True, width="stretch", column_config={
            "outstanding": st.column_config.NumberColumn("outstanding $", format="$%.2f")})
        csv_download("Download RARC rules to add (CSV)", rarc_table, "rarc_rules_needed.csv", key="dl_rarc")

with tab_lines:
    f1, f2, f3 = st.columns(3)
    pick_group = f1.multiselect("Category group", sorted(df["category_group"].dropna().unique()))
    pick_status = f2.multiselect("Status", ["mapped", "unmapped", "ambiguous"])
    pick_den = f3.multiselect("Is denial", ["Y", "N"], help="Blank means the mapping doesn't say.")
    view = df
    if pick_group:
        view = view[view["category_group"].isin(pick_group)]
    if pick_status:
        view = view[view["status"].isin(pick_status)]
    if pick_den:
        view = view[view["is_denial"].isin(pick_den)]
    st.caption("{:,} line(s). 'suggested_action' is the generic playbook step from your mapping file for this code. "
               "It is not evidence about this particular claim.".format(len(view)))
    show_rows(view.drop(columns=["candidates"]))
    csv_download("Download classified lines (CSV)", view, "classified_lines.csv", key="dl_lines")
