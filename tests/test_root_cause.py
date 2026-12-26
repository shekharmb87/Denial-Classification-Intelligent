"""Root-cause rules, evidence contexts, the engine's status logic, and the stored results."""
from __future__ import annotations

import datetime as dt
import random
import re
import textwrap
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
import pytest
import yaml

from denial_agent import synthetic
from denial_agent.auth import users
from denial_agent.classification import service as classify
from denial_agent.db import repository
from denial_agent.db import session as db_session
from denial_agent.db.models import AnalysisRun, AuditLog, Recommendation
from denial_agent.db.session import session_scope
from denial_agent.ingestion import service as ingest
from denial_agent.reference import mapping_import as mi
from denial_agent.reference import service as reference
from denial_agent.rootcause import context as ctx_mod
from denial_agent.rootcause import engine
from denial_agent.rootcause import model as m
from denial_agent.rootcause import rules as rules_mod
from denial_agent.rootcause import service as rc
from denial_agent.rootcause.rules import RuleConfigError, get_ruleset, load_rules

ROOT = Path(__file__).resolve().parents[1]
REAL_V2 = ROOT / "X12_CARC_Denial_Category_Mapping_v2.xlsx"
AS_OF = dt.date(2026, 12, 1)
NPI_A = synthetic._npi(random.Random(1))
NPI_B = synthetic._npi(random.Random(2))
RULESET = get_ruleset()


# ---- helpers ------------------------------------------------------------------------------------
def _row(**kw) -> Dict:
    row = dict(
        line_id=1, invoice_id=1, invoice_number="INV1", payer_key="PAYER ALPHA", payer_name="Payer Alpha",
        payer_type="Commercial", date_of_service=dt.date(2026, 3, 1), claim_submission_date=dt.date(2026, 3, 10),
        denial_date=dt.date(2026, 4, 5), claim_frequency_code="1", place_of_service="11", rendering_npi=NPI_A,
        billing_npi=NPI_B, auth_required_flag="Y", auth_number=None, eligibility_verified_flag="Y",
        coverage_active_flag="Y", prior_payer_paid=None, timely_filing_deadline=None, appeal_deadline=None,
        line_number=1, cpt_hcpcs="99213", modifiers=None, outstanding_balance=100.0, group_code="CO", carc="197",
        rarc=None, status="mapped", category="Authorization", subcategory=None, category_group="Authorization",
        is_denial="Y", needs_rarc_rule=False, suggested_action=None)
    row.update(kw)
    return row


def _witness() -> Dict:
    """A different invoice that has a value in every 'blank means none' column, so blanks elsewhere read as absent."""
    return _row(line_id=99, invoice_id=99, invoice_number="WIT", auth_number="A1", prior_payer_paid=10.0,
                modifiers="25", cpt_hcpcs="99214", carc="45", category_group="Contractual Adjustment",
                category="Contractual", is_denial="N")


def analyse(*rows: Dict, witness: bool = True, payer_rules: Optional[Dict] = None, ruleset=None, as_of=AS_OF,
            enrollment: Optional[Dict] = None):
    data = list(rows) + ([_witness()] if witness else [])
    out = rc.analyse_frame(pd.DataFrame(data), payer_rules if payer_rules is not None else {}, as_of, ruleset or RULESET,
                           enrollment)
    return out[0] if len(rows) == 1 else out


def hyp(analysis, hid):
    return next(h for h in analysis.hypotheses if h.hypothesis_id == hid)


def actions(analysis) -> List[str]:
    return [r.action_id for r in analysis.recommendations]


def write_rules(tmp_path: Path, **files: str) -> Path:
    d = tmp_path / "rules"
    d.mkdir()
    for name, body in files.items():
        (d / (name + ".yaml")).write_text(textwrap.dedent(body), encoding="utf-8")
    return d


MINIMAL = """
    rule_id: R1
    title: t
    applies_to: {category_group: [Authorization]}
    hypotheses:
      - id: H1
        statement: something
        actions: [VERIFY_WITH_PAYER]
"""


# ---- shipped rule files ---------------------------------------------------------------------------
def test_shipped_rules_load_and_are_unique():
    rs = load_rules()
    assert len(rs.rules) >= 15 and rs.fallback is not None
    ids = rs.hypothesis_ids
    assert len(ids) == len(set(ids))
    assert len(rs.fingerprint) == 64


def test_every_action_is_known_and_appeals_are_draft_only():
    for a in RULESET.actions.values():
        if a.kind in ("appeal", "resubmit"):
            assert a.draft_only, a.id
    for r in RULESET.rules:
        for h in r.hypotheses:
            for aid in h.actions + h.actions_insufficient + h.actions_contradicted:
                assert aid in RULESET.actions


def test_no_filing_or_appeal_limits_are_hard_coded_in_rule_text():
    """Anti-fabrication guard: payer limits come from data, never from wording in a rule or action."""
    pattern = re.compile(r"\b\d+\s*(-\s*)?(calendar\s+|business\s+)?(day|days|month|months|year|years)\b", re.I)
    texts = []
    for r in RULESET.rules:
        texts.append(r.title)
        for h in r.hypotheses:
            texts += [h.statement, h.insufficient_reason] + h.not_in_file + [c.label for c in h.supports + h.conflicts]
            texts += [c.label for c in h.context]
    for a in RULESET.actions.values():
        texts += [a.label, a.detail]
    offenders = [t for t in texts if pattern.search(t or "")]
    assert offenders == []


@pytest.mark.skipif(not REAL_V2.exists(), reason="v2 mapping workbook not present")
def test_rules_cover_the_mapping_groups_and_name_only_real_groups():
    pm = mi.prepare_mapping(REAL_V2.name, REAL_V2.read_bytes())
    mapping = pm.df
    groups = set(mapping["category_group"])
    for r in RULESET.rules:
        assert set(r.category_groups) <= groups, (r.id, set(r.category_groups) - groups)
    denials = mapping[mapping["is_denial"] != "N"]
    uncovered = sorted(c for c, g in zip(denials["carc"], denials["category_group"]) if not RULESET.matching(g, c))
    # the only denial CARCs without a dedicated rule fall to the explicit "no rule" fallback
    assert uncovered == ["107"]


