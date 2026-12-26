"""Run the root-cause analysis for a batch, store it, and read results back for the UI and exports."""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from denial_agent.classification import service as classification
from denial_agent.db import repository
from denial_agent.db.models import (AnalysisLine, AnalysisRun, Classification, Invoice, InvoiceLineDenial, PayerRule,
                                    ProviderEnrollment, Recommendation, RootCauseHypothesis)
from denial_agent.ingestion.schema import GROUP_CODE_LABELS
from denial_agent.rootcause import context as ctx_mod
from denial_agent.rootcause import engine
from denial_agent.rootcause import model as m
from denial_agent.rootcause.rules import RuleSet, get_ruleset


class NotClassified(ValueError):
    """The batch has lines without a classification; classification must run first."""


@dataclass
class RunSummary:
    run_id: int
    lines: int
    counts: Dict[str, int]


def payer_rules(session: Session) -> Dict[str, Dict[str, Any]]:
    return {r.payer_key: {"timely_filing_days": r.timely_filing_days, "appeal_days": r.appeal_days}
            for r in session.scalars(select(PayerRule))}


def analysis_frame(session: Session, batch_id: int) -> pd.DataFrame:
    """Invoice header + line + classification, one row per line (only classified lines)."""
    stmt = (select(Invoice, InvoiceLineDenial, Classification)
            .join(InvoiceLineDenial, InvoiceLineDenial.invoice_id == Invoice.id)
            .join(Classification, Classification.line_id == InvoiceLineDenial.id)
            .where(Invoice.batch_id == batch_id).order_by(Invoice.invoice_number, InvoiceLineDenial.line_number))
    records = []
    for inv, line, cl in session.execute(stmt):
        rec = {c.name: getattr(inv, c.name) for c in Invoice.__table__.columns}
        rec.update({c.name: getattr(line, c.name) for c in InvoiceLineDenial.__table__.columns})
        rec.update(line_id=line.id, invoice_id=inv.id, status=cl.status, category=cl.category,
                   subcategory=cl.subcategory, category_group=cl.category_group, is_denial=cl.is_denial,
                   needs_rarc_rule=bool(cl.needs_rarc_rule), suggested_action=cl.suggested_action,
                   mapping_version_id=cl.mapping_version_id)
        records.append(rec)
    return pd.DataFrame(records)


def analyse_frame(df: pd.DataFrame, payer_rules: Dict[str, Dict[str, Any]], as_of: dt.date,
                  ruleset: Optional[RuleSet] = None, enrollment: Optional[Dict[str, set]] = None) -> List[m.LineAnalysis]:
    """Pure helper (no database): contexts -> engine. Used by the service and by tests."""
    ruleset = ruleset or get_ruleset()
    return engine.analyse_all(ctx_mod.build_contexts(df, payer_rules, as_of, enrollment), ruleset)


def _dumps(items: List[Any]) -> str:
    return json.dumps([i.to_dict() for i in items])


def run_analysis(session: Session, batch_id: int, username: str, as_of: Optional[dt.date] = None) -> RunSummary:
    pending = classification.unclassified_line_count(session, batch_id)
    if pending:
        raise NotClassified("{:,} line(s) in this batch are not classified yet. Run classification first.".format(pending))
    df = analysis_frame(session, batch_id)
    if df.empty:
        raise ValueError("Batch {} has no lines.".format(batch_id))
    as_of = as_of or dt.date.today()
    ruleset = get_ruleset()
    analyses = analyse_frame(df, payer_rules(session), as_of, ruleset, repository.enrollment_by_payer(session))

    versions = set(int(v) for v in df["mapping_version_id"].dropna().unique())
    outcomes = Counter(a.outcome for a in analyses)
    statuses = Counter(a.primary_status for a in analyses if a.primary_status)
    run = AnalysisRun(batch_id=batch_id, run_by=username, as_of=as_of,
                      mapping_version_id=min(versions) if len(versions) == 1 else None,
                      rules_hash=ruleset.fingerprint, lines_analysed=len(analyses),
                      counts_json=json.dumps({"outcomes": dict(outcomes), "primary_status": dict(statuses)}))
    session.add(run)
    session.flush()

    for a in analyses:
        session.add(AnalysisLine(run_id=run.id, line_id=a.line_id, outcome=a.outcome, primary_status=a.primary_status,
                                 primary_hypothesis_id=a.primary_hypothesis_id,
                                 warnings_json=json.dumps(a.warnings) if a.warnings else None))
        for h in a.hypotheses:
            session.add(RootCauseHypothesis(
                run_id=run.id, line_id=a.line_id, rule_id=h.rule_id, hypothesis_id=h.hypothesis_id,
                statement=h.statement, status=h.status, rank=h.rank, is_primary=h.is_primary,
                evidence_json=_dumps(h.evidence), missing_json=_dumps(h.missing)))
        for r in a.recommendations:
            session.add(Recommendation(
                run_id=run.id, line_id=a.line_id, seq=r.seq, action_id=r.action_id, label=r.label, detail=r.detail,
                owner=r.owner, kind=r.kind, draft_only=r.draft_only, source=r.source, hypothesis_id=r.hypothesis_id,
                rationale=r.rationale, evidence_json=_dumps(r.evidence), missing_json=_dumps(r.missing)))
    repository.audit(session, username, "root_cause_run",
                     "batch {} run {} lines={} as_of={} {}".format(batch_id, run.id, len(analyses), as_of, dict(outcomes)))
    session.flush()
    return RunSummary(run.id, len(analyses), dict(outcomes))


