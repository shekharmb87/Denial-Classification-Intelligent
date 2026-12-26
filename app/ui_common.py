"""Shared Streamlit helpers (permission checks and the data-quality report widgets)."""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

import pandas as pd
import streamlit as st

from denial_agent.auth import users
from denial_agent.ingestion.export import to_safe_csv

_ASCII_PUNCTUATION = re.compile(r"([!-/:-@\[-`{-~])")
_LINKISH = re.compile(r"([\[\]<>!])")


def md_escape(value: object) -> str:
    """Show a data value literally inside st.markdown. Uploaded text such as an invoice number or payer name must never be
    read as Markdown: `![](https://...)` would make the viewer's browser fetch that address and `[x](https://...)` is a link.
    Every ASCII punctuation mark is backslash-escaped (which renders as the same character) and whitespace is collapsed."""
    return _ASCII_PUNCTUATION.sub(r"\\\1", " ".join(str(value).split()))


def md_safe(text: object) -> str:
    """For longer text that may legitimately use *emphasis* or lists (AI-written text, rule-engine warnings): keep that, but
    neutralise what makes links, images and HTML (square brackets, angle brackets, '!')."""
    return _LINKISH.sub(r"\\\1", str(text))


MAX_TABLE_ROWS = 2_000


def show_rows(df: pd.DataFrame, **kwargs) -> None:
    """st.dataframe for a one-row-per-line table. A browser is sent every row on every click, so a big table shows its first
    MAX_TABLE_ROWS rows and says so; the CSV download next to it has all of them."""
    if len(df) > MAX_TABLE_ROWS:
        st.caption("Showing the first {:,} of {:,} rows. Narrow the filters, or download the CSV for all of them.".format(
            MAX_TABLE_ROWS, len(df)))
    st.dataframe(df.head(MAX_TABLE_ROWS), hide_index=True, width="stretch", **kwargs)


SEVERITY_ICON = {"error": "🔴", "warning": "🟠", "info": "🔵"}


def current_user() -> Tuple[str, str]:
    return st.session_state["username"], st.session_state["role"]


def require(permission: str) -> None:
    """Stop the page unless the signed-in role has this permission."""
    if not users.can(st.session_state.get("role"), permission):
        st.error("Your role does not allow this page.")
        st.stop()


def render_report(issues: pd.DataFrame, completeness: pd.DataFrame, mapped: Dict[str, str],
                  dropped: List[Tuple[str, str]], key: str) -> None:
    """Issues, column mapping and the missing-information view for one batch."""
    tab_issues, tab_missing, tab_cols = st.tabs(["Issues", "Missing information", "Columns"])

    with tab_issues:
        if issues.empty:
            st.success("No issues found.")
        else:
            by_code = (issues.groupby(["severity", "code"]).size().reset_index(name="count")
                       .sort_values(["severity", "count"], ascending=[True, False]))
            st.caption("Summary by issue type")
            st.dataframe(by_code, hide_index=True, width="stretch")
            chosen = st.multiselect("Show severities", ["error", "warning", "info"],
                                    default=["error", "warning"], key=key + "_sev")
            view = issues[issues["severity"].isin(chosen)]
            st.caption("{:,} issue(s) shown".format(len(view)))
            show_rows(view)

    with tab_missing:
        st.caption("Share of loaded rows with a value for each schema column. "
                   "Empty columns limit what the analysis can conclude.")
        empty = completeness[(completeness["pct"] == 0) & completeness["impact_if_missing"].ne("")]
        if len(empty):
            st.warning("These columns are entirely empty, so the listed conclusions cannot be supported:")
            for rec in empty.to_dict("records"):
                st.markdown("- **{}** — {}".format(rec["column"], rec["impact_if_missing"]))
        partial = completeness[(completeness["pct"] > 0) & (completeness["pct"] < 100)]
        if len(partial):
            st.info("Partially populated: " + ", ".join(
                "{} ({:.0f}%)".format(r["column"], r["pct"]) for r in partial.to_dict("records")))
        st.dataframe(
            completeness[["column", "level", "tier", "pct", "populated", "total"]],
            hide_index=True, width="stretch",
            column_config={"pct": st.column_config.ProgressColumn("populated %", min_value=0, max_value=100,
                                                                  format="%.1f%%")})

    with tab_cols:
        st.caption("How your file's columns were matched to the schema.")
        st.dataframe(pd.DataFrame([{"your column": k, "schema column": v} for k, v in mapped.items()]),
                     hide_index=True, width="stretch")
        if dropped:
            st.caption("Columns that were NOT stored")
            st.dataframe(pd.DataFrame(dropped, columns=["your column", "reason"]), hide_index=True, width="stretch")


def _record_export(file_name: str, rows: int) -> None:
    """Runs when someone clicks a download button: note who exported what (never the content). A failure here must not
    block the download, so it is swallowed."""
    try:
        from denial_agent.db import repository
        from denial_agent.db.session import session_scope
        with session_scope() as session:
            repository.audit_export(session, st.session_state.get("username", "unknown"), file_name, rows)
    except Exception:                                   # noqa: BLE001
        pass


def audited_download(label: str, data, file_name: str, mime: str, rows: int, key: Optional[str] = None) -> None:
    st.download_button(label, data, file_name=file_name, mime=mime, key=key, on_click=_record_export, args=(file_name, rows))


def csv_download(label: str, df: pd.DataFrame, file_name: str, key: Optional[str] = None) -> None:
    audited_download(label, to_safe_csv(df), file_name, "text/csv", len(df), key)