# ---- strict loading -----------------------------------------------------------------------------------
@pytest.mark.parametrize("body, message", [
    ("rule_id: r1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s}]", "rule_id"),
    ("rule_id: R1\ntitle: t\nhypotheses: [{id: H, statement: s}]", "applies_to needs"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: []", "at least one hypothesis"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nbogus: 1\nhypotheses: [{id: H, statement: s}]", "unexpected"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A], rarc: [N1]}\nhypotheses: [{id: H, statement: s}]", "applies_to may only"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: ''}]", "statement"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: h-low, statement: s}]", "UPPER-CASE"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, actions: [NOPE]}]", "unknown action"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, requires: [nope]}]", "unknown field"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, supports: [{key: nope, op: present}]}]", "unknown field"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, supports: [{key: auth_number, op: sorta}]}]", "unknown op"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, supports: [{key: auth_number, op: eq}]}]", "needs a value"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, supports: [{key: auth_number, op: present, value: 1}]}]", "takes no value"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, supports: [{key: auth_number, op: 'true'}]}]", "boolean"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, supports: [{key: auth_number, op: gt, value: 1}]}]", "numeric"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, supports: [{any: [{key: auth_number, op: absent}, {key: modifiers, op: absent}]}]}]", "needs a label"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s, supports: [{key: auth_number, op: absent, oops: 1}]}]", "unexpected"),
    ("rule_id: R1\ntitle: t\nfallback: true\napplies_to: {category_group: [A]}\nhypotheses: [{id: H, statement: s}]", "fallback"),
    ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]\nhypotheses: []", "invalid YAML"),
])
def test_bad_rule_files_are_rejected_with_a_clear_message(tmp_path, body, message):
    d = write_rules(tmp_path, a=body)
    with pytest.raises(RuleConfigError) as exc:
        load_rules(d)
    assert message in str(exc.value)


def test_a_comma_inside_an_unquoted_list_item_is_caught(tmp_path):
    """YAML flow lists split on commas; an item such as '(a, b)' would silently become fragments."""
    body = ("rule_id: R1\ntitle: t\napplies_to: {category_group: [A]}\n"
            "hypotheses: [{id: H, statement: s, not_in_file: [The record (dates, codes)]}]")
    with pytest.raises(RuleConfigError, match="unbalanced parentheses"):
        load_rules(write_rules(tmp_path, a=body))


def test_shipped_not_in_file_items_are_whole_sentences_not_fragments():
    for r in RULESET.rules:
        for h in r.hypotheses:
            for text in [h.statement] + h.not_in_file:
                assert text.count("(") == text.count(")"), (h.id, text)
                assert len(text) >= 12, (h.id, text)


def test_duplicate_rule_and_hypothesis_ids_are_rejected(tmp_path):
    d = write_rules(tmp_path, a=MINIMAL, b=MINIMAL)
    with pytest.raises(RuleConfigError, match="already used"):
        load_rules(d)
    d2 = tmp_path / "r2"
    d2.mkdir()
    (d2 / "a.yaml").write_text(textwrap.dedent(MINIMAL), encoding="utf-8")
    (d2 / "b.yaml").write_text(textwrap.dedent(MINIMAL).replace("rule_id: R1", "rule_id: R2"), encoding="utf-8")
    with pytest.raises(RuleConfigError, match="hypothesis id 'H1' already used"):
        load_rules(d2)


def test_an_empty_rules_folder_is_an_error(tmp_path):
    (tmp_path / "rules").mkdir()
    with pytest.raises(RuleConfigError, match="No rule files"):
        load_rules(tmp_path / "rules")


def _actions_file(tmp_path: Path, extra: str) -> Path:
    base = yaml.safe_load(rules_mod.ACTIONS_FILE.read_text(encoding="utf-8"))
    p = tmp_path / "actions.yaml"
    p.write_text(yaml.safe_dump({"actions": base["actions"] + yaml.safe_load(extra)}), encoding="utf-8")
    return p


def test_an_appeal_action_must_be_draft_only(tmp_path):
    p = _actions_file(tmp_path, "[{id: SEND_APPEAL, label: l, detail: d, owner: o, kind: appeal}]")
    with pytest.raises(RuleConfigError, match="draft_only"):
        rules_mod.load_actions(p)


def test_action_catalog_rejects_duplicates_unknown_kinds_and_missing_system_actions(tmp_path):
    with pytest.raises(RuleConfigError, match="duplicate"):
        rules_mod.load_actions(_actions_file(tmp_path, "[{id: MAP_CODE, label: l, detail: d, owner: o, kind: map}]"))
    p = tmp_path / "a2.yaml"
    p.write_text("actions: [{id: X, label: l, detail: d, owner: o, kind: telepathy}]", encoding="utf-8")
    with pytest.raises(RuleConfigError, match="unknown kind"):
        rules_mod.load_actions(p)
    p.write_text("actions: [{id: X, label: l, detail: d, owner: o, kind: gather}]", encoding="utf-8")
    with pytest.raises(RuleConfigError, match="system action"):
        rules_mod.load_actions(p)


# ---- check operators -------------------------------------------------------------------------------
def _ctx(**values) -> ctx_mod.LineContext:
    c = ctx_mod.LineContext(1, "I", "mapped", "Y", "197", "", "Authorization", "Authorization", "", False)
    for k, (v, s) in values.items():
        c.values[k], c.states[k] = v, s
    return c


P, A, U = m.PRESENT, m.ABSENT, m.UNKNOWN


@pytest.mark.parametrize("check, ctx, expected", [
    (dict(key="auth_required_flag", op="eq", value="Y"), dict(auth_required_flag=("Y", P)), True),
    (dict(key="auth_required_flag", op="eq", value="y"), dict(auth_required_flag=("Y", P)), True),
    (dict(key="auth_required_flag", op="eq", value="Y"), dict(auth_required_flag=("N", P)), False),
    (dict(key="auth_required_flag", op="eq", value="Y"), dict(auth_required_flag=(None, U)), None),
    (dict(key="auth_required_flag", op="ne", value="Y"), dict(auth_required_flag=("N", P)), True),
    (dict(key="place_of_service", op="in", value=["11", "22"]), dict(place_of_service=("22", P)), True),
    (dict(key="place_of_service", op="in", value=["11", "22"]), dict(place_of_service=("21", P)), False),
    (dict(key="auth_number", op="present"), dict(auth_number=("X", P)), True),
    (dict(key="auth_number", op="present"), dict(auth_number=(None, A)), False),
    (dict(key="auth_number", op="present"), dict(auth_number=(None, U)), None),
    (dict(key="auth_number", op="absent"), dict(auth_number=(None, A)), True),
    (dict(key="auth_number", op="absent"), dict(auth_number=("X", P)), False),
    (dict(key="auth_number", op="absent"), dict(auth_number=(None, U)), None),
    (dict(key="days_dos_to_submission", op="gt", value=90), dict(days_dos_to_submission=(91, P)), True),
    (dict(key="days_dos_to_submission", op="gt", value=90), dict(days_dos_to_submission=(90, P)), False),
    (dict(key="days_dos_to_submission", op="gte", value=90), dict(days_dos_to_submission=(90, P)), True),
    (dict(key="days_dos_to_submission", op="lt", value=90), dict(days_dos_to_submission=(89, P)), True),
    (dict(key="days_dos_to_submission", op="lte", value=90), dict(days_dos_to_submission=(91, P)), False),
    (dict(key="days_dos_to_submission", op="lt", value=90), dict(days_dos_to_submission=(None, U)), None),
    (dict(key="submitted_after_limit", op="true"), dict(submitted_after_limit=(True, P)), True),
    (dict(key="submitted_after_limit", op="true"), dict(submitted_after_limit=(False, P)), False),
    (dict(key="submitted_after_limit", op="false"), dict(submitted_after_limit=(False, P)), True),
    (dict(key="submitted_after_limit", op="true"), dict(submitted_after_limit=(None, U)), None),
    (dict(key="other_denied_cpts", op="contains", value="97140"), dict(other_denied_cpts=(["97140"], P)), True),
    (dict(key="other_denied_cpts", op="contains", value="97140"), dict(other_denied_cpts=([], P)), False),
    (dict(key="modifiers", op="contains", value="25"), dict(modifiers=("25;59", P)), True),
    (dict(key="modifiers", op="eq", value="25"), dict(modifiers=(None, A)), False),   # nothing there to compare
])
def test_check_truth_table(check, ctx, expected):
    parsed = rules_mod._check(check, "test")
    assert engine.eval_check(_ctx(**ctx), parsed) is expected


