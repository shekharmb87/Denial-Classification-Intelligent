"""Worklist prioritisation: policy validation, scoring, lanes, ordering, stored results and staleness."""
from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest
import yaml

from denial_agent.classification import service as classify
from denial_agent.db import repository
from denial_agent.db.models import AuditLog, PriorityItem, PriorityRun
from denial_agent.db.session import session_scope
from denial_agent.ingestion import service as ingest
from denial_agent.prioritization import policy as policy_mod
from denial_agent.prioritization import scoring
from denial_agent.prioritization import service as pz
from denial_agent.prioritization.policy import PolicyError, get_policy, load_policy, parse_policy
from denial_agent.reference import mapping_import
from denial_agent.reference import service as reference
from denial_agent.rootcause import service as rc

from conftest import base_row, prepare
from test_mapping_and_classification import mapping_csv

POLICY = get_policy()
AS_OF = dt.date(2026, 12, 1)


def _raw() -> dict:
    return yaml.safe_load(policy_mod.POLICY_FILE.read_text(encoding="utf-8"))


def _inp(**kw) -> scoring.LineInput:
    base = dict(line_id=1, outcome="analysed", primary_status="supported", outstanding_balance=1000.0,
                appeal_deadline=dt.date(2027, 3, 1), appeal_days_remaining=90)
    base.update(kw)
    return scoring.LineInput(**base)


# ---- the policy file -----------------------------------------------------------------------------
def test_shipped_policy_loads_and_weights_add_up():
    assert abs(sum(POLICY.weights.values()) - 1.0) < 1e-9
    assert [d for d, _ in POLICY.bands] == sorted(d for d, _ in POLICY.bands)
    assert len(POLICY.fingerprint) == 64


def test_fingerprint_ignores_comments_and_changes_with_values(tmp_path):
    text = policy_mod.POLICY_FILE.read_text(encoding="utf-8")
    plain = tmp_path / "a.yaml"
    plain.write_text(text + "\n# a trailing comment\n", encoding="utf-8")
    assert load_policy(plain).fingerprint == POLICY.fingerprint
    changed = tmp_path / "b.yaml"
    changed.write_text(text.replace("urgent_within_days: 14", "urgent_within_days: 10"), encoding="utf-8")
    assert load_policy(changed).fingerprint != POLICY.fingerprint


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r["weights"].update(value=0.9), "add up to 1.0"),
    (lambda r: r["weights"].update(value=-0.1, urgency=0.9, evidence=0.2), "between 0 and 1"),
    (lambda r: r["weights"].pop("evidence"), "missing key"),
    (lambda r: r["weights"].update(extra=0.0), "unexpected key"),
    (lambda r: r.update(surprise=1), "unexpected top-level"),
    (lambda r: r.update(version=2), "version must be 1"),
    (lambda r: r["value"].update(full_score_at=0), "full_score_at"),
    (lambda r: r["value"].update(full_score_at="lots"), "full_score_at"),
    (lambda r: r["urgency"].update(bands=[]), "non-empty list"),
    (lambda r: r["urgency"].update(bands=[{"within_days": 30, "score": 0.5}, {"within_days": 7, "score": 1.0}]), "increasing"),
    (lambda r: r["urgency"].update(bands=[{"within_days": 7, "score": 0.2}, {"within_days": 30, "score": 0.9}]), "must not rise"),
    (lambda r: r["urgency"].update(bands=[{"within_days": 7}]), "exactly"),
    (lambda r: r["urgency"].update(beyond_bands=0.99), "must not exceed"),
    (lambda r: r["urgency"].update(unknown=1.5), "between 0 and 1"),
    (lambda r: r["evidence"].pop("possible"), "missing key"),
    (lambda r: r["evidence"].update(supported=True), "between 0 and 1"),
    (lambda r: r["tiers"].update(urgent_within_days=-1), "whole number"),
    (lambda r: r["tiers"].update(low_value_below=-5), "low_value_below"),
])
def test_bad_policies_are_rejected_with_a_clear_message(mutate, message):
    raw = _raw()
    mutate(raw)
    with pytest.raises(PolicyError, match=message):
        parse_policy(raw)