# ---- reading back ----------------------------------------------------------------------------
def latest_run(session: Session, batch_id: int) -> Optional[AnalysisRun]:
    return session.scalar(select(AnalysisRun).where(AnalysisRun.batch_id == batch_id)
                          .order_by(AnalysisRun.id.desc()).limit(1))


def staleness(session: Session, run: AnalysisRun) -> List[str]:
    """Reasons the stored results may no longer reflect the current data/rules (empty = current)."""
    reasons: List[str] = []
    newest_class = session.scalar(
        select(func.max(Classification.classified_at)).join(InvoiceLineDenial, InvoiceLineDenial.id == Classification.line_id)
        .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id).where(Invoice.batch_id == run.batch_id))
    if newest_class and newest_class > run.run_at:
        reasons.append("The batch was re-classified after this analysis.")
    newest_rule = session.scalar(select(func.max(PayerRule.updated_at)))
    if newest_rule and newest_rule > run.run_at:
        reasons.append("Payer rules (filing / appeal limits) changed after this analysis.")
    newest_enrol = session.scalar(select(func.max(ProviderEnrollment.updated_at)))
    if newest_enrol and newest_enrol > run.run_at:
        reasons.append("The provider enrollment list changed after this analysis.")
    if run.rules_hash != get_ruleset().fingerprint:
        reasons.append("The root-cause rules or action catalog changed after this analysis.")
    return reasons


def _loads(text: Optional[str]) -> Any:
    return json.loads(text) if text else []


def line_results_df(session: Session, run_id: int) -> pd.DataFrame:
    """One row per analysed line for tables and export."""
    run = session.get(AnalysisRun, run_id)
    stmt = (select(AnalysisLine, Invoice, InvoiceLineDenial, Classification)
            .join(InvoiceLineDenial, InvoiceLineDenial.id == AnalysisLine.line_id)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .join(Classification, Classification.line_id == InvoiceLineDenial.id)
            .where(AnalysisLine.run_id == run_id).order_by(Invoice.invoice_number, InvoiceLineDenial.line_number))
    primary_text: Dict[int, str] = {}
    n_hyp: Counter = Counter()
    missing_fields: Dict[int, List[str]] = {}
    for h in session.scalars(select(RootCauseHypothesis).where(RootCauseHypothesis.run_id == run_id)):
        n_hyp[h.line_id] += 1
        if h.rank == 1:
            primary_text[h.line_id] = h.statement
        if h.is_primary:
            for mi in _loads(h.missing_json):
                if mi["type"] == "field" and mi["label"] not in missing_fields.setdefault(h.line_id, []):
                    missing_fields[h.line_id].append(mi["label"])
    first_action: Dict[int, str] = {}
    for r in session.scalars(select(Recommendation).where(Recommendation.run_id == run_id, Recommendation.seq == 1)):
        first_action[r.line_id] = r.label

    records = []
    for al, inv, line, cl in session.execute(stmt):
        records.append({
            "line_id": line.id, "invoice_number": inv.invoice_number, "payer_name": inv.payer_name,
            "line_number": line.line_number, "cpt_hcpcs": line.cpt_hcpcs, "carc": line.carc, "rarc": line.rarc or "",
            "adjustment_group": GROUP_CODE_LABELS.get(line.group_code, line.group_code),
            "category_group": cl.category_group, "category": cl.category,
            "outstanding_balance": line.outstanding_balance, "outcome": al.outcome,
            "primary_status": al.primary_status or "", "primary_hypothesis": al.primary_hypothesis_id or "",
            "most_likely_cause": primary_text.get(line.id, ""), "hypotheses": n_hyp.get(line.id, 0),
            "missing_fields": "; ".join(missing_fields.get(line.id, [])),
            "first_action": first_action.get(line.id, ""),
            "warnings": " | ".join(_loads(al.warnings_json)), "as_of": run.as_of.isoformat() if run else ""})
    return pd.DataFrame(records)