def test_any_group_semantics():
    chk = rules_mod._check({"any": [{"key": "rendering_npi", "op": "absent"}, {"key": "billing_npi", "op": "absent"}],
                            "label": "either missing"}, "t")
    assert engine.eval_check(_ctx(rendering_npi=(None, A), billing_npi=("1", P)), chk) is True
    assert engine.eval_check(_ctx(rendering_npi=("1", P), billing_npi=("1", P)), chk) is False
    assert engine.eval_check(_ctx(rendering_npi=("1", P), billing_npi=(None, U)), chk) is None
    assert engine.eval_check(_ctx(rendering_npi=(None, A), billing_npi=(None, U)), chk) is True   # one true is enough


# ---- hypothesis status matrix ---------------------------------------------------------------------
def _one_hypothesis_ruleset(tmp_path, hypothesis_yaml: str):
    body = "rule_id: T\ntitle: t\napplies_to: {category_group: [Authorization]}\nhypotheses:\n" + textwrap.indent(
        textwrap.dedent(hypothesis_yaml), "  ")
    return load_rules(write_rules(tmp_path, t=body))


@pytest.mark.parametrize("hypothesis, row, expected", [
    # all supports hold -> supported
    ("- {id: H, statement: s, supports: [{key: auth_required_flag, op: eq, value: Y}, {key: auth_number, op: absent}]}",
     {}, m.SUPPORTED),
    # one support fails -> contradicted
    ("- {id: H, statement: s, supports: [{key: auth_required_flag, op: eq, value: Y}, {key: auth_number, op: absent}]}",
     {"auth_number": "A9"}, m.CONTRADICTED),
    # a support cannot be evaluated -> possible, never supported
    ("- {id: H, statement: s, supports: [{key: auth_required_flag, op: eq, value: Y}, {key: auth_number, op: absent}]}",
     {"auth_required_flag": None}, m.POSSIBLE),
    # no supports at all can never be supported
    ("- {id: H, statement: s}", {}, m.POSSIBLE),
    # conflict holds -> contradicted
    ("- {id: H, statement: s, conflicts: [{key: auth_number, op: absent}]}", {}, m.CONTRADICTED),
    # conflict does not hold -> possible
    ("- {id: H, statement: s, conflicts: [{key: auth_number, op: absent}]}", {"auth_number": "A9"}, m.POSSIBLE),
    # required field unknown -> insufficient, even if another check would contradict
    ("- {id: H, statement: s, requires: [diagnosis_codes], conflicts: [{key: auth_number, op: absent}]}", {}, m.INSUFFICIENT),
    # rule-declared insufficiency
    ("- {id: H, statement: s, insufficient_reason: nothing to go on}", {}, m.INSUFFICIENT),
])
def test_status_matrix(tmp_path, hypothesis, row, expected):
    rs = _one_hypothesis_ruleset(tmp_path, hypothesis)
    result = analyse(_row(**row), ruleset=rs)
    assert result.hypotheses[0].status == expected


def test_unevaluable_checks_are_reported_as_missing_fields(tmp_path):
    rs = _one_hypothesis_ruleset(tmp_path, "- {id: H, statement: s, supports: [{key: auth_required_flag, op: eq, value: Y}]}")
    result = analyse(_row(auth_required_flag=None), ruleset=rs)
    h = result.hypotheses[0]
    assert h.status == m.POSSIBLE
    assert [(x.type, x.key) for x in h.missing] == [("field", "auth_required_flag")]
    assert "GATHER_MISSING_INFO" in actions(result)


def test_when_every_hypothesis_is_contradicted_the_line_is_sent_to_the_payer(tmp_path):
    rs = _one_hypothesis_ruleset(tmp_path, "- {id: H, statement: s, conflicts: [{key: auth_number, op: absent}]}")
    result = analyse(_row(), ruleset=rs)
    assert result.primary_status == m.CONTRADICTED
    assert actions(result)[0] == "VERIFY_WITH_PAYER"


def test_best_status_wins_and_ranks_are_sequential(tmp_path):
    rs = _one_hypothesis_ruleset(tmp_path, """
        - {id: A-CONTRA, statement: a, conflicts: [{key: auth_number, op: absent}]}
        - {id: B-POSSIBLE, statement: b}
        - {id: C-SUPPORTED, statement: c, supports: [{key: auth_number, op: absent}]}
        - {id: D-INSUFF, statement: d, requires: [diagnosis_codes]}
    """)
    result = analyse(_row(), ruleset=rs)
    assert [h.hypothesis_id for h in result.hypotheses] == ["C-SUPPORTED", "B-POSSIBLE", "D-INSUFF", "A-CONTRA"]
    assert [h.rank for h in result.hypotheses] == [1, 2, 3, 4]
    assert [h.is_primary for h in result.hypotheses] == [True, False, False, False]
    assert result.primary_hypothesis_id == "C-SUPPORTED" and result.primary_status == m.SUPPORTED


# ---- evidence context derivations ---------------------------------------------------------------------
def test_blank_is_absent_when_the_column_has_values_elsewhere_and_unknown_when_it_does_not():
    with_witness = analyse(_row())
    assert hyp(with_witness, "AUTH-NOT-ON-CLAIM").status == m.SUPPORTED
    no_witness = analyse(_row(), witness=False)
    h = hyp(no_witness, "AUTH-NOT-ON-CLAIM")
    assert h.status == m.POSSIBLE                       # cannot read a wholly empty column as "none"
    assert any(x.key == "auth_number" for x in h.missing)
    assert "GATHER_MISSING_INFO" in actions(no_witness)


