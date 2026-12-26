"""Apply review decisions, and read the queue and history back. Every change is a new ReviewDecision row plus an audit entry."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from denial_agent.auth import users
from denial_agent.db import repository
from denial_agent.db.frames import read_frame
from denial_agent.db.models import (AnalysisRun, Classification, Invoice, InvoiceLineDenial, PriorityItem, PriorityRun,
                                    Recommendation, ReviewDecision)
from denial_agent.ingestion import phi
from denial_agent.prioritization import scoring
from denial_agent.review import workflow as wf
from denial_agent.rootcause import service as rootcause

SEPARATE_DUTIES_KEY = "review_separate_duties"
MAX_COMMENT_LEN = 2000


class NotAllowed(wf.WorkflowError):
    """This person may not take this action."""


class Conflict(wf.WorkflowError):
    """The step changed since the person opened it. Nothing was saved."""


class StaleRun(wf.WorkflowError):
    """The step belongs to an analysis that has since been re-run."""


class CommentRequired(wf.WorkflowError):
    """This action needs a reason."""


class UnsafeComment(wf.WorkflowError):
    """The comment looks like it contains a patient identifier. Nothing was saved."""


# ---- settings ---------------------------------------------------------------------------------------------
def separate_duties(session: Session) -> bool:
    """When on (the default), the person who ran an analysis cannot approve its steps."""
    return repository.get_setting(session, SEPARATE_DUTIES_KEY, "1") != "0"


def set_separate_duties(session: Session, on: bool, username: str) -> None:
    repository.set_setting(session, SEPARATE_DUTIES_KEY, "1" if on else "0", username)


# ---- acting -----------------------------------------------------------------------------------------------
def apply_action(session: Session, recommendation_id: int, action: str, actor: str, comment: str = "",
                 expected_status: Optional[str] = None, attested: bool = False) -> ReviewDecision:
    """Move one suggested step to its next status. The actor's role is read from the database, never taken on trust.

    `expected_status` is the status the person saw when they opened the step; if it has changed since, nothing is saved."""
    role = users.get_role(session, actor)
    if role is None:
        raise NotAllowed("This account is not active.")
    rec = session.get(Recommendation, recommendation_id)
    if rec is None:
        raise ValueError("Step {} does not exist.".format(recommendation_id))
    run = session.get(AnalysisRun, rec.run_id)
    latest = rootcause.latest_run(session, run.batch_id)
    if latest is not None and latest.id != run.id:
        raise StaleRun("The analysis for this batch was re-run after this step was suggested. Review the current run's steps instead.")
    if expected_status is not None and expected_status != rec.review_status:
        raise Conflict("This step was changed by someone else (it is now '{}'). Reload and look again.".format(
            wf.STATUS_LABELS.get(rec.review_status, rec.review_status).lower()))

    needs_review = wf.requires_review(rec.kind, rec.draft_only)
    transition = wf.resolve(rec.review_status, action, needs_review)
    if not users.can(role, transition.permission):
        raise NotAllowed("Your role ({}) cannot {}.".format(role, transition.label.lower()))
    note = " ".join((comment or "").split())
    if wf.comment_required(transition, needs_review) and not note:
        raise CommentRequired("Please say why: a comment is required to {}.".format(transition.label.lower()))
    if len(note) > MAX_COMMENT_LEN:
        raise ValueError("The comment is too long (limit {} characters).".format(MAX_COMMENT_LEN))
    found = phi.find_identifier_in_comment(note)
    if found:                       # comments are permanent and exportable, so refuse rather than store a suspected identifier
        raise UnsafeComment("The comment looks like it contains a {}. Comments are permanent and may be exported, so they must "
                            "not hold patient information. Describe the reason without it.".format(found))
    if action == "approve":
        if not attested:
            raise NotAllowed("Confirm that you reviewed the evidence before approving.")
        if separate_duties(session) and actor == run.run_by:
            raise NotAllowed("You ran this analysis, so someone else must approve its steps. "
                             "(An admin can change this under Admin > Review.)")

    from_status = rec.review_status
    rec.review_status = transition.target
    decision = ReviewDecision(
        recommendation_id=rec.id, run_id=run.id, line_id=rec.line_id, action=action, from_status=from_status,
        to_status=transition.target, actor=actor, actor_role=role, comment=note or None, attested=bool(attested),
        stale_reasons_json=json.dumps(rootcause.staleness(session, run)) if action == "approve" else None)
    session.add(decision)
    repository.audit(session, actor, "review_" + action, "step {} line {} run {}: {} -> {}".format(
        rec.id, rec.line_id, run.id, from_status, transition.target))
    session.flush()
    return decision


# ---- reading ----------------------------------------------------------------------------------------------
def _priority_for(session: Session, run: AnalysisRun) -> Dict[int, Tuple[int, str, float]]:
    prio = session.scalar(select(PriorityRun).where(PriorityRun.batch_id == run.batch_id, PriorityRun.analysis_run_id == run.id)
                          .order_by(PriorityRun.id.desc()).limit(1))
    if prio is None:
        return {}
    return {p.line_id: (p.rank, p.tier, p.score) for p in session.scalars(select(PriorityItem).where(PriorityItem.run_id == prio.id))}


def queue_df(session: Session, batch_id: int) -> Tuple[Optional[AnalysisRun], pd.DataFrame]:
    """Every suggested step of the batch's latest analysis, with its review status and the line it belongs to."""
    run = rootcause.latest_run(session, batch_id)
    cols = ["rec_id", "line_id", "rank", "lane", "score", "invoice_number", "line_number", "cpt_hcpcs", "payer_name", "carc",
            "category_group", "outstanding_balance", "seq", "step", "kind", "owner", "draft_only", "needs_review", "status",
            "status_label", "last_by", "last_at", "last_comment"]
    if run is None:
        return None, pd.DataFrame(columns=cols)
    last: Dict[int, ReviewDecision] = {}
    for d in session.scalars(select(ReviewDecision).where(ReviewDecision.run_id == run.id).order_by(ReviewDecision.id)):
        last[d.recommendation_id] = d
    prio = _priority_for(session, run)
    stmt = (select(Recommendation.id.label("rec_id"), Recommendation.line_id, Invoice.invoice_number,
                   InvoiceLineDenial.line_number, InvoiceLineDenial.cpt_hcpcs, Invoice.payer_name, InvoiceLineDenial.carc,
                   Classification.category_group, InvoiceLineDenial.outstanding_balance, Recommendation.seq,
                   Recommendation.label.label("step"), Recommendation.kind, Recommendation.owner, Recommendation.draft_only,
                   Recommendation.review_status.label("status"))
            .select_from(Recommendation)
            .join(InvoiceLineDenial, InvoiceLineDenial.id == Recommendation.line_id)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .outerjoin(Classification, Classification.line_id == InvoiceLineDenial.id)
            .where(Recommendation.run_id == run.id))
    df = read_frame(session, stmt)
    if df.empty:
        return run, pd.DataFrame(columns=cols)
    df["rank"] = [prio[i][0] if i in prio else None for i in df["line_id"]]
    df["lane"] = [scoring.TIER_LABELS[prio[i][1]] if i in prio else "" for i in df["line_id"]]
    df["score"] = [prio[i][2] if i in prio else None for i in df["line_id"]]
    df["needs_review"] = [wf.requires_review(k, d) for k, d in zip(df["kind"], df["draft_only"])]
    df["status_label"] = [wf.STATUS_LABELS.get(st, st) for st in df["status"]]
    df["last_by"] = [last[r].actor if r in last else "" for r in df["rec_id"]]
    df["last_at"] = [last[r].decided_at if r in last else None for r in df["rec_id"]]
    df["last_comment"] = [(last[r].comment or "") if r in last else "" for r in df["rec_id"]]
    df = df[cols]
    df["_r"] = pd.to_numeric(df["rank"], errors="coerce").fillna(10 ** 9)
    df = df.sort_values(["_r", "invoice_number", "line_number", "seq"]).drop(columns="_r").reset_index(drop=True)
    return run, df