def line_detail(session: Session, run_id: int, line_id: int) -> Dict[str, Any]:
    hyps = session.scalars(select(RootCauseHypothesis).where(
        RootCauseHypothesis.run_id == run_id, RootCauseHypothesis.line_id == line_id)
        .order_by(RootCauseHypothesis.rank)).all()
    recs = session.scalars(select(Recommendation).where(
        Recommendation.run_id == run_id, Recommendation.line_id == line_id).order_by(Recommendation.seq)).all()
    al = session.scalar(select(AnalysisLine).where(AnalysisLine.run_id == run_id, AnalysisLine.line_id == line_id))
    return {
        "outcome": al.outcome if al else None,
        "warnings": _loads(al.warnings_json) if al else [],
        "hypotheses": [{"rule_id": h.rule_id, "id": h.hypothesis_id, "statement": h.statement, "status": h.status,
                        "rank": h.rank, "is_primary": h.is_primary, "evidence": _loads(h.evidence_json),
                        "missing": _loads(h.missing_json)} for h in hyps],
        "recommendations": [{"id": r.id, "seq": r.seq, "action_id": r.action_id, "label": r.label, "detail": r.detail,
                             "owner": r.owner, "kind": r.kind, "draft_only": r.draft_only, "source": r.source,
                             "hypothesis_id": r.hypothesis_id, "rationale": r.rationale,
                             "evidence": _loads(r.evidence_json), "missing": _loads(r.missing_json),
                             "review_status": r.review_status} for r in recs],
    }


def missing_info_df(session: Session, run_id: int) -> pd.DataFrame:
    """Which missing fields (on primary hypotheses) hold back the most lines.

    `source` says whether the field could be added to the extract ("in your file") or is excluded by policy."""
    seen = set()
    counter: Counter = Counter()
    why: Dict[str, str] = {}
    source: Dict[str, str] = {}
    for h in session.scalars(select(RootCauseHypothesis).where(
            RootCauseHypothesis.run_id == run_id, RootCauseHypothesis.is_primary.is_(True))):
        for mi in _loads(h.missing_json):
            if mi["type"] not in ("field", "policy") or (h.line_id, mi["key"]) in seen:
                continue
            seen.add((h.line_id, mi["key"]))
            counter[mi["label"]] += 1
            why.setdefault(mi["label"], mi["why"])
            source[mi["label"]] = "excluded by policy" if mi["type"] == "policy" else "in your file"
    return pd.DataFrame([{"missing_field": k, "lines": v, "source": source[k], "reason": why[k]}
                         for k, v in counter.most_common()],
                        columns=["missing_field", "lines", "source", "reason"])


def recommendations_df(session: Session, run_id: int) -> pd.DataFrame:
    """Every recommendation with its line identifiers, for export."""
    stmt = (select(Recommendation, Invoice, InvoiceLineDenial)
            .join(InvoiceLineDenial, InvoiceLineDenial.id == Recommendation.line_id)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .where(Recommendation.run_id == run_id).order_by(Invoice.invoice_number, InvoiceLineDenial.line_number,
                                                             Recommendation.seq))
    return pd.DataFrame([{
        "invoice_number": inv.invoice_number, "line_number": line.line_number, "seq": r.seq, "action": r.label,
        "owner": r.owner, "kind": r.kind, "draft_only": r.draft_only, "source": r.source,
        "hypothesis": r.hypothesis_id or "", "why": r.rationale, "review_status": r.review_status}
        for r, inv, line in session.execute(stmt)])