def test_flags_that_are_blank_are_unknown_not_no():
    result = analyse(_row(auth_required_flag=None))
    h = hyp(result, "AUTH-NOT-ON-CLAIM")
    assert h.status == m.POSSIBLE and any(x.key == "auth_required_flag" for x in h.missing)
    assert hyp(result, "AUTH-REQUIREMENT-MISJUDGED").status == m.POSSIBLE


def test_auth_requirement_flag_n_points_at_misjudged_requirement():
    result = analyse(_row(auth_required_flag="N"))
    assert hyp(result, "AUTH-REQUIREMENT-MISJUDGED").status == m.SUPPORTED
    assert hyp(result, "AUTH-NOT-ON-CLAIM").status == m.CONTRADICTED
    assert actions(result)[0] == "REVIEW_AUTH_REQUIREMENT"


def test_auth_number_value_is_never_copied_into_evidence():
    result = analyse(_row(auth_number="SECRET12345"))
    text = repr([[e.to_dict() for e in h.evidence] for h in result.hypotheses])
    assert "SECRET12345" not in text
    assert hyp(result, "AUTH-NOT-ACCEPTED").status == m.POSSIBLE


def _tf_row(**kw):
    return _row(carc="29", category="Timely Filing", category_group="Timely Filing", auth_required_flag="N", **kw)


def test_timely_filing_uses_the_payer_rule_table_and_names_the_source():
    rules = {"PAYER ALPHA": {"timely_filing_days": 60, "appeal_days": 180}}
    late = analyse(_tf_row(claim_submission_date=dt.date(2026, 6, 1)), payer_rules=rules)   # 92 days after DOS
    assert hyp(late, "TF-LATE").status == m.SUPPORTED
    ok = analyse(_tf_row(claim_submission_date=dt.date(2026, 3, 20)), payer_rules=rules)
    assert hyp(ok, "TF-LATE").status == m.CONTRADICTED and hyp(ok, "TF-IN-TIME").status == m.POSSIBLE
    ev = {e.key: e.actual for e in hyp(late, "TF-LATE").evidence}
    assert ev["filing_limit_source"] == "payer rule table" and ev["filing_limit_days"] == "60"


def test_timely_filing_exactly_on_the_deadline_is_not_late():
    rules = {"PAYER ALPHA": {"timely_filing_days": 30, "appeal_days": None}}
    on_day = analyse(_tf_row(claim_submission_date=dt.date(2026, 3, 31)), payer_rules=rules)    # DOS + 30
    assert hyp(on_day, "TF-LATE").status == m.CONTRADICTED
    day_after = analyse(_tf_row(claim_submission_date=dt.date(2026, 4, 1)), payer_rules=rules)
    assert hyp(day_after, "TF-LATE").status == m.SUPPORTED


def test_file_deadline_beats_the_rule_table_and_a_mismatch_is_flagged():
    rules = {"PAYER ALPHA": {"timely_filing_days": 365, "appeal_days": None}}
    result = analyse(_tf_row(timely_filing_deadline=dt.date(2026, 3, 5)), payer_rules=rules)   # submitted 03-10
    assert hyp(result, "TF-LATE").status == m.SUPPORTED
    assert any("differs from the payer rule table" in w for w in result.warnings)
    src = {e.key: e.actual for e in hyp(result, "TF-LATE").evidence}["filing_limit_source"]
    assert src == "deadline supplied in the claim file"


def test_unknown_filing_limit_is_insufficient_and_asks_for_the_limit():
    result = analyse(_tf_row(), payer_rules={})
    assert hyp(result, "TF-LATE").status == m.INSUFFICIENT and hyp(result, "TF-IN-TIME").status == m.INSUFFICIENT
    assert actions(result)[0] == "CONFIRM_FILING_LIMIT"
    assert any(x.key == "filing_deadline" for x in hyp(result, "TF-LATE").missing)


def test_missing_submission_date_is_insufficient_for_timely_filing():
    rules = {"PAYER ALPHA": {"timely_filing_days": 60, "appeal_days": None}}
    result = analyse(_tf_row(claim_submission_date=None), payer_rules=rules)
    assert hyp(result, "TF-LATE").status == m.INSUFFICIENT


def test_appeal_deadline_passed_and_unknown_warnings():
    rules = {"PAYER ALPHA": {"timely_filing_days": None, "appeal_days": 30}}
    passed = analyse(_row(), payer_rules=rules)                  # denial 2026-04-05 + 30 days, as of 2026-12-01
    assert any("appears to have passed" in w for w in passed.warnings)
    fresh = analyse(_row(), payer_rules=rules, as_of=dt.date(2026, 4, 10))
    assert not any("passed" in w for w in fresh.warnings)
    unknown = analyse(_row(), payer_rules={})
    assert any("No appeal deadline is known" in w for w in unknown.warnings)
    file_value = analyse(_row(appeal_deadline=dt.date(2027, 1, 1)), payer_rules={})
    assert file_value.warnings == []


def test_npi_checks():
    missing = analyse(_row(carc="16", category="Missing info", category_group="Billing & Claim Data", rendering_npi=None))
    assert hyp(missing, "NPI-MISSING").status == m.SUPPORTED
    assert hyp(missing, "NPI-INVALID").status == m.POSSIBLE        # a missing NPI cannot be judged for format
    assert "CORRECT_PROVIDER_IDS" in actions(missing)
    bad = analyse(_row(carc="207", category="Invalid NPI", category_group="Billing & Claim Data", rendering_npi="1234567890"))
    assert hyp(bad, "NPI-INVALID").status == m.SUPPORTED and hyp(bad, "NPI-MISSING").status == m.CONTRADICTED
    fine = analyse(_row(carc="16", category="Missing info", category_group="Billing & Claim Data"))
    assert hyp(fine, "NPI-MISSING").status == m.CONTRADICTED
    assert fine.primary_hypothesis_id == "CLAIMDATA-OTHER" and fine.primary_status == m.POSSIBLE


def test_modifier_rules_only_apply_to_their_carcs():
    mod = analyse(_row(carc="4", category="Modifier", category_group="Coding"))
    assert [h.rule_id for h in mod.hypotheses] == ["MODIFIER", "MODIFIER"]
    assert hyp(mod, "MOD-MISSING").status == m.SUPPORTED
    other = analyse(_row(carc="5", category="Px/POS", category_group="Coding"))
    assert [h.hypothesis_id for h in other.hypotheses] == ["CODING-MISMATCH"]
    with_mod = analyse(_row(carc="4", category="Modifier", category_group="Coding", modifiers="25"))
    assert hyp(with_mod, "MOD-MISSING").status == m.CONTRADICTED and hyp(with_mod, "MOD-INCONSISTENT").status == m.SUPPORTED


