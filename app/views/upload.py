from __future__ import annotations

import hashlib

import streamlit as st
import theme
from ui_common import csv_download, current_user, render_report, require

from denial_agent import config
from denial_agent.db.session import session_scope
from denial_agent.db import repository
from denial_agent.ingestion import loader, service

require("upload")
username, _role = current_user()

theme.page_banner("upload", "Upload & validate denials",
                  "One row per denied invoice line (invoice + CPT/HCPCS). Nothing is saved until you confirm below.")

uploaded = st.file_uploader("CSV or Excel file", type=["csv", "xlsx"], key="denial_file")
if uploaded is None:
    st.session_state.pop("prepared", None)
    st.info("Choose a file to validate. Don't have one? Run `python scripts/generate_synthetic.py` "
            "and use the files in `data/synthetic/`.")
    st.stop()

data = uploaded.getvalue()
sheet = None
if uploaded.name.lower().endswith((".xlsx", ".xlsm")):
    try:
        sheets = loader.excel_sheet_names(data)
    except loader.LoadError as exc:
        st.error(str(exc))
        st.stop()
    sheet = st.selectbox("Sheet", sheets) if len(sheets) > 1 else sheets[0]

file_key = hashlib.sha256(data).hexdigest() + str(sheet)
cached = st.session_state.get("prepared")
if not cached or cached[0] != file_key:
    with session_scope() as session:
        rule_keys = repository.payer_rule_keys(session)
    try:
        with st.spinner("Validating..."):
            prepared = service.prepare_batch(uploaded.name, data, sheet, rule_keys)
    except loader.LoadError as exc:
        st.error(str(exc))
        st.stop()
    st.session_state["prepared"] = (file_key, prepared)
else:
    prepared = cached[1]

counts = prepared.counts
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Rows in file", "{:,}".format(prepared.source_rows))
c2.metric("Rows ready to load", "{:,}".format(len(prepared.valid_df)))
c3.metric("Rows held back", "{:,}".format(len(prepared.rejected_df)))
c4.metric("Invoices ready", "{:,}".format(prepared.invoices_loaded))
c5.metric("Errors / warnings", "{} / {}".format(counts["error"], counts["warning"]))

if any(r != "not part of the schema" and not r.startswith("duplicate") for _, r in prepared.dropped):
    st.warning("Columns that look like patient information were found and **not stored**. "
               "See the Columns tab. Please remove them from future files.")
if counts["error"]:
    st.error("{:,} row(s) have errors. An invoice with any error is held back entirely, so no partial invoices are loaded. "
             "Fix and re-upload, or load the valid invoices now.".format(len(prepared.rejected_df)))

render_report(prepared.issues_df(), prepared.completeness, prepared.mapped, prepared.dropped, key="upload")

if len(prepared.rejected_df):
    with st.expander("Held-back rows ({:,})".format(len(prepared.rejected_df))):
        st.dataframe(prepared.rejected_df, hide_index=True, width="stretch")
        csv_download("Download held-back rows (CSV)", prepared.rejected_df, "held_back_rows.csv", key="dl_rejected")

st.divider()
if prepared.valid_df.empty:
    st.error("There are no valid rows to load.")
    st.stop()

st.subheader("Load into the database")
confirmed = st.checkbox("I confirm this file contains synthetic or de-identified data and no patient information.")
if st.button("Load {:,} valid rows ({:,} invoices)".format(len(prepared.valid_df), prepared.invoices_loaded),
             type="primary", disabled=not confirmed):
    with session_scope() as session:
        batch = service.commit_batch(session, prepared, username)
        batch_id = batch.id
    st.session_state.pop("prepared", None)
    st.success("Loaded as batch #{}. See **Data quality** to review it later.".format(batch_id))
    st.caption("Maximum upload: {} MB / {:,} rows.".format(config.MAX_UPLOAD_MB, config.MAX_UPLOAD_ROWS))