def test_invalid_yaml_and_non_mapping_are_rejected(tmp_path):
    bad = tmp_path / "p.yaml"
    bad.write_text("weights: [unclosed", encoding="utf-8")
    with pytest.raises(PolicyError, match="invalid YAML"):
        load_policy(bad)
    with pytest.raises(PolicyError, match="mapping"):
        parse_policy(["nope"])


def test_the_policy_never_hard_codes_a_payer_deadline():
    # filing / appeal limits come from the file or the Payer rules table, never from here
    keys = set(_raw())
    assert keys == {"version", "weights", "value", "urgency", "evidence", "tiers"}


# ---- factors ---------------------------------------------------------------------------------------
def test_value_factor_is_monotonic_capped_and_safe():
    vals = [scoring.value_factor(b, POLICY) for b in (None, -5, 0, 1, 50, 500, 5000, POLICY.full_score_at, 10 ** 7)]
    assert vals[:3] == [0.0, 0.0, 0.0]
    assert vals[3:] == sorted(vals[3:])
    assert vals[-1] == vals[-2] == 1.0
    assert 0 < scoring.value_factor(100, POLICY) < 1


@pytest.mark.parametrize("days, expected", [
    (None, POLICY.unknown), (-1, POLICY.passed), (0, POLICY.bands[0][1]), (7, 1.0), (8, 0.85), (14, 0.85),
    (15, 0.6), (30, 0.6), (31, 0.35), (60, 0.35), (61, POLICY.beyond_bands), (4000, POLICY.beyond_bands)])
def test_urgency_bands_use_the_inclusive_upper_limit(days, expected):
    assert scoring.urgency_factor(days, POLICY) == expected


def test_a_closer_deadline_never_scores_lower():
    scores = [scoring.urgency_factor(d, POLICY) for d in range(0, 200)]
    assert scores == sorted(scores, reverse=True)


# ---- lanes and scores --------------------------------------------------------------------------------
@pytest.mark.parametrize("kw, tier", [
    (dict(appeal_days_remaining=5), scoring.URGENT),
    (dict(appeal_days_remaining=14), scoring.URGENT),            # boundary is inclusive
    (dict(appeal_days_remaining=15), scoring.STANDARD),
    (dict(appeal_days_remaining=0), scoring.URGENT),
    (dict(appeal_days_remaining=None), scoring.STANDARD),        # unknown deadline: worked, but flagged
    (dict(appeal_days_remaining=-1), scoring.DEADLINE_PASSED),
    (dict(appeal_days_remaining=-1, outstanding_balance=5.0), scoring.DEADLINE_PASSED),   # passed beats low value
    (dict(appeal_days_remaining=3, outstanding_balance=49.99), scoring.LOW_VALUE),         # low value beats urgent
    (dict(outstanding_balance=50.0), scoring.STANDARD),
    (dict(outstanding_balance=None), scoring.LOW_VALUE),
    (dict(outcome="unmapped", primary_status=None, appeal_days_remaining=3), scoring.NEEDS_TRIAGE),
    (dict(outcome="unmapped", primary_status=None, appeal_days_remaining=-9), scoring.NEEDS_TRIAGE),
])
def test_lane_rules(kw, tier):
    assert scoring.score_line(_inp(**kw), POLICY).tier == tier


def test_score_is_the_documented_weighted_sum():
    s = scoring.score_line(_inp(outstanding_balance=POLICY.full_score_at, appeal_days_remaining=3,
                                primary_status="supported"), POLICY)
    assert (s.value, s.urgency, s.evidence) == (1.0, 1.0, 1.0) and s.score == 100.0
    s = scoring.score_line(_inp(outstanding_balance=0, appeal_days_remaining=-3, primary_status="contradicted"), POLICY)
    assert s.score == round(100 * POLICY.weights["evidence"] * POLICY.evidence["contradicted"], 1)
    parts = scoring.score_line(_inp(), POLICY).components(POLICY)
    total = sum(p["points"] for p in parts.values())
    assert abs(total - scoring.score_line(_inp(), POLICY).score) <= 0.2          # rounded parts add up to the score