def test_medical_necessity_is_insufficient_because_diagnosis_is_excluded():
    result = analyse(_row(carc="50", category="Medical necessity", category_group="Medical Necessity"))
    h = hyp(result, "MN-NOT-SUPPORTED")
    assert h.status == m.INSUFFICIENT
    assert any(x.key == "diagnosis_codes" and x.type == "policy" and "excluded" in x.why for x in h.missing)
    assert actions(result) == ["CLINICAL_DOC_REVIEW"]          # no "go and get the diagnosis" step: excluded by design


def test_duplicate_lookalikes_are_context_only_and_never_make_a_duplicate_supported():
    twin = _row(line_id=2, invoice_id=2, invoice_number="INV2")
    dup = dict(carc="18", category="Duplicate", category_group="Duplicate")
    a, _b = analyse(_row(**dup), dict(twin, **dup), witness=False)
    assert all(h.status == m.POSSIBLE for h in a.hypotheses)
    ev = {e.key: e.actual for e in hyp(a, "DUP-TRUE-DUPLICATE").evidence}
    assert ev["possible_duplicate_count"] == "1"
    assert "CLOSE_TRUE_DUPLICATE" in actions(a)


BUNDLING = dict(carc="97", category="Bundling", category_group="Bundling")


def test_bundling_splits_on_whether_the_line_has_a_modifier():
    none = analyse(_row(**BUNDLING))
    assert hyp(none, "BUNDLE-NO-MODIFIER").status == m.SUPPORTED
    assert hyp(none, "BUNDLE-MODIFIER-NOT-ACCEPTED").status == m.CONTRADICTED
    assert none.primary_hypothesis_id == "BUNDLE-NO-MODIFIER" and "REVIEW_MODIFIER" in actions(none)
    with_mod = analyse(_row(modifiers="59", **BUNDLING))
    assert hyp(with_mod, "BUNDLE-MODIFIER-NOT-ACCEPTED").status == m.SUPPORTED
    assert hyp(with_mod, "BUNDLE-NO-MODIFIER").status == m.CONTRADICTED
    assert "DRAFT_BUNDLING_APPEAL" in actions(with_mod) and "DRAFT_CORRECTED_CLAIM" not in actions(with_mod)


def test_bundling_never_claims_to_know_the_paired_service():
    result = analyse(_row(**BUNDLING))
    for h in result.hypotheses:
        text = " ".join(x.label for x in h.missing)
        assert "paid lines" in text and "edit logic" in text           # always listed as not in the file


def test_bundling_with_an_all_blank_modifier_column_is_not_read_as_no_modifier():
    result = analyse(_row(**BUNDLING), witness=False)                  # nothing in the file ever has a modifier
    h = hyp(result, "BUNDLE-NO-MODIFIER")
    assert h.status == m.POSSIBLE and any(x.key == "modifiers" for x in h.missing)


def test_other_denied_lines_on_the_same_invoice_are_listed_for_bundling():
    first = analyse(_row(**BUNDLING), _row(line_id=2, line_number=2, cpt_hcpcs="97140", **BUNDLING))[0]
    ev = {e.key: e.actual for e in hyp(first, "BUNDLE-NO-MODIFIER").evidence}
    assert ev["other_denied_cpts"] == "97140"


def test_cob_follows_the_prior_payer_payment():
    cob = dict(carc="22", category="COB", category_group="Coordination of Benefits")
    paid = analyse(_row(prior_payer_paid=25.0, **cob))
    assert hyp(paid, "COB-INFO-INCOMPLETE").status == m.SUPPORTED and hyp(paid, "COB-PRIMARY-NOT-BILLED").status == m.CONTRADICTED
    none = analyse(_row(**cob))
    assert hyp(none, "COB-INFO-INCOMPLETE").status == m.CONTRADICTED and hyp(none, "COB-PRIMARY-NOT-BILLED").status == m.POSSIBLE


def test_eligibility_flags():
    elig = dict(carc="27", category="Eligibility", category_group="Eligibility")
    inactive = analyse(_row(coverage_active_flag="N", eligibility_verified_flag="N", **elig))
    assert hyp(inactive, "ELIG-COVERAGE-INACTIVE").status == m.SUPPORTED
    assert hyp(inactive, "ELIG-PAYER-DATA-DIFFERS").status == m.CONTRADICTED
    active = analyse(_row(**elig))
    assert active.primary_hypothesis_id == "ELIG-PAYER-DATA-DIFFERS" and active.primary_status == m.POSSIBLE
    assert hyp(active, "ELIG-COVERAGE-INACTIVE").status == m.CONTRADICTED


# ---- line outcomes and recommendations -------------------------------------------------------------------
def test_non_denial_lines_get_no_hypotheses_and_a_routing_action():
    result = analyse(_row(carc="45", category="Contractual", category_group="Contractual Adjustment", is_denial="N"))
    assert result.outcome == m.NON_DENIAL and result.hypotheses == []
    assert actions(result) == ["NON_DENIAL_ADJUSTMENT"]
    assert not any("appeal" in w.lower() for w in result.warnings)


@pytest.mark.parametrize("status", ["unmapped", "ambiguous"])
def test_unmapped_and_ambiguous_lines_are_sent_to_mapping_not_guessed(status):
    result = analyse(_row(status=status, category=None, category_group=None, is_denial=None))
    assert result.outcome == m.UNMAPPED and result.hypotheses == [] and actions(result) == ["MAP_CODE"]


def test_unmatched_denial_falls_back_to_no_rule_and_never_invents_a_cause():
    result = analyse(_row(carc="107", category="Related claim", category_group="Billing & Claim Data"))
    assert [h.hypothesis_id for h in result.hypotheses] == ["NO-RULE"]
    assert result.primary_status == m.INSUFFICIENT and actions(result) == ["VERIFY_WITH_PAYER"]


def test_mapping_playbook_step_is_labelled_generic_and_last():
    result = analyse(_row(suggested_action="Request a retro authorization."))
    last = result.recommendations[-1]
    assert last.source == "mapping" and last.detail == "Request a retro authorization."
    assert "not evidence about this claim" in last.rationale
    assert [r.seq for r in result.recommendations] == list(range(1, len(result.recommendations) + 1))


def test_generic_carc_with_unruled_rarc_warns_and_recommends_a_rarc_rule():
    result = analyse(_row(carc="16", category="Missing info", category_group="Billing & Claim Data",
                          rarc="MA130", needs_rarc_rule=True))
    assert "ADD_RARC_RULE" in actions(result)
    assert any("RARC" in w for w in result.warnings)


def test_recommendations_carry_their_evidence_and_never_context_rows():
    result = analyse(_row())
    rec = result.recommendations[0]
    assert rec.hypothesis_id == "AUTH-NOT-ON-CLAIM"
    assert rec.evidence and all(e.kind in ("supports", "conflicts") for e in rec.evidence)
    assert rec.rationale.startswith("Supported by claim data")


