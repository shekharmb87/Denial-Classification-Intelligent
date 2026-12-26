"""Admin > AI: the on/off switch and an honest description of what leaves the app."""
from __future__ import annotations

import os

import streamlit as st

from denial_agent import config
from denial_agent.ai import service as ai
from denial_agent.db.session import session_scope


def render(actor: str) -> None:
    with session_scope() as session:
        enabled = ai.is_enabled(session)
    st.markdown("**AI explanations are {}.**".format("ON" if enabled else "OFF"))
    st.caption("When on, an analyst can ask a Claude model to explain one denial line, or to write an executive summary of a "
               "batch, in plain language. The rule-based classification, causes, steps and ranking never depend on it.")
    st.markdown("**What is sent to the model**")
    st.markdown("- For a line: its CARC/RARC and category, procedure code, payer *type*, outstanding balance, and the rule "
                "engine's hypotheses, evidence, missing information and suggested steps.\n"
                "- For a summary: totals and top-N tables. Payers are replaced by placeholders (PAYER_01, ...) and put back "
                "in the text you read.")
    st.markdown("**What is never sent**")
    st.markdown("- Invoice, payer-claim, NPI and authorization numbers, exact dates, free-text remarks or notes, and "
                "patient-related data (the app does not store any). Your provider name and real payer names are not sent.\n"
                "- A final check refuses to send a request that contains any identifier from the batch, and tells you so.")
    st.caption("Every request is saved with its text and recorded in the audit log (without the text). Use synthetic data only.")
    key_present = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    st.caption("Model: `{}` (change with DENIAL_AI_MODEL). API key in the environment or .env: **{}**. "
               "You can also sign in with `ant auth login`, which this check cannot see.".format(
                   config.AI_MODEL, "found" if key_present else "not found"))
    with st.form("ai_switch"):
        want = st.checkbox("Allow AI explanations (sends the de-identified text described above to Anthropic's API)", value=enabled)
        if st.form_submit_button("Save", type="primary"):
            with session_scope() as session:
                ai.set_enabled(session, want, actor)
            st.success("AI explanations are now {}.".format("on" if want else "off"))