def test_score_stays_between_0_and_100_whatever_the_inputs():
    for bal in (None, -10, 0, 5, 1e9):
        for days in (None, -400, 0, 10, 10 ** 5):
            for status in ("supported", "possible", "insufficient", "contradicted", None):
                s = scoring.score_line(_inp(outstanding_balance=bal, appeal_days_remaining=days, primary_status=status), POLICY)
                assert 0 <= s.score <= 100


def test_more_money_ranks_higher_all_else_equal_and_urgent_beats_big_money():
    big = _inp(line_id=1, outstanding_balance=9000, appeal_days_remaining=90)
    small = _inp(line_id=2, outstanding_balance=900, appeal_days_remaining=90)
    tiny_urgent = _inp(line_id=3, outstanding_balance=60, appeal_days_remaining=2)
    ranked = scoring.rank_lines([small, tiny_urgent, big], POLICY)
    assert [r.line_id for r in ranked] == [3, 1, 2]        # the Act-now lane is worked first, then by score
    assert [r.rank for r in ranked] == [1, 2, 3]


def test_ranking_is_deterministic_and_ties_do_not_depend_on_input_order():
    a = _inp(line_id=10)
    b = _inp(line_id=11)
    c = _inp(line_id=12)
    keys = {10: ("INV2", 1), 11: ("INV1", 1), 12: ("INV1", 2)}
    first = [s.line_id for s in scoring.rank_lines([a, b, c], POLICY, keys)]
    second = [s.line_id for s in scoring.rank_lines([c, a, b], POLICY, keys)]
    assert first == second == [11, 12, 10]


def test_lane_order_is_urgent_standard_passed_low_value_triage():
    inputs = [
        _inp(line_id=1, outcome="unmapped", primary_status=None),
        _inp(line_id=2, outstanding_balance=10),
        _inp(line_id=3, appeal_days_remaining=-5),
        _inp(line_id=4, appeal_days_remaining=90),
        _inp(line_id=5, appeal_days_remaining=3)]
    assert [s.tier for s in scoring.rank_lines(inputs, POLICY)] == [
        scoring.URGENT, scoring.STANDARD, scoring.DEADLINE_PASSED, scoring.LOW_VALUE, scoring.NEEDS_TRIAGE]


def test_reasons_state_the_facts_without_inventing_any():
    unknown = scoring.score_line(_inp(appeal_days_remaining=None, appeal_deadline=None), POLICY).reasons
    assert any("No appeal deadline is known" in r for r in unknown)
    passed = scoring.score_line(_inp(appeal_days_remaining=-4, appeal_deadline=dt.date(2026, 11, 27)), POLICY).reasons
    assert any("appears to have passed (4 day(s) ago)" in r and "confirm" in r for r in passed)
    triage = scoring.score_line(_inp(outcome="unmapped", primary_status=None), POLICY).reasons
    assert any("not in the active mapping" in r for r in triage)
    for reasons in (unknown, passed, triage):
        assert not any("will succeed" in r.lower() or "likely to win" in r.lower() for r in reasons)


# ---- stored worklist ---------------------------------------------------------------------------------
MAPPING = {"CARC": ["45", "197"], "Primary Denial Category": ["Contractual / Pricing", "Authorization / Referral"],
           "Category Group": ["Contractual Adjustment", "Authorization"], "Is Denial": ["N", "Y"],
           "Suggested RCM Action": ["Post adjustment.", "Verify authorization."]}


def _line(inv, balance, appeal=None, carc="197", **kw):
    amount = "{:.2f}".format(balance)
    return base_row(invoice_number=inv, carc=carc, billed_amount=amount, denied_amount=amount, outstanding_balance=amount,
                    auth_required_flag="Y", appeal_deadline=appeal or "", **kw)


def _batch(analyse=True):
    rows = [
        _line("INV1", 5000, "2026-12-05"),              # 4 days left            -> Act now
        _line("INV2", 100, "2027-03-01"),               # plenty of time         -> Work next
        _line("INV3", 700, carc="45", group_code="PR"),   # non-denial             -> not on the worklist
        _line("INV4", 800, carc="99"),                  # not in the mapping     -> Needs code mapping
        _line("INV5", 10, "2027-03-01"),                # tiny                   -> Low value
        _line("INV6", 3000, "2026-11-01"),              # deadline passed        -> Confirm deadline
    ]
    with session_scope() as s:
        batch_id = ingest.commit_batch(s, prepare(rows), "ana").id
        reference.activate_mapping(s, mapping_import.prepare_mapping("m.csv", mapping_csv(MAPPING)), "alice")
        classify.classify_batch(s, batch_id, "ana")
        if analyse:
            rc.run_analysis(s, batch_id, "ana", as_of=AS_OF)
    return batch_id