def test_resubmission_and_appeal_actions_are_always_draft_only():
    for carc, cat, grp in [("197", "Authorization", "Authorization"), ("29", "Timely", "Timely Filing"),
                           ("22", "COB", "Coordination of Benefits"), ("97", "Bundling", "Bundling")]:
        result = analyse(_row(carc=carc, category=cat, category_group=grp, prior_payer_paid=5.0))
        for r in result.recommendations:
            if r.kind in ("appeal", "resubmit"):
                assert r.draft_only, r.action_id


# ---- whole-batch golden scenarios (synthetic data, planted causes) -----------------------------------------
@pytest.fixture(scope="module")
def stored(tmp_path_factory):
    """A real database holding the synthetic batch, classified with the v2 mapping and analysed once."""
    if not REAL_V2.exists():
        pytest.skip("v2 mapping workbook not present")
    path = tmp_path_factory.mktemp("rc") / "rc.db"
    db_session.init_db("sqlite:///" + path.as_posix())
    claims, truth = synthetic.generate(300, 7)
    prepared = ingest.prepare_batch("syn.csv", claims.to_csv(index=False).encode())
    with session_scope() as s:
        repository.replace_payer_rules(s, synthetic.payer_rules_sample(), "tester")
        reference.activate_mapping(s, mi.prepare_mapping(REAL_V2.name, REAL_V2.read_bytes()), "tester")
        batch_id = ingest.commit_batch(s, prepared, "tester").id
        classify.classify_batch(s, batch_id, "tester")
        summary = rc.run_analysis(s, batch_id, "tester", as_of=synthetic.AS_OF)
        results = rc.line_results_df(s, summary.run_id)
    truth["line_number"] = truth["line_number"].astype(str)
    results["line_number"] = results["line_number"].astype(str)
    joined = results.merge(truth, on=["invoice_number", "line_number"])
    mods = claims[["invoice_number", "line_number", "modifiers"]].rename(columns={"modifiers": "modifiers_in_file"})
    mods["line_number"] = mods["line_number"].astype(str)
    joined = joined.merge(mods, on=["invoice_number", "line_number"])
    yield {"batch_id": batch_id, "run_id": summary.run_id, "summary": summary, "joined": joined, "truth": truth,
           "claims": claims}
    db_session._engine = None
    db_session._factory = None


def _scenario(stored, name) -> pd.DataFrame:
    sub = stored["joined"][stored["joined"]["scenario"] == name]
    assert len(sub), name
    return sub


@pytest.mark.parametrize("scenario, status, hypothesis", [
    ("AUTH_MISSING", "supported", "AUTH-NOT-ON-CLAIM"),
    ("AUTH_ON_FILE", "possible", "AUTH-NOT-ACCEPTED"),
    ("COVERAGE_INACTIVE", "supported", "ELIG-COVERAGE-INACTIVE"),
    ("ELIGIBILITY_CONFLICT", "possible", "ELIG-PAYER-DATA-DIFFERS"),
    ("TIMELY_FILING_LATE", "supported", "TF-LATE"),
    ("TIMELY_FILING_WITHIN_LIMIT", "possible", "TF-IN-TIME"),
    ("MODIFIER_MISSING", "supported", "MOD-MISSING"),
    ("DUPLICATE", "possible", "DUP-TRUE-DUPLICATE"),
    ("MED_NECESSITY", "insufficient", "MN-NOT-SUPPORTED"),
    ("COB_NO_DATA", "possible", "COB-PRIMARY-NOT-BILLED"),
    ("COB_PRIOR_PAID", "supported", "COB-INFO-INCOMPLETE"),
    ("MISSING_NPI", "supported", "NPI-MISSING"),
    ("MISSING_INFO_OTHER", "possible", "CLAIMDATA-OTHER"),
    ("WRONG_PAYER", "possible", "WP-WRONG-PAYER"),
])
def test_planted_root_causes_are_recovered(stored, scenario, status, hypothesis):
    sub = _scenario(stored, scenario)
    assert set(sub["outcome"]) == {"analysed"}
    assert set(sub["primary_status"]) == {status}, sub["primary_status"].value_counts().to_dict()
    assert set(sub["primary_hypothesis"]) == {hypothesis}


def test_bundled_lines_follow_their_modifier(stored):
    sub = _scenario(stored, "BUNDLED")
    assert set(sub["primary_status"]) == {"supported"}
    blank = sub["modifiers_in_file"].fillna("").eq("")
    assert blank.any() and (~blank).any(), "the synthetic data should exercise both branches"
    assert set(sub[blank]["primary_hypothesis"]) == {"BUNDLE-NO-MODIFIER"}
    assert set(sub[~blank]["primary_hypothesis"]) == {"BUNDLE-MODIFIER-NOT-ACCEPTED"}


def test_patient_responsibility_lines_are_non_denials(stored):
    sub = _scenario(stored, "PATIENT_RESPONSIBILITY")
    assert set(sub["outcome"]) == {"non_denial"} and set(sub["primary_status"]) == {""}


def test_every_line_in_the_batch_was_analysed_once(stored):
    n_lines = len(stored["truth"])
    assert stored["summary"].lines == n_lines == len(stored["joined"])
    assert sum(stored["summary"].counts.values()) == n_lines


def test_stored_results_obey_the_evidence_invariants(stored):
    with session_scope() as s:
        for line_id in stored["joined"]["line_id"].sample(120, random_state=3):
            d = rc.line_detail(s, stored["run_id"], int(line_id))
            if d["outcome"] != "analysed":
                assert d["hypotheses"] == [] and len(d["recommendations"]) == 1
                continue
            assert d["recommendations"], "every analysed line has a next step"
            assert [h["rank"] for h in d["hypotheses"]] == list(range(1, len(d["hypotheses"]) + 1))
            best = min(m.STATUS_ORDER[h["status"]] for h in d["hypotheses"])
            for h in d["hypotheses"]:
                assert h["is_primary"] == (m.STATUS_ORDER[h["status"]] == best)
                tested = [e for e in h["evidence"] if e["kind"] != "context"]
                if h["status"] == m.SUPPORTED:
                    supports = [e for e in tested if e["kind"] == "supports"]
                    assert supports and all(e["result"] is True for e in supports)
                    assert not any(e["kind"] == "conflicts" and e["result"] is True for e in tested)
                if h["status"] == m.POSSIBLE:
                    assert not any(e["result"] is False for e in tested if e["kind"] == "supports")
                if h["status"] == m.INSUFFICIENT:
                    assert h["missing"], "insufficient evidence must say what is missing"
            for r in d["recommendations"]:
                assert r["review_status"] == "pending"
                if r["kind"] in ("appeal", "resubmit"):
                    assert r["draft_only"]


