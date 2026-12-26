"""Run the root-cause analysis for a batch, store it, and read results back for the UI and exports."""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pandas as pd
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from denial_agent.classification import service as classification
from denial_agent.db import repository
from denial_agent.db.frames import read_frame
from denial_agent.db.models import (AnalysisLine, AnalysisRun, Classification, Invoice, InvoiceLineDenial, PayerRule,
                                    ProviderEnrollment, Recommendation, RootCauseHypothesis)
from denial_agent.ingestion.schema import GROUP_CODE_LABELS
from denial_agent.rootcause import context as ctx_mod
from denial_agent.rootcause import engine
from denial_agent.rootcause import model as m
from denial_agent.rootcause.rules import RuleSet, get_ruleset

INSERT_CHUNK = 10_000      # rows per bulk insert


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
    columns: Dict[str, Any] = {}
    for c in Invoice.__table__.columns:
        columns[c.name] = c
    for c in InvoiceLineDenial.__table__.columns:                 # a line's own value wins over an invoice column of the same name
        columns[c.name] = c
    columns.update(line_id=InvoiceLineDenial.id, invoice_id=Invoice.id, status=Classification.status,
                   category=Classification.category, subcategory=Classification.subcategory,
                   category_group=Classification.category_group, is_denial=Classification.is_denial,
                   needs_rarc_rule=Classification.needs_rarc_rule, suggested_action=Classification.suggested_action,
                   mapping_version_id=Classification.mapping_version_id)
    stmt = (select(*[col.label(name) for name, col in columns.items()])
            .select_from(Invoice)
            .join(InvoiceLineDenial, InvoiceLineDenial.invoice_id == Invoice.id)
            .join(Classification, Classification.line_id == InvoiceLineDenial.id)
            .where(Invoice.batch_id == batch_id).order_by(Invoice.invoice_number, InvoiceLineDenial.line_number))
    df = read_frame(session, stmt)
    df["needs_rarc_rule"] = df["needs_rarc_rule"].eq(True)            # None / NaN -> False
    return df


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

    # Bulk inserts in chunks: one ORM object per line / hypothesis / step used a great deal of time and memory on big batches.
    line_rows: List[Dict[str, Any]] = []
    hyp_rows: List[Dict[str, Any]] = []
    rec_rows: List[Dict[str, Any]] = []
    for a in analyses:
        line_rows.append(dict(run_id=run.id, line_id=a.line_id, outcome=a.outcome, primary_status=a.primary_status,
                              primary_hypothesis_id=a.primary_hypothesis_id,
                              warnings_json=json.dumps(a.warnings) if a.warnings else None))
        for h in a.hypotheses:
            hyp_rows.append(dict(
                run_id=run.id, line_id=a.line_id, rule_id=h.rule_id, hypothesis_id=h.hypothesis_id,
                statement=h.statement, status=h.status, rank=h.rank, is_primary=h.is_primary,
                evidence_json=_dumps(h.evidence), missing_json=_dumps(h.missing)))
        for r in a.recommendations:
            rec_rows.append(dict(
                run_id=run.id, line_id=a.line_id, seq=r.seq, action_id=r.action_id, label=r.label, detail=r.detail,
                owner=r.owner, kind=r.kind, draft_only=r.draft_only, source=r.source, hypothesis_id=r.hypothesis_id,
                rationale=r.rationale, evidence_json=_dumps(r.evidence), missing_json=_dumps(r.missing)))
    for model, rows in ((AnalysisLine, line_rows), (RootCauseHypothesis, hyp_rows), (Recommendation, rec_rows)):
        for i in range(0, len(rows), INSERT_CHUNK):
            session.execute(insert(model.__table__), rows[i:i + INSERT_CHUNK])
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
    stmt = (select(InvoiceLineDenial.id.label("line_id"), Invoice.invoice_number, Invoice.payer_name,
                   InvoiceLineDenial.line_number, InvoiceLineDenial.cpt_hcpcs, InvoiceLineDenial.carc, InvoiceLineDenial.rarc,
                   InvoiceLineDenial.group_code, Classification.category_group, Classification.category,
                   InvoiceLineDenial.outstanding_balance, AnalysisLine.outcome, AnalysisLine.primary_status,
                   AnalysisLine.primary_hypothesis_id, AnalysisLine.warnings_json)
            .select_from(AnalysisLine)
            .join(InvoiceLineDenial, InvoiceLineDenial.id == AnalysisLine.line_id)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .join(Classification, Classification.line_id == InvoiceLineDenial.id)
            .where(AnalysisLine.run_id == run_id).order_by(Invoice.invoice_number, InvoiceLineDenial.line_number))
    df = read_frame(session, stmt)

    # Only the columns needed (not the large evidence JSON), and the missing-information JSON only for primary hypotheses.
    primary_text: Dict[int, str] = {}
    n_hyp: Counter = Counter()
    missing_fields: Dict[int, List[str]] = {}
    for line_id, rank, statement, is_primary, missing_json in session.execute(
            select(RootCauseHypothesis.line_id, RootCauseHypothesis.rank, RootCauseHypothesis.statement,
                   RootCauseHypothesis.is_primary, RootCauseHypothesis.missing_json).where(RootCauseHypothesis.run_id == run_id)):
        n_hyp[line_id] += 1
        if rank == 1:
            primary_text[line_id] = statement
        if is_primary:
            for mi in _loads(missing_json):
                if mi["type"] == "field" and mi["label"] not in missing_fields.setdefault(line_id, []):
                    missing_fields[line_id].append(mi["label"])
    first_action: Dict[int, str] = dict(session.execute(
        select(Recommendation.line_id, Recommendation.label).where(Recommendation.run_id == run_id, Recommendation.seq == 1)).all())

    ids = df["line_id"]
    df["rarc"] = df["rarc"].fillna("")
    df["adjustment_group"] = [GROUP_CODE_LABELS.get(g, g) for g in df["group_code"]]
    df["primary_status"] = df["primary_status"].fillna("")
    df["primary_hypothesis"] = df["primary_hypothesis_id"].fillna("")
    df["most_likely_cause"] = [primary_text.get(i, "") for i in ids]
    df["hypotheses"] = [n_hyp.get(i, 0) for i in ids]
    df["missing_fields"] = ["; ".join(missing_fields.get(i, [])) for i in ids]
    df["first_action"] = [first_action.get(i, "") for i in ids]
    df["warnings"] = [" | ".join(_loads(w)) for w in df["warnings_json"]]
    df["as_of"] = run.as_of.isoformat() if run else ""
    return df[["line_id", "invoice_number", "payer_name", "line_number", "cpt_hcpcs", "carc", "rarc", "adjustment_group",
               "category_group", "category", "outstanding_balance", "outcome", "primary_status", "primary_hypothesis",
               "most_likely_cause", "hypotheses", "missing_fields", "first_action", "warnings", "as_of"]]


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
    for line_id, missing_json in session.execute(select(RootCauseHypothesis.line_id, RootCauseHypothesis.missing_json).where(
            RootCauseHypothesis.run_id == run_id, RootCauseHypothesis.is_primary.is_(True))):
        for mi in _loads(missing_json):
            if mi["type"] not in ("field", "policy") or (line_id, mi["key"]) in seen:
                continue
            seen.add((line_id, mi["key"]))
            counter[mi["label"]] += 1
            why.setdefault(mi["label"], mi["why"])
            source[mi["label"]] = "excluded by policy" if mi["type"] == "policy" else "in your file"
    return pd.DataFrame([{"missing_field": k, "lines": v, "source": source[k], "reason": why[k]}
                         for k, v in counter.most_common()],
                        columns=["missing_field", "lines", "source", "reason"])


def recommendations_df(session: Session, run_id: int) -> pd.DataFrame:
    """Every recommendation with its line identifiers, for export."""
    stmt = (select(Invoice.invoice_number, InvoiceLineDenial.line_number, Recommendation.seq, Recommendation.label.label("action"),
                   Recommendation.owner, Recommendation.kind, Recommendation.draft_only, Recommendation.source,
                   Recommendation.hypothesis_id.label("hypothesis"), Recommendation.rationale.label("why"),
                   Recommendation.review_status)
            .select_from(Recommendation)
            .join(InvoiceLineDenial, InvoiceLineDenial.id == Recommendation.line_id)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .where(Recommendation.run_id == run_id).order_by(Invoice.invoice_number, InvoiceLineDenial.line_number,
                                                             Recommendation.seq))
    df = read_frame(session, stmt)
    df["hypothesis"] = df["hypothesis"].fillna("")
    return df