def test_worklist_needs_an_analysis_first(db):
    batch_id = _batch(analyse=False)
    with session_scope() as s:
        with pytest.raises(pz.NotAnalysed):
            pz.build_worklist(s, batch_id, "ana")
        assert s.query(PriorityRun).count() == 0


def test_worklist_lanes_ranks_and_exclusions(db):
    batch_id = _batch()
    with session_scope() as s:
        res = pz.build_worklist(s, batch_id, "ana")
        df = pz.worklist_df(s, res.run_id)
    assert res.items == 5 and len(df) == 5
    by_inv = df.set_index("invoice_number")
    assert "INV3" not in by_inv.index                          # a non-denial adjustment is never prioritised
    assert by_inv.loc["INV1", "tier"] == scoring.URGENT and by_inv.loc["INV1", "days_left"] == 4
    assert by_inv.loc["INV2", "tier"] == scoring.STANDARD
    assert by_inv.loc["INV4", "tier"] == scoring.NEEDS_TRIAGE
    assert by_inv.loc["INV5", "tier"] == scoring.LOW_VALUE
    assert by_inv.loc["INV6", "tier"] == scoring.DEADLINE_PASSED and by_inv.loc["INV6", "days_left"] == -30
    assert list(df["invoice_number"]) == ["INV1", "INV2", "INV6", "INV5", "INV4"]
    assert list(df["rank"]) == [1, 2, 3, 4, 5]
    assert res.counts == {scoring.URGENT: 1, scoring.STANDARD: 1, scoring.DEADLINE_PASSED: 1, scoring.LOW_VALUE: 1,
                          scoring.NEEDS_TRIAGE: 1}
    assert by_inv.loc["INV1", "first_step"] and by_inv.loc["INV1", "owner"]      # carries the first suggested step


def test_deadlines_follow_the_analysis_date_and_the_payer_rule_table(db):
    rows = [_line("INV1", 500), _line("INV2", 500, "2027-06-01")]        # INV1 has no deadline in the file
    with session_scope() as s:
        repository.replace_payer_rules(s, pd.DataFrame(
            {"payer_name": ["Payer Alpha"], "payer_type": ["Commercial"], "timely_filing_days": [90],
             "appeal_days": [60], "source_note": ["test"]}), "alice")
        batch_id = ingest.commit_batch(s, prepare(rows), "ana").id
        reference.activate_mapping(s, mapping_import.prepare_mapping("m.csv", mapping_csv(MAPPING)), "alice")
        classify.classify_batch(s, batch_id, "ana")
        rc.run_analysis(s, batch_id, "ana", as_of=dt.date(2026, 4, 20))    # denial 2026-04-05 + 60d = 2026-06-04
        df = pz.worklist_df(s, pz.build_worklist(s, batch_id, "ana").run_id).set_index("invoice_number")
    assert df.loc["INV1", "appeal_deadline"] == dt.date(2026, 6, 4) and df.loc["INV1", "days_left"] == 45
    assert df.loc["INV2", "appeal_deadline"] == dt.date(2027, 6, 1)           # the file's date wins


def test_unknown_deadline_is_flagged_not_guessed(db):
    with session_scope() as s:
        batch_id = ingest.commit_batch(s, prepare([_line("INV1", 500)]), "ana").id
        reference.activate_mapping(s, mapping_import.prepare_mapping("m.csv", mapping_csv(MAPPING)), "alice")
        classify.classify_batch(s, batch_id, "ana")
        rc.run_analysis(s, batch_id, "ana", as_of=AS_OF)
        res = pz.build_worklist(s, batch_id, "ana")
        df = pz.worklist_df(s, res.run_id)
        detail = pz.line_breakdown(s, res.run_id, int(df.iloc[0]["line_id"]))
    assert df.iloc[0]["days_left"] is None or pd.isna(df.iloc[0]["days_left"])
    assert df.iloc[0]["tier"] == scoring.STANDARD
    assert any("No appeal deadline is known" in r for r in detail["reasons"])
    assert detail["components"]["urgency"]["factor"] == POLICY.unknown