def status_counts(df: pd.DataFrame) -> Dict[str, int]:
    out = {s: 0 for s in wf.STATUSES}
    if not df.empty:
        out.update({k: int(v) for k, v in df["status"].value_counts().items() if k in out})
    out["needs_review_now"] = int(((df["status"] == wf.PENDING) & df["needs_review"]).sum()) if not df.empty else 0
    return out


def history(session: Session, recommendation_id: int) -> List[Dict[str, Any]]:
    return [{"when": d.decided_at, "who": d.actor, "role": d.actor_role, "action": wf.TRANSITIONS[d.action].label if d.action in wf.TRANSITIONS else d.action,
             "from": wf.STATUS_LABELS.get(d.from_status, d.from_status), "to": wf.STATUS_LABELS.get(d.to_status, d.to_status),
             "comment": d.comment or "", "confirmed_evidence_reviewed": d.attested,
             "out_of_date_at_the_time": json.loads(d.stale_reasons_json) if d.stale_reasons_json else []}
            for d in session.scalars(select(ReviewDecision).where(ReviewDecision.recommendation_id == recommendation_id)
                                     .order_by(ReviewDecision.id))]


def decision_log_df(session: Session, batch_id: int) -> pd.DataFrame:
    """Every decision on every analysis run of the batch, oldest first, for the screen and for export."""
    stmt = (select(ReviewDecision, Recommendation, Invoice, InvoiceLineDenial)
            .join(Recommendation, Recommendation.id == ReviewDecision.recommendation_id)
            .join(InvoiceLineDenial, InvoiceLineDenial.id == ReviewDecision.line_id)
            .join(Invoice, Invoice.id == InvoiceLineDenial.invoice_id)
            .join(AnalysisRun, AnalysisRun.id == ReviewDecision.run_id)
            .where(AnalysisRun.batch_id == batch_id).order_by(ReviewDecision.id))
    return pd.DataFrame([{
        "decision_id": d.id, "when_utc": d.decided_at.strftime("%Y-%m-%d %H:%M:%S"), "invoice_number": inv.invoice_number,
        "line_number": line.line_number, "step": rec.label, "kind": rec.kind, "action": d.action,
        "from": d.from_status, "to": d.to_status, "by": d.actor, "role": d.actor_role, "comment": d.comment or "",
        "confirmed_evidence_reviewed": d.attested, "analysis_run": d.run_id} for d, rec, inv, line in session.execute(stmt)],
        columns=["decision_id", "when_utc", "invoice_number", "line_number", "step", "kind", "action", "from", "to", "by",
                 "role", "comment", "confirmed_evidence_reviewed", "analysis_run"])
