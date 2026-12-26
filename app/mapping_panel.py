"""Admin > Denial categories: upload, preview, and activate a CARC -> category mapping."""
from __future__ import annotations

import hashlib
import json

import pandas as pd
import streamlit as st
from ui_common import csv_download, md_escape

from denial_agent.db.session import session_scope
from denial_agent.ingestion.loader import LoadError
from denial_agent.reference import mapping_import, service


def render(actor: str) -> None:
    st.caption("Maps each CARC (optionally narrowed by group code and/or RARC) to a denial category. "
               "You own this mapping: the app never invents or alters categories. Codes that aren't in the "
               "mapping are shown as **Unmapped**, never guessed.")

    with session_scope() as session:
        version = service.active_version(session)
        active_df = service.active_mapping_df(session)
        versions = [(v.id, v.file_name, v.uploaded_by, v.uploaded_at, v.row_count, v.category_count, v.active)
                    for v in service.list_versions(session)]
        notes = json.loads(version.notes_json) if version and version.notes_json else {}
        active_label = None if not version else "Active: version {} · {} · {} rows · {} categories · uploaded by {} on {:%Y-%m-%d}".format(
            version.id, version.file_name, version.row_count, version.category_count, version.uploaded_by,
            version.uploaded_at)

    if active_label:
        st.success(active_label)
        if notes:
            with st.expander("Notes carried in the mapping file's Read Me"):
                for key, value in notes.items():
                    st.markdown("**{}** — {}".format(md_escape(key), md_escape(value)))
        csv_download("Download active mapping (CSV)", active_df,
                     "carc_mapping_active.csv", key="dl_active_map")
    else:
        st.warning("No mapping is active yet. Upload one below; classification can't run until then.")

    st.subheader("Upload a mapping")
    st.caption("Accepted columns (any order): `CARC` and a category column are required. Optional: Description, "
               "Subcategory, Category Group, Is Denial (Y/N), Generic CARC (Y/N), Group Code, RARC, RARC Priority, Suggested RCM Action, "
               "Provenance, Source, Source URL, Notes.")
    uploaded = st.file_uploader("CARC mapping (CSV or Excel)", type=["csv", "xlsx"], key="mapping_file")
    if uploaded is None:
        st.session_state.pop("prepared_mapping", None)
    else:
        data = uploaded.getvalue()
        sheet = None
        try:
            names = mapping_import.sheet_names(uploaded.name, data)
            if len(names) > 1:
                guess = mapping_import.guess_sheet(names)
                sheet = st.selectbox("Sheet", names, index=names.index(guess))
            key = hashlib.sha256(data).hexdigest() + str(sheet)
            cached = st.session_state.get("prepared_mapping")
            if not cached or cached[0] != key:
                prepared = mapping_import.prepare_mapping(uploaded.name, data, sheet, active_df if version else None)
                st.session_state["prepared_mapping"] = (key, prepared)
            else:
                prepared = cached[1]
        except LoadError as exc:
            st.error(str(exc))
            return
        _preview(prepared, actor, has_active=version is not None)

    with st.expander("Version history"):
        st.dataframe(pd.DataFrame(versions, columns=["version", "file", "uploaded by", "uploaded at", "rows",
                                                     "categories", "active"]), hide_index=True, width="stretch")


def _preview(prepared: mapping_import.PreparedMapping, actor: str, has_active: bool) -> None:
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Rows in file", prepared.source_rows)
    c2.metric("Valid rows", len(prepared.df))
    c3.metric("Categories", prepared.category_count)
    c4.metric("Category groups", prepared.group_count)
    c5.metric("Errors / warnings", "{} / {}".format(prepared.error_count, prepared.warning_count))
    if len(prepared.df):
        flagged = prepared.df[prepared.df["is_denial"] == "N"]
        generic = prepared.df[prepared.df["is_generic"] == "Y"]
        st.caption("Flagged as non-denials (Is Denial = N): {}. Generic CARCs (a RARC should refine them): {}.".format(
            ", ".join(sorted(flagged["carc"].unique())) or "none", ", ".join(sorted(generic["carc"].unique())) or "none"))

    issues = prepared.issues_df()
    issues = issues[issues["code"] != "SUMMARY"]
    if prepared.error_count:
        st.error("Fix the errors and re-upload. A partial mapping is never activated, because the missing codes "
                 "would silently show as Unmapped.")
    if len(issues):
        st.dataframe(issues, hide_index=True, width="stretch")
    elif prepared.can_activate:
        st.success("No issues found.")

    if has_active and len(prepared.diff):
        counts = prepared.diff["change"].value_counts().to_dict()
        st.info("Compared with the active mapping: {}.".format(
            ", ".join("{} {}".format(v, k) for k, v in sorted(counts.items()))))
        st.dataframe(prepared.diff, hide_index=True, width="stretch")
    elif has_active:
        st.info("No category changes compared with the active mapping.")

    with st.expander("Preview mapping rows", expanded=not has_active):
        st.dataframe(prepared.df.drop(columns=["source_row"]), hide_index=True, width="stretch")
    with st.expander("Columns"):
        st.dataframe(pd.DataFrame([{"your column": k, "used as": v} for k, v in prepared.mapped_columns.items()]),
                     hide_index=True, width="stretch")
        if prepared.ignored_columns:
            st.caption("Ignored: " + ", ".join(prepared.ignored_columns))

    if st.button("Activate this mapping", type="primary", disabled=not prepared.can_activate):
        try:
            with session_scope() as session:
                version = service.activate_mapping(session, prepared, actor)
                version_id = version.id
        except ValueError as exc:
            st.error(str(exc))
            return
        st.session_state.pop("prepared_mapping", None)
        st.success("Mapping version {} is now active. Re-run classification on any batch to use it.".format(version_id))