def test_no_auth_number_or_invoice_number_leaks_into_evidence(stored):
    with session_scope() as s:
        blobs = [r[0] for r in s.execute(__import__("sqlalchemy").text("select evidence_json from root_cause_hypothesis"))]
        blobs += [r[0] for r in s.execute(__import__("sqlalchemy").text("select evidence_json from recommendation"))]
    joined = " ".join(blobs)
    assert not re.search(r"AUTH\d{6}", joined) and "INV1" not in joined


def test_results_frame_and_exports_have_the_expected_shape(stored):
    with session_scope() as s:
        df = rc.line_results_df(s, stored["run_id"])
        recs = rc.recommendations_df(s, stored["run_id"])
        missing = rc.missing_info_df(s, stored["run_id"])
    assert {"invoice_number", "primary_status", "most_likely_cause", "first_action", "warnings"} <= set(df.columns)
    assert df["most_likely_cause"].ne("").sum() == (df["outcome"] == "analysed").sum()
    assert {"action", "owner", "draft_only", "review_status"} <= set(recs.columns) and len(recs) >= len(df)
    assert list(missing.columns) == ["missing_field", "lines", "source", "reason"]
    diag = missing[missing["missing_field"] == "Diagnosis codes"].iloc[0]  # medical-necessity lines
    assert diag["source"] == "excluded by policy"


def test_a_fresh_run_is_not_stale_and_changes_make_it_stale(stored):
    with session_scope() as s:
        run = s.get(AnalysisRun, stored["run_id"])
        assert rc.latest_run(s, stored["batch_id"]).id == run.id
        assert rc.staleness(s, run) == []
        run.rules_hash = "0" * 64
        assert any("rules" in r for r in rc.staleness(s, run))
        run.rules_hash = get_ruleset().fingerprint
        repository.replace_payer_rules(s, synthetic.payer_rules_sample(), "tester")
        assert any("Payer rules" in r for r in rc.staleness(s, run))
        s.flush()
        classify.classify_batch(s, stored["batch_id"], "tester")
        assert any("re-classified" in r for r in rc.staleness(s, run))


def test_rerunning_keeps_history_and_audits(stored):
    with session_scope() as s:
        before = s.query(AnalysisRun).count()
        res = rc.run_analysis(s, stored["batch_id"], "tester", as_of=synthetic.AS_OF)
        assert res.run_id > stored["run_id"] and s.query(AnalysisRun).count() == before + 1
        assert rc.latest_run(s, stored["batch_id"]).id == res.run_id
        assert s.query(Recommendation).filter_by(run_id=stored["run_id"]).count() > 0       # old run still readable
        assert any(a.action == "root_cause_run" for a in s.query(AuditLog))


def test_analysis_requires_classification_first(stored):
    claims, _ = synthetic.generate(5, 99)
    prepared = ingest.prepare_batch("new.csv", claims.to_csv(index=False).encode())
    with session_scope() as s:
        new_id = ingest.commit_batch(s, prepared, "tester").id
        with pytest.raises(rc.NotClassified, match="Run classification first"):
            rc.run_analysis(s, new_id, "tester")


def test_only_analysts_and_admins_may_run_analysis():
    assert users.can("analyst", "analyze") and users.can("admin", "analyze")
    assert not users.can("reviewer", "analyze") and users.can("reviewer", "view")


def test_generated_rules_doc_is_in_sync_with_the_rule_files():
    from denial_agent.rootcause.docgen import render
    doc = (ROOT / "docs" / "root_cause_rules.md").read_text(encoding="utf-8")
    assert doc == render(), "run: python scripts/export_rules_doc.py"
    for hid in RULESET.hypothesis_ids:
        assert "`{}`".format(hid) in doc


# ---- duplicates: payer claim number ----------------------------------------------------------------------
DUP = dict(carc="18", category="Duplicate", category_group="Duplicate")


def _twin(**kw):
    return _row(line_id=2, invoice_id=2, invoice_number="INV2", **dict(DUP, **kw))


def test_a_shared_payer_claim_number_makes_a_duplicate_supported():
    a, b = analyse(_row(payer_claim_number="PCN777", **DUP), _twin(payer_claim_number="PCN777"), witness=False)[:2]
    assert hyp(a, "DUP-SAME-CLAIM-NUMBER").status == m.SUPPORTED
    assert a.primary_hypothesis_id == "DUP-SAME-CLAIM-NUMBER" and a.primary_status == m.SUPPORTED
    assert hyp(a, "DUP-SEPARATE-SERVICE").status == m.CONTRADICTED
    assert hyp(a, "DUP-TRUE-DUPLICATE").status == m.POSSIBLE
    assert b.primary_hypothesis_id == "DUP-SAME-CLAIM-NUMBER"
    assert "CLOSE_TRUE_DUPLICATE" in actions(a)
    shown = repr([[e.to_dict() for e in h.evidence] for h in a.hypotheses])
    assert "PCN777" not in shown                                       # claim numbers are masked like auth numbers


def test_different_claim_numbers_do_not_rule_out_a_duplicate():
    """Each resubmission can get its own payer claim number, and the original is usually not in a denial file."""
    a = analyse(_row(payer_claim_number="PCN1", **DUP), _twin(payer_claim_number="PCN2"), witness=False)[0]
    assert hyp(a, "DUP-SAME-CLAIM-NUMBER").status == m.CONTRADICTED
    assert hyp(a, "DUP-TRUE-DUPLICATE").status == m.POSSIBLE           # NOT contradicted
    assert a.primary_status == m.POSSIBLE


def test_claim_numbers_only_match_within_the_same_payer():
    a = analyse(_row(payer_claim_number="PCN1", **DUP), _twin(payer_claim_number="PCN1", payer_key="PAYER BETA"),
                witness=False)[0]
    assert hyp(a, "DUP-SAME-CLAIM-NUMBER").status == m.CONTRADICTED


def test_a_blank_claim_number_is_unknown_not_a_mismatch():
    a = analyse(_row(payer_claim_number=None, **DUP), witness=False)
    h = hyp(a, "DUP-SAME-CLAIM-NUMBER")
    assert h.status == m.POSSIBLE and any(x.key == "duplicate_claim_number_matches" for x in h.missing)
    assert hyp(a, "DUP-SEPARATE-SERVICE").status == m.POSSIBLE


# ---- credentialing: your enrollment list ------------------------------------------------------------------
CRED = dict(carc="8", category="Provider", category_group="Provider Credentialing")


def test_not_enrolled_is_supported_only_against_a_list_for_that_payer():
    listed = {"PAYER ALPHA": {NPI_A}}                                   # billing NPI_B is not on the list
    r = analyse(_row(**CRED), enrollment=listed)
    assert hyp(r, "CRED-NOT-ENROLLED").status == m.SUPPORTED
    assert hyp(r, "CRED-ENROLLED-OTHER").status == m.CONTRADICTED
    assert r.primary_hypothesis_id == "CRED-NOT-ENROLLED"
    assert "REVIEW_ENROLLMENT_GAP" in actions(r)
    assert any(x.label == "Billing NPI on the enrollment list" and x.actual == "no"
               for x in hyp(r, "CRED-NOT-ENROLLED").evidence)


