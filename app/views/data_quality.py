from __future__ import annotations

import pandas as pd
import streamlit as st
import cached
import theme
from ui_common import render_report, require, show_rows

from denial_agent.db import repository
from denial_agent.db.session import session_scope

require("view")

theme.page_banner("quality", "Data quality", "Validation results, missing information and loaded lines for each uploaded batch.")

with session_scope() as session:
    batches = repository.list_batches(session)
    options = {
        "#{} · {} · {:%Y-%m-%d %H:%M} · {}".format(b.id, b.file_name, b.uploaded_at, b.uploaded_by): b.id
        for b in batches}
    if not batches:
        st.info("No batches loaded yet. Use **Upload & validate** first.")
        st.stop()
    label = st.selectbox("Batch", list(options))
    batch = next(b for b in batches if b.id == options[label])
    summary = repository.batch_summary(batch)
    key = (cached.db_key(), batch.id)                     # a loaded batch never changes, so the batch is the whole key
    issues = cached.batch_issues(key, batch.id)
    lines = cached.batch_lines(key, batch.id)
    meta = dict(source=batch.source_rows, loaded=batch.loaded_rows, rejected=batch.rejected_rows,
                invoices=batch.invoices_loaded, errors=batch.error_count, warnings=batch.warning_count,
                batch_id=batch.id)

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Rows in file", "{:,}".format(meta["source"]))
c2.metric("Rows loaded", "{:,}".format(meta["loaded"]))
c3.metric("Rows held back", "{:,}".format(meta["rejected"]))
c4.metric("Invoices", "{:,}".format(meta["invoices"]))
c5.metric("Errors / warnings", "{} / {}".format(meta["errors"], meta["warnings"]))

completeness = pd.DataFrame(summary.get("completeness", []))
render_report(issues, completeness, summary.get("mapped_columns", {}),
              [tuple(x) for x in summary.get("dropped_columns", [])], key="dq")

st.subheader("Loaded lines")
if lines.empty:
    st.caption("No lines.")
else:
    g1, g2 = st.columns(2)
    g1.metric("Outstanding balance (loaded)", "${:,.2f}".format(lines["outstanding_balance"].sum()))
    g2.metric("Lines per invoice (avg)", "{:.2f}".format(len(lines) / lines["invoice_number"].nunique()))
    show = ["invoice_number", "line_number", "payer_name", "cpt_hcpcs", "modifiers", "group_code", "carc", "rarc",
            "outstanding_balance", "date_of_service", "denial_date"]
    show_rows(lines[show])
