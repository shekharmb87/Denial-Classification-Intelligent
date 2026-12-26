from __future__ import annotations

import ai_ui
import streamlit as st
import theme
from ui_common import current_user, require

from denial_agent.ai import client as ai_client
from denial_agent.ai import redact
from denial_agent.ai import service as ai
from denial_agent.auth import users
from denial_agent.db import repository
from denial_agent.db.session import session_scope

require("view")
username, role = current_user()

theme.page_banner("summary", "Executive summary", "A plain-language read-out of one batch, written by AI from the rule-based results.")
st.caption("The figures come from the rule-based analysis. The AI writes the words around them: it does not classify, pick causes, "
           "rank or predict, and it is told to quote the numbers exactly and to say what the data cannot show. "
           "Check every statement against the **Analytics** and **Worklist** pages before sharing it.")

with session_scope() as session:
    batches = repository.list_batches(session)
    options = {"#{} · {} · {:%Y-%m-%d %H:%M}".format(b.id, b.file_name, b.uploaded_at): b.id for b in batches}
    enabled = ai.is_enabled(session)
if not batches:
    st.info("No batches loaded yet. Use **Upload & validate** first.")
    st.stop()

batch_id = options[st.selectbox("Batch", list(options))]

with session_scope() as session:
    out = ai.latest_output(session, ai.KIND_SUMMARY, batch_id)
    v = ai.view(out) if out else None
    stale = ai.stale_reasons(session, out) if out else []

if not enabled:
    st.info("AI explanations are switched off. An admin can turn them on under **Admin > AI**. "
            "Until then this page only shows a summary that was written earlier, if there is one.")
else:
    with st.expander("What would be sent to the model"):
        try:
            with session_scope() as session:
                req = ai.build_summary_request(session, batch_id)
                redact.assert_clean(req["payload"], redact.batch_identifiers(session, batch_id))
            st.caption("Totals and top-N tables only. Payers appear as placeholders (PAYER_01, ...) and are put back in the "
                       "text you see here. No invoice, claim, provider or authorization numbers, no dates of service, no notes.")
            st.code(redact.payload_json(req["payload"]), language="json")
        except Exception as exc:                       # noqa: BLE001 - shown, never crashes the page
            ai_ui._problem(exc)
    if users.can(role, "analyze"):
        if st.button("Regenerate summary" if v else "Write the executive summary", type="primary", key="ai_sum"):
            try:
                with st.spinner("Asking the model..."):
                    with session_scope() as session:
                        ai.executive_summary(session, batch_id, username, force=v is not None)
                st.rerun()
            except (ai_client.AiError, redact.LeakError, ai.NothingToExplain, ValueError) as exc:
                ai_ui._problem(exc)
    else:
        st.caption("Your role can read summaries but not generate them.")

if v is None:
    st.info("No summary has been written for this batch yet." if enabled else "No summary has been written for this batch.")
    st.stop()

for reason in stale:
    st.warning(reason + " Regenerate it to match the current results.")
ai_ui.render(v, [("Key findings", "key_findings"), ("Where to focus", "where_to_focus"),
                 ("Risks and caveats", "risks_and_caveats"), ("What this data cannot tell you", "data_gaps")], "headline")
st.download_button("Download as Markdown", ai.as_markdown(v), file_name="executive_summary.md", mime="text/markdown",
                   key="dl_ai_summary")