def test_everyone_enrolled_contradicts_not_enrolled_and_points_at_other_causes():
    r = analyse(_row(**CRED), enrollment={"PAYER ALPHA": {NPI_A, NPI_B}})
    assert hyp(r, "CRED-NOT-ENROLLED").status == m.CONTRADICTED
    assert r.primary_hypothesis_id == "CRED-ENROLLED-OTHER" and r.primary_status == m.POSSIBLE


def test_a_payer_without_a_list_never_yields_not_enrolled():
    for enrollment in (None, {}, {"PAYER BETA": {NPI_A}}):               # a list for ANOTHER payer says nothing here
        r = analyse(_row(**CRED), enrollment=enrollment)
        h = hyp(r, "CRED-NOT-ENROLLED")
        assert h.status == m.POSSIBLE, enrollment
        assert any("No provider enrollment list" in x.why for x in h.missing)
        assert hyp(r, "CRED-ENROLLED-OTHER").status == m.POSSIBLE


def test_a_missing_npi_cannot_be_judged_for_enrollment_but_another_provider_still_can():
    r = analyse(_row(rendering_npi=None, **CRED), enrollment={"PAYER ALPHA": {NPI_A}})
    assert hyp(r, "CRED-ID-PROBLEM").status == m.SUPPORTED
    assert hyp(r, "CRED-NOT-ENROLLED").status == m.SUPPORTED            # billing NPI_B is on a known list and absent
    only_rendering_missing = analyse(_row(rendering_npi=None, **CRED), enrollment={"PAYER ALPHA": {NPI_B}})
    assert hyp(only_rendering_missing, "CRED-NOT-ENROLLED").status == m.POSSIBLE


def test_enrollment_lookup_uses_the_normalised_payer_key():
    r = analyse(_row(payer_key=repository.normalize_payer_key("  payer   alpha "), **CRED),
                enrollment={repository.normalize_payer_key("PAYER ALPHA"): {NPI_A, NPI_B}})
    assert hyp(r, "CRED-NOT-ENROLLED").status == m.CONTRADICTED


# ---- enrollment list storage -------------------------------------------------------------------------------
@pytest.fixture
def enrol_db(tmp_path):
    """A throwaway database that puts back whatever database handle was active (the module's `stored` one)."""
    previous = (db_session._engine, db_session._factory)
    db_session.init_db("sqlite:///" + (tmp_path / "e.db").as_posix())
    yield
    db_session._engine, db_session._factory = previous


def _enrol(*rows):
    return pd.DataFrame(rows, columns=["payer_name", "npi", "note"])


def test_enrollment_list_is_validated_and_replaces_atomically(enrol_db):
    with session_scope() as s:
        assert repository.replace_provider_enrollment(
            s, _enrol(("Payer Alpha", NPI_A, "x"), (" payer  alpha ", NPI_B, ""), ("", "", "")), "alice") == 2
        assert repository.enrollment_by_payer(s) == {"PAYER ALPHA": {NPI_A, NPI_B}}
        assert any(a.action == "provider_enrollment_replaced" for a in s.query(AuditLog))
    bad_cases = [
        (_enrol(("Payer Alpha", "123", "")), "valid 10-digit NPI"),
        (_enrol(("Payer Alpha", "1234567890", "")), "valid 10-digit NPI"),            # fails the check digit
        (_enrol(("Payer Alpha", NPI_A, ""), ("PAYER ALPHA", NPI_A, "")), "listed twice"),
        (_enrol(("", NPI_A, "")), "payer_name is blank"),
        (_enrol(("Payer Alpha", NPI_A, ""), ("Payer Beta", "bad", "")), "valid 10-digit NPI"),
    ]
    for frame, message in bad_cases:
        with session_scope() as s:
            with pytest.raises(ValueError, match=message):
                repository.replace_provider_enrollment(s, frame, "alice")
    with session_scope() as s:                                                         # nothing half-saved
        assert repository.enrollment_by_payer(s) == {"PAYER ALPHA": {NPI_A, NPI_B}}


def test_enrollment_list_needs_its_columns(enrol_db):
    with session_scope() as s:
        with pytest.raises(ValueError, match="Missing column"):
            repository.replace_provider_enrollment(s, pd.DataFrame({"payer": ["x"], "npi": [NPI_A]}), "alice")


def test_synthetic_enrollment_sample_is_valid_and_partial(synthetic_clean, enrol_db):
    claims, _ = synthetic_clean
    sample = synthetic.enrollment_sample(claims)
    with session_scope() as s:
        saved = repository.replace_provider_enrollment(s, sample, "alice")
    pairs = {(p, n) for p, r, b in claims[["payer_name", "rendering_npi", "billing_npi"]].itertuples(index=False)
             for n in (r, b) if n}
    assert 0 < saved < len(pairs)                                       # some providers deliberately not listed


# ---- end to end: enrollment through the stored analysis ---------------------------------------------------------
def test_enrollment_flows_through_a_stored_analysis_and_staleness(stored):
    from conftest import base_row, prepare
    rows = [base_row(invoice_number="CRED1", carc="8", rendering_npi=NPI_A, billing_npi=NPI_B),
            base_row(invoice_number="CRED2", carc="8", rendering_npi=NPI_A, billing_npi=NPI_A)]
    prepared = prepare(rows)
    with session_scope() as s:
        batch_id = ingest.commit_batch(s, prepared, "tester").id
        classify.classify_batch(s, batch_id, "tester")
        repository.replace_provider_enrollment(s, _enrol(("Payer Alpha", NPI_A, "")), "alice")
        res = rc.run_analysis(s, batch_id, "tester", as_of=synthetic.AS_OF)
        df = rc.line_results_df(s, res.run_id).set_index("invoice_number")
        assert df.loc["CRED1", "primary_hypothesis"] == "CRED-NOT-ENROLLED"      # NPI_B not on the list
        assert df.loc["CRED1", "primary_status"] == "supported"
        assert df.loc["CRED2", "primary_hypothesis"] == "CRED-ENROLLED-OTHER"    # both NPIs are NPI_A: enrolled
        assert df.loc["CRED2", "primary_status"] == "possible"
        run = s.get(AnalysisRun, res.run_id)
        assert rc.staleness(s, run) == []
        repository.replace_provider_enrollment(s, _enrol(("Payer Alpha", NPI_A, ""), ("Payer Alpha", NPI_B, "")), "alice")
        assert any("enrollment list" in r for r in rc.staleness(s, run))