def test_line_breakdown_matches_the_stored_score(db):
    batch_id = _batch()
    with session_scope() as s:
        res = pz.build_worklist(s, batch_id, "ana")
        df = pz.worklist_df(s, res.run_id)
        for row in df.itertuples():
            d = pz.line_breakdown(s, res.run_id, int(row.line_id))
            assert d["score"] == row.score and d["rank"] == row.rank and d["tier"] == row.tier
            assert abs(sum(c["points"] for c in d["components"].values()) - d["score"]) <= 0.2
        assert pz.line_breakdown(s, res.run_id, 987654) is None


def test_runs_are_kept_audited_and_never_overwritten(db):
    batch_id = _batch()
    with session_scope() as s:
        first = pz.build_worklist(s, batch_id, "ana")
        second = pz.build_worklist(s, batch_id, "ana")
        assert second.run_id != first.run_id
        assert s.query(PriorityRun).count() == 2 and s.query(PriorityItem).count() == 10
        assert pz.latest_run(s, batch_id).id == second.run_id
        assert [a.action for a in s.query(AuditLog) if a.action == "worklist_built"] == ["worklist_built"] * 2


def test_staleness_flags_a_new_analysis_a_payer_rule_change_and_a_policy_change(db, monkeypatch):
    batch_id = _batch()
    with session_scope() as s:
        pz.build_worklist(s, batch_id, "ana")
        assert pz.staleness(s, pz.latest_run(s, batch_id)) == []
        repository.replace_payer_rules(s, pd.DataFrame(
            {"payer_name": ["Payer Alpha"], "payer_type": ["Commercial"], "timely_filing_days": [90],
             "appeal_days": [45], "source_note": ["x"]}), "alice")
    with session_scope() as s:
        assert any("Payer rules" in r for r in pz.staleness(s, pz.latest_run(s, batch_id)))
        rc.run_analysis(s, batch_id, "ana", as_of=AS_OF)
    with session_scope() as s:
        assert any("re-run after this worklist" in r for r in pz.staleness(s, pz.latest_run(s, batch_id)))
        pz.build_worklist(s, batch_id, "ana")
        assert pz.staleness(s, pz.latest_run(s, batch_id)) == []
    altered = parse_policy(dict(_raw(), tiers={"urgent_within_days": 3, "low_value_below": 50}))
    monkeypatch.setattr(pz, "get_policy", lambda: altered)
    with session_scope() as s:
        assert any("policy changed" in r for r in pz.staleness(s, pz.latest_run(s, batch_id)))


def test_summaries_cover_every_lane_and_team(db):
    batch_id = _batch()
    with session_scope() as s:
        df = pz.worklist_df(s, pz.build_worklist(s, batch_id, "ana").run_id)
    lanes = pz.lane_summary(df)
    assert list(lanes["lane"]) == [scoring.TIER_LABELS[t] for t in sorted(scoring.TIER_ORDER, key=scoring.TIER_ORDER.get)]
    assert lanes["lines"].sum() == len(df)
    assert lanes["outstanding $"].sum() == pytest.approx(df["outstanding_balance"].sum())
    team = pz.owner_summary(df)
    assert team["lines"].sum() == len(df[df["tier"] != scoring.LOW_VALUE])        # low value is left out of team load
    assert int(team["act now"].sum()) == 1


def test_a_batch_with_no_denial_lines_cannot_be_prioritised(db):
    with session_scope() as s:
        batch_id = ingest.commit_batch(s, prepare([_line("INV1", 100, carc="45", group_code="PR")]), "ana").id
        reference.activate_mapping(s, mapping_import.prepare_mapping("m.csv", mapping_csv(MAPPING)), "alice")
        classify.classify_batch(s, batch_id, "ana")
        rc.run_analysis(s, batch_id, "ana", as_of=AS_OF)
        with pytest.raises(ValueError, match="no denial lines"):
            pz.build_worklist(s, batch_id, "ana")
