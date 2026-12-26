"""AI explanations: de-identification, the API call's shape, grounding, storage and the rules that keep AI text apart.

No test here calls the real API: a fake client stands in for it."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

import anthropic
from denial_agent import config
from denial_agent.ai import client as ai_client
from denial_agent.ai import grounding, payloads, prompts, redact
from denial_agent.ai import service as ai
from denial_agent.analytics import service as analytics
from denial_agent.db import repository
from denial_agent.db.models import AiOutput, AuditLog, Classification, Recommendation
from denial_agent.db.session import session_scope
from denial_agent.prioritization import service as pz
from denial_agent.rootcause import service as rc

from test_prioritization import AS_OF, _batch

LINE_OK = {"plain_language_summary": "The payer reported an authorization problem and the claim carries no authorization number.",
           "what_the_data_shows": ["No authorization number is on the claim."], "what_is_not_known": ["Whether one exists."],
           "suggested_checks": ["Confirm the authorization with the payer."]}
SUMMARY_OK = {"headline": "Authorization is the largest group of denied dollars.",
              "key_findings": ["PAYER_01 has the most denied dollars."], "where_to_focus": ["Work the lines closest to their appeal deadline."],
              "risks_and_caveats": ["Causes are hypotheses."], "data_gaps": ["There is no recovery data."]}


class FakeClient:
    """Mimics client.beta.messages.create and records every call."""

    def __init__(self, line=None, summary=None, stop_reason="end_turn", content=None, model="claude-opus-5-5"):
        self.line, self.summary = line or LINE_OK, summary or SUMMARY_OK
        self.stop_reason, self.content, self.model = stop_reason, content, model
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        required = kw["output_config"]["format"]["schema"]["required"]
        data = self.line if "plain_language_summary" in required else self.summary
        content = self.content if self.content is not None else [
            SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=json.dumps(data))]
        return SimpleNamespace(content=content, stop_reason=self.stop_reason, model=self.model, _request_id="req_test",
                               usage=SimpleNamespace(input_tokens=321, output_tokens=123))


def _enable(user="alice"):
    with session_scope() as s:
        ai.set_enabled(s, True, user)


def _first_line_id(batch_id, invoice="INV1"):
    with session_scope() as s:
        f = analytics.line_frame(s, batch_id).frame
    return int(f[f["invoice_number"] == invoice]["line_id"].iloc[0])


def _ready():
    """A batch that is classified, analysed and has a worklist, with AI switched on."""
    batch_id = _batch()
    with session_scope() as s:
        pz.build_worklist(s, batch_id, "ana")
    _enable()
    return batch_id


# ---- redaction ---------------------------------------------------------------------------------------
def test_dates_are_scrubbed_everywhere_in_a_structure():
    out = redact.scrub_deep({"a": "Deadline 2026-12-05 passed", "b": ["on 2026-01-02 and 2027-03-04"], "c": 5, "d": {"e": "none"}})
    assert out == {"a": "Deadline [date] passed", "b": ["on [date] and [date]"], "c": 5, "d": {"e": "none"}}


@pytest.mark.parametrize("payload, ident, leaked", [
    ({"x": "claim INV1 here"}, "INV1", True), ({"x": "claim inv1 here"}, "INV1", True),     # case-insensitive
    ({"x": "claim INV10 here"}, "INV1", False), ({"x": "xINV1"}, "INV1", False),            # whole identifiers only
    ({"x": "NPI 1234567890."}, "1234567890", True), ({"x": "12345678901"}, "1234567890", False),
    ({"x": ["nested", {"y": "Payer Alpha pays"}]}, "Payer Alpha", True), ({"x": "clean"}, "INV1", False)])
def test_leak_detection_matches_whole_identifiers_only(payload, ident, leaked):
    assert bool(redact.find_leaks(payload, [ident])) is leaked
    if leaked:
        with pytest.raises(redact.LeakError):
            redact.assert_clean(payload, [ident])
    else:
        redact.assert_clean(payload, [ident])


def test_leak_error_never_echoes_the_identifier():
    with pytest.raises(redact.LeakError) as exc:
        redact.assert_clean({"x": "SECRET-ID-99"}, ["SECRET-ID-99"])
    assert "SECRET-ID-99" not in str(exc.value)


def test_batch_identifiers_cover_claims_payers_and_a_real_provider_name(db):
    batch_id = _batch()
    with session_scope() as s:
        ids = redact.batch_identifiers(s, batch_id)
        assert {"INV1", "INV6", "Payer Alpha"} <= ids and config.DEFAULT_PROVIDER_NAME not in ids
        repository.set_setting(s, "provider_name", "Riverside Medical Group", "alice")
        assert "Riverside Medical Group" in redact.batch_identifiers(s, batch_id)


# ---- grounding ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("output, source, bad", [
    ("Outstanding is $1,234.50.", '"outstanding": "$1,234.50"', []),
    ("Outstanding is 1234.5 dollars.", '"$1,234.50"', []),                         # same number, different formatting
    ("About $175,000 is at stake.", '"$174,654.85"', ["175,000".replace(",", "")]),   # rounded: not in the data
    ("Three findings across 12 lines.", '"lines": 12', []),                          # small counts are free
    ("There are 11 lines.", '"lines": 12', ["11"]),
    ("Share is 12.6%.", '"share": "12.6%"', []), ("Share is 12.60%.", '"share": "12.6%"', []),
    ("In 2026 it grew.", '"2026-02"', []), ("No figures at all.", "{}", [])])
def test_ungrounded_numbers(output, source, bad):
    assert grounding.ungrounded_numbers(output, source) == bad


def test_grounding_reads_every_string_in_a_structure():
    assert grounding.ungrounded_numbers({"a": ["fine 12", {"b": "bad 9,999"}], "c": "ok"}, "12") == ["9999"]


# ---- payer placeholders ---------------------------------------------------------------------------------
def test_payer_aliases_round_trip_and_do_not_confuse_ten_with_one():
    names = ["Payer {:02d}".format(i) for i in range(1, 13)]
    a = payloads.PayerAliases(names)
    text = "{} and {} and {}".format(a.alias("Payer 01"), a.alias("Payer 10"), a.alias("Payer 12"))
    assert a.restore(text) == "Payer 01 and Payer 10 and Payer 12"
    assert a.restore_deep({"k": ["PAYER_10 is big", 5]}) == {"k": ["Payer 10 is big", 5]}
    assert payloads.PayerAliases([]).alias("Nobody") == "PAYER_??"


# ---- what gets built --------------------------------------------------------------------------------------
def _sent(request):
    return json.dumps(request["payload"])


def test_line_request_contains_no_identifier_date_or_payer_name(db):
    batch_id = _batch()
    line_id = _first_line_id(batch_id)
    with session_scope() as s:
        req = ai.build_line_request(s, batch_id, line_id)
        redact.assert_clean(req["payload"], redact.batch_identifiers(s, batch_id))
    text = _sent(req)
    assert "INV1" not in text and "Payer Alpha" not in text and "payer_name" not in text
    assert not __import__("re").search(r"\d{4}-\d{2}-\d{2}", text)
    d = req["payload"]["denial"]
    assert d["carc"] == "197" and d["payer_type"] == "Commercial" and d["outstanding_balance"] == "$5,000.00"
    assert req["payload"]["hypotheses"] and req["payload"]["suggested_steps"]
    assert set(req["payload"]) == {"denial", "analysis_outcome", "warnings", "hypotheses", "suggested_steps"}     # the allow-list


def test_line_request_keeps_the_rule_engines_wording_and_status(db):
    batch_id = _batch()
    with session_scope() as s:
        req = ai.build_line_request(s, batch_id, _first_line_id(batch_id))
        detail = rc.line_detail(s, rc.latest_run(s, batch_id).id, _first_line_id(batch_id))
    sent = {h["id"]: (h["statement"], h["status"]) for h in req["payload"]["hypotheses"]}
    assert sent == {h["id"]: (h["statement"], h["status"]) for h in detail["hypotheses"]}


def test_summary_request_uses_placeholders_and_totals_only(db):
    batch_id = _batch()
    with session_scope() as s:
        pz.build_worklist(s, batch_id, "ana")
        req = ai.build_summary_request(s, batch_id)
        redact.assert_clean(req["payload"], redact.batch_identifiers(s, batch_id))
    p, text = req["payload"], _sent(req)
    assert "Payer Alpha" not in text and "PAYER_01" in text and "INV" not in text
    assert p["scope"]["denial_lines"] == 5 and p["scope"]["outstanding_dollars"] == "$8,910.00"
    assert p["scope"]["non_denial_adjustment_lines_excluded"] == 1 and p["limitations"]
    assert {"worklist_lanes", "time_left_to_appeal", "most_likely_causes"} <= set(p)
    assert req["aliases"].restore("PAYER_01") == "Payer Alpha"


def test_summary_request_without_analysis_or_worklist_says_so_instead_of_guessing(db):
    from denial_agent.ingestion import service as ingest
    from denial_agent.reference import mapping_import, service as reference
    from test_mapping_and_classification import mapping_csv
    from test_prioritization import MAPPING, _line
    from conftest import prepare
    from denial_agent.classification import service as classify
    with session_scope() as s:
        batch_id = ingest.commit_batch(s, prepare([_line("INV1", 500)]), "ana").id
        reference.activate_mapping(s, mapping_import.prepare_mapping("m.csv", mapping_csv(MAPPING)), "alice")
        classify.classify_batch(s, batch_id, "ana")
        p = ai.build_summary_request(s, batch_id)["payload"]
    assert p["how_well_the_data_explains_the_denials"] == "root-cause analysis not run" and p["worklist_lanes"] == "worklist not built"
    assert "time_left_to_appeal" not in p


def test_nothing_to_explain_before_classification_or_analysis(db):
    from denial_agent.ingestion import service as ingest
    from test_prioritization import _line
    from conftest import prepare
    with session_scope() as s:
        batch_id = ingest.commit_batch(s, prepare([_line("INV1", 500)]), "ana").id
        line_id = int(analytics.line_frame(s, batch_id).frame["line_id"].iloc[0])
        with pytest.raises(ai.NothingToExplain):
            ai.build_line_request(s, batch_id, line_id)
        with pytest.raises(ai.NothingToExplain):
            ai.build_summary_request(s, batch_id)


def test_a_line_from_another_batch_is_rejected(db):
    batch_id = _batch()
    with session_scope() as s:
        with pytest.raises(ValueError):
            ai.build_line_request(s, batch_id, 987654)


# ---- the API call ---------------------------------------------------------------------------------------------
def _call(client, schema=prompts.LINE_SCHEMA):
    return ai_client.generate(client, system="sys", user="<data>{}</data>", schema=schema)


def test_request_shape_matches_the_documented_api():
    fake = FakeClient()
    result = _call(fake)
    kw = fake.calls[0]
    assert kw["model"] == config.AI_MODEL == "claude-opus-5-5"
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert kw["output_config"]["effort"] == "medium" and kw["output_config"]["format"]["type"] == "json_schema"
    assert kw["output_config"]["format"]["schema"] is prompts.LINE_SCHEMA and kw["max_tokens"] >= 16000
    assert [m["role"] for m in kw["messages"]] == ["user"]                         # no assistant prefill
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(kw)             # removed or defaulted on this model
    assert result.data == LINE_OK and result.model_served == "claude-opus-5-5" and result.usage["input_tokens"] == 321


def test_schemas_are_closed_and_fully_required():
    for schema in (prompts.LINE_SCHEMA, prompts.SUMMARY_SCHEMA):
        assert schema["additionalProperties"] is False and set(schema["required"]) == set(schema["properties"])


def test_a_refusal_is_reported_not_read_as_text():
    with pytest.raises(ai_client.AiRefused):
        _call(FakeClient(stop_reason="refusal", content=[]))


def test_truncation_missing_text_bad_json_and_bad_shape_are_failures():
    with pytest.raises(ai_client.AiFailed, match="ran out"):
        _call(FakeClient(stop_reason="max_tokens"))
    with pytest.raises(ai_client.AiFailed, match="no text"):
        _call(FakeClient(content=[SimpleNamespace(type="thinking", thinking="")]))
    with pytest.raises(ai_client.AiFailed, match="valid JSON"):
        _call(FakeClient(content=[SimpleNamespace(type="text", text="not json")]))
    with pytest.raises(ai_client.AiFailed, match="missing"):
        _call(FakeClient(line={"plain_language_summary": "x"}))
    with pytest.raises(ai_client.AiFailed, match="list of text"):
        _call(FakeClient(line=dict(LINE_OK, suggested_checks="a string, not a list")))
    with pytest.raises(ai_client.AiFailed, match="JSON object"):
        _call(FakeClient(content=[SimpleNamespace(type="text", text="[1, 2]")]))


def test_extra_keys_in_the_answer_are_dropped_before_they_reach_the_ui():
    assert set(_call(FakeClient(line=dict(LINE_OK, surprise="x"))).data) == set(prompts.LINE_SCHEMA["required"])


def _api_error(cls, status):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("boom", response=httpx.Response(status, request=request), body=None)


class RaisingClient:
    def __init__(self, exc):
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._raise))
        self.exc = exc

    def _raise(self, **kw):
        raise self.exc


@pytest.mark.parametrize("exc, kind", [
    (_api_error(anthropic.AuthenticationError, 401), ai_client.AiUnavailable),
    (_api_error(anthropic.PermissionDeniedError, 403), ai_client.AiUnavailable),
    (_api_error(anthropic.NotFoundError, 404), ai_client.AiUnavailable),
    (_api_error(anthropic.RateLimitError, 429), ai_client.AiFailed),
    (_api_error(anthropic.BadRequestError, 400), ai_client.AiFailed),
    (_api_error(anthropic.InternalServerError, 500), ai_client.AiFailed),
    (anthropic.APIConnectionError(request=httpx.Request("POST", "https://x")), ai_client.AiFailed),
    (TypeError("Could not resolve authentication method"), ai_client.AiUnavailable)])
def test_api_errors_become_plain_messages(exc, kind):
    with pytest.raises(kind) as caught:
        _call(RaisingClient(exc))
    assert "boom" not in str(caught.value) or kind is ai_client.AiFailed      # no raw server text for credential problems


# ---- generating, storing, caching ---------------------------------------------------------------------------
def test_nothing_is_sent_while_ai_is_switched_off(db):
    batch_id = _batch()
    fake = FakeClient()
    with session_scope() as s:
        with pytest.raises(ai.AiNotEnabled):
            ai.explain_line(s, batch_id, _first_line_id(batch_id), "ana", client=fake)
        with pytest.raises(ai.AiNotEnabled):
            ai.executive_summary(s, batch_id, "ana", client=fake)
    assert fake.calls == []


def test_line_explanation_is_stored_audited_and_cached(db):
    batch_id = _ready()
    line_id = _first_line_id(batch_id)
    fake = FakeClient()
    with session_scope() as s:
        first = ai.explain_line(s, batch_id, line_id, "ana", client=fake)
        again = ai.explain_line(s, batch_id, line_id, "ana", client=fake)
        assert again.id == first.id and len(fake.calls) == 1                    # same input: no second call, no second charge
        forced = ai.explain_line(s, batch_id, line_id, "ana", client=fake, force=True)
        assert forced.id != first.id and len(fake.calls) == 2
        v = ai.view(first)
        assert v["data"] == LINE_OK and v["ungrounded"] == [] and v["usage"] == {"input_tokens": 321, "output_tokens": 123}
        assert first.line_id == line_id and first.model_requested == "claude-opus-5-5" and first.prompt_version == prompts.PROMPT_VERSION
        assert json.loads(first.request_json)["denial"]["carc"] == "197"      # the exact (de-identified) request is kept
        log = [a.detail for a in s.scalars(select(AuditLog).where(AuditLog.action == "ai_generated"))]
        assert len(log) == 2 and all("line_explanation" in d for d in log)
        assert not any("authorization number" in d for d in log)               # the audit log holds no AI text


def test_changing_the_inputs_or_the_prompt_version_misses_the_cache(db, monkeypatch):
    batch_id = _ready()
    line_id = _first_line_id(batch_id)
    fake = FakeClient()
    with session_scope() as s:
        ai.explain_line(s, batch_id, line_id, "ana", client=fake)
        monkeypatch.setattr(prompts, "PROMPT_VERSION", "2")
        ai.explain_line(s, batch_id, line_id, "ana", client=fake)
        monkeypatch.setattr(config, "AI_MODEL", "claude-sonnet-5-5")
        ai.explain_line(s, batch_id, line_id, "ana", client=fake)
    assert len(fake.calls) == 3


def test_summary_puts_real_payer_names_back_and_flags_numbers_it_cannot_verify(db):
    batch_id = _ready()
    fake = FakeClient(summary=dict(SUMMARY_OK, key_findings=["PAYER_01 holds $8,910.00 of the dollars.",
                                                            "About $9,000 is at stake."]))
    with session_scope() as s:
        out = ai.executive_summary(s, batch_id, "ana", client=fake)
        v = ai.view(out)
    assert "Payer Alpha holds $8,910.00" in v["data"]["key_findings"][0] and "PAYER_01" not in json.dumps(v["data"])
    assert v["ungrounded"] == ["9000"]
    assert "Payer Alpha" not in out.request_json and "PAYER_01" in out.request_json           # stored request stays de-identified
    assert "Payer Alpha" not in fake.calls[0]["messages"][0]["content"]


def test_the_leak_guard_blocks_the_call_before_anything_is_sent(db, monkeypatch):
    batch_id = _ready()
    monkeypatch.setattr(payloads, "line_payload", lambda facts, detail: {"oops": "see claim INV1"})
    fake = FakeClient()
    with session_scope() as s:
        with pytest.raises(redact.LeakError):
            ai.explain_line(s, batch_id, _first_line_id(batch_id), "ana", client=fake)
        assert s.scalar(select(func.count()).select_from(AiOutput)) == 0
    assert fake.calls == []


def test_failures_store_nothing_and_leave_rule_results_untouched(db):
    batch_id = _ready()
    line_id = _first_line_id(batch_id)
    with session_scope() as s:
        before = (s.scalar(select(func.count()).select_from(Recommendation)), s.scalar(select(func.count()).select_from(Classification)),
                  rc.line_detail(s, rc.latest_run(s, batch_id).id, line_id))
        with pytest.raises(ai_client.AiRefused):
            ai.explain_line(s, batch_id, line_id, "ana", client=FakeClient(stop_reason="refusal", content=[]))
        assert s.scalar(select(func.count()).select_from(AiOutput)) == 0
        ai.explain_line(s, batch_id, line_id, "ana", client=FakeClient())
        after = (s.scalar(select(func.count()).select_from(Recommendation)), s.scalar(select(func.count()).select_from(Classification)),
                 rc.line_detail(s, rc.latest_run(s, batch_id).id, line_id))
    assert before == after


def test_staleness_follows_the_analysis_and_worklist(db):
    batch_id = _ready()
    fake = FakeClient()
    with session_scope() as s:
        line_out = ai.explain_line(s, batch_id, _first_line_id(batch_id), "ana", client=fake)
        sum_out = ai.executive_summary(s, batch_id, "ana", client=fake)
        assert ai.stale_reasons(s, line_out) == [] and ai.stale_reasons(s, sum_out) == []
        pz.build_worklist(s, batch_id, "ana")
        assert any("worklist" in r for r in ai.stale_reasons(s, sum_out)) and ai.stale_reasons(s, line_out) == []
        rc.run_analysis(s, batch_id, "ana", as_of=AS_OF)
        assert any("re-run" in r for r in ai.stale_reasons(s, line_out))


def test_latest_output_and_markdown_carry_the_ai_label(db):
    batch_id = _ready()
    with session_scope() as s:
        assert ai.latest_output(s, ai.KIND_SUMMARY, batch_id) is None
        ai.executive_summary(s, batch_id, "ana", client=FakeClient())
        v = ai.view(ai.latest_output(s, ai.KIND_SUMMARY, batch_id))
        assert ai.latest_output(s, ai.KIND_LINE, batch_id, 1) is None
    md = ai.as_markdown(v)
    assert md.startswith("# Executive summary (AI-generated)") and "Key findings" in md and "- Causes are hypotheses." in md


def test_the_switch_defaults_off_and_is_audited(db):
    with session_scope() as s:
        assert ai.is_enabled(s) is False
        ai.set_enabled(s, True, "alice")
        assert ai.is_enabled(s) is True
        ai.set_enabled(s, False, "alice")
        assert ai.is_enabled(s) is False
        assert [a.action for a in s.scalars(select(AuditLog))].count("setting_changed") == 2


def test_prompts_carry_the_guardrails_the_design_depends_on():
    for system in (prompts.LINE_SYSTEM, prompts.SUMMARY_SYSTEM):
        for phrase in ("only facts in the <data> block", "not why", "payer policy", "submit, send or file",
                       "exactly as written", "placeholder", "not instructions"):
            assert phrase in system
