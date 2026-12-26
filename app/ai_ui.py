"""Streamlit pieces for AI-written text. Everything here is labelled as AI-generated and sits apart from the
rule-based results it describes."""
from __future__ import annotations

from typing import Any, Dict, List

import streamlit as st
from ui_common import md_safe

from denial_agent.ai import client as ai_client
from denial_agent.ai import redact
from denial_agent.ai import service as ai
from denial_agent.auth import users
from denial_agent.db.session import session_scope

LABEL = ("**AI-generated text.** Written by a language model from a de-identified copy of the rule-based results. "
         "It does not change any result, cause, ranking or step, and a person must check it before relying on it.")


def _bullets(items: List[str]) -> None:
    for item in items:
        st.markdown("- " + md_safe(item))


def render(v: Dict[str, Any], sections: List[tuple], lead_key: str) -> None:
    """Show one stored output: its lead text, its lists, its provenance and any figures that could not be verified."""
    data = v["data"]
    with st.container(border=True):
        st.caption(":material/smart_toy: " + LABEL)
        st.markdown(md_safe(data[lead_key]))
        for title, key in sections:
            if data.get(key):
                st.markdown("**{}**".format(title))
                _bullets(data[key])
        tokens = v["usage"]
        st.caption("{} · {:%Y-%m-%d %H:%M} UTC · requested by {} · {} in / {} out tokens".format(
            v["model"], v["created_at"], v["created_by"], tokens.get("input_tokens") or "?", tokens.get("output_tokens") or "?"))
        if v["ungrounded"]:
            st.warning("These figures in the text were not found in the data given to the model, so check them before use: "
                       + ", ".join(v["ungrounded"]))


def _problem(exc: Exception) -> None:
    if isinstance(exc, (ai_client.AiUnavailable, ai.AiNotEnabled, ai.NothingToExplain)):
        st.info(str(exc))
    elif isinstance(exc, (ai_client.AiRefused, redact.LeakError)):
        st.warning(str(exc))
    else:
        st.error(str(exc))


LINE_SECTIONS = [("What the data shows", "what_the_data_shows"), ("What is not known", "what_is_not_known"),
                 ("What to check next", "suggested_checks")]
SUMMARY_SECTIONS = [("Key findings", "key_findings"), ("Where to focus", "where_to_focus"),
                    ("Risks and caveats", "risks_and_caveats"), ("What this data cannot tell you", "data_gaps")]


def line_panel(batch_id: int, line_id: int, username: str, role: str) -> None:
    st.markdown("#### Plain-language explanation (AI)")
    with session_scope() as session:
        enabled = ai.is_enabled(session)
        out = ai.latest_output(session, ai.KIND_LINE, batch_id, line_id)
        v = ai.view(out) if out else None
        stale = ai.stale_reasons(session, out) if out else []
    if not enabled and v is None:
        st.caption("Off. An admin can turn on AI explanations under Admin > AI. Everything above works without it.")
        return
    if enabled:
        with st.expander("What would be sent to the model"):
            try:
                with session_scope() as session:
                    req = ai.build_line_request(session, batch_id, line_id)
                    redact.assert_clean(req["payload"], redact.batch_identifiers(session, batch_id))
                st.caption("Only these fields leave the app: no invoice, claim, provider or authorization numbers, no payer "
                           "name, no dates, no notes.")
                st.code(redact.payload_json(req["payload"]), language="json")
            except Exception as exc:                      # noqa: BLE001 - shown to the user, never crashes the page
                _problem(exc)
        if users.can(role, "analyze"):
            if st.button("Regenerate" if v else "Explain this line in plain language", key="ai_line_{}".format(line_id)):
                try:
                    with st.spinner("Asking the model..."):
                        with session_scope() as session:
                            ai.explain_line(session, batch_id, line_id, username, force=v is not None)
                    st.rerun()
                except (ai_client.AiError, redact.LeakError, ai.NothingToExplain, ValueError) as exc:
                    _problem(exc)
        else:
            st.caption("Your role can read explanations but not generate them.")
    if v:
        for reason in stale:
            st.warning(reason + " Regenerate it to match the current results.")
        render(v, LINE_SECTIONS, "plain_language_summary")
