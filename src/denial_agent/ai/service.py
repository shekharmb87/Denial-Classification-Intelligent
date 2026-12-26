"""Generate, store and read back AI explanations. Opt-in, de-identified, cached, audited."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from denial_agent import config
from denial_agent.ai import client as ai_client
from denial_agent.ai import grounding, payloads, prompts, redact
from denial_agent.analytics import service as analytics
from denial_agent.db import repository
from denial_agent.db.models import AiOutput, Classification, Invoice, InvoiceLineDenial
from denial_agent.ingestion.schema import GROUP_CODE_LABELS
from denial_agent.prioritization import service as prioritization
from denial_agent.rootcause import service as rootcause

KIND_LINE, KIND_SUMMARY = "line_explanation", "executive_summary"


class AiNotEnabled(ai_client.AiError):
    """An admin has not turned AI explanations on."""


class NothingToExplain(ValueError):
    """The earlier steps this text is written from have not been run."""


# ---- switch ---------------------------------------------------------------------------------
def is_enabled(session: Session) -> bool:
    return repository.get_setting(session, config.AI_SETTING_KEY, "0") == "1"


def set_enabled(session: Session, on: bool, username: str) -> None:
    repository.set_setting(session, config.AI_SETTING_KEY, "1" if on else "0", username)


# ---- building requests ----------------------------------------------------------------------------
def _line_facts(session: Session, batch_id: int, line_id: int) -> Dict[str, Any]:
    row = session.execute(
        select(Invoice, InvoiceLineDenial, Classification).join(InvoiceLineDenial, InvoiceLineDenial.invoice_id == Invoice.id)
        .outerjoin(Classification, Classification.line_id == InvoiceLineDenial.id)
        .where(Invoice.batch_id == batch_id, InvoiceLineDenial.id == line_id)).first()
    if row is None:
        raise ValueError("Line {} is not in batch {}.".format(line_id, batch_id))
    inv, line, cl = row
    return {"carc": line.carc, "rarc": line.rarc, "adjustment_group": GROUP_CODE_LABELS.get(line.group_code, line.group_code),
            "cpt_hcpcs": line.cpt_hcpcs, "payer_type": inv.payer_type, "outstanding_balance": line.outstanding_balance,
            "category_group": cl.category_group if cl and cl.status == "mapped" else None,
            "category": cl.category if cl and cl.status == "mapped" else None}


def build_line_request(session: Session, batch_id: int, line_id: int) -> Dict[str, Any]:
    run = rootcause.latest_run(session, batch_id)
    if run is None:
        raise NothingToExplain("Run the root-cause analysis for this batch first.")
    detail = rootcause.line_detail(session, run.id, line_id)
    if detail["outcome"] is None:
        raise ValueError("Line {} is not part of analysis run {}.".format(line_id, run.id))
    payload = payloads.line_payload(_line_facts(session, batch_id, line_id), detail)
    return {"kind": KIND_LINE, "payload": payload, "analysis_run_id": run.id, "priority_run_id": None, "line_id": line_id,
            "aliases": None, "system": prompts.LINE_SYSTEM, "schema": prompts.LINE_SCHEMA, "effort": "medium"}


def build_summary_request(session: Session, batch_id: int) -> Dict[str, Any]:
    data = analytics.line_frame(session, batch_id)
    if data.frame.empty or (data.frame["class_status"] == "not classified").all():
        raise NothingToExplain("Classify this batch first (and ideally run the analysis and build the worklist).")
    aliases = payloads.PayerAliases(list(data.frame["payer_name"].dropna().unique()))
    lanes = None
    if data.priority_run is not None:
        lanes = prioritization.lane_summary(prioritization.worklist_df(session, data.priority_run.id))
    payload = payloads.summary_payload(data.frame, lanes, aliases, data.analysis_run is not None, data.priority_run is not None)
    return {"kind": KIND_SUMMARY, "payload": payload, "analysis_run_id": data.analysis_run.id if data.analysis_run else None,
            "priority_run_id": data.priority_run.id if data.priority_run else None, "line_id": None, "aliases": aliases,
            "system": prompts.SUMMARY_SYSTEM, "schema": prompts.SUMMARY_SCHEMA, "effort": "medium"}


def _input_hash(request: Dict[str, Any]) -> str:
    body = json.dumps({"p": request["payload"], "v": prompts.PROMPT_VERSION, "m": config.AI_MODEL, "k": request["kind"]},
                      sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# ---- generating -----------------------------------------------------------------------------------
def _cached(session: Session, request: Dict[str, Any], batch_id: int, digest: str) -> Optional[AiOutput]:
    return session.scalar(select(AiOutput).where(
        AiOutput.kind == request["kind"], AiOutput.batch_id == batch_id, AiOutput.input_hash == digest,
        AiOutput.line_id.is_(request["line_id"]) if request["line_id"] is None else AiOutput.line_id == request["line_id"])
        .order_by(AiOutput.id.desc()).limit(1))


def _generate(session: Session, request: Dict[str, Any], batch_id: int, username: str, client: Any, force: bool) -> AiOutput:
    if not is_enabled(session):
        raise AiNotEnabled("AI explanations are switched off. An admin can turn them on under Admin > AI.")
    redact.assert_clean(request["payload"], redact.batch_identifiers(session, batch_id))     # raises before anything is sent
    digest = _input_hash(request)
    if not force:
        hit = _cached(session, request, batch_id, digest)
        if hit is not None:
            return hit
    text = redact.payload_json(request["payload"])
    result = ai_client.generate(client or ai_client.make_client(), system=request["system"],
                                user=prompts.user_message(text), schema=request["schema"], effort=request["effort"])
    bad = grounding.ungrounded_numbers(result.data, text)
    data = request["aliases"].restore_deep(result.data) if request["aliases"] else result.data
    out = AiOutput(kind=request["kind"], batch_id=batch_id, line_id=request["line_id"],
                   analysis_run_id=request["analysis_run_id"], priority_run_id=request["priority_run_id"],
                   model_requested=config.AI_MODEL, model_served=result.model_served, prompt_version=prompts.PROMPT_VERSION,
                   input_hash=digest, request_json=text, output_json=json.dumps(data, ensure_ascii=False),
                   ungrounded_json=json.dumps(bad) if bad else None, usage_json=json.dumps(result.usage),
                   created_by=username)
    session.add(out)
    repository.audit(session, username, "ai_generated", "{} batch {}{} model={} tokens={}/{} ungrounded={}".format(
        request["kind"], batch_id, " line {}".format(request["line_id"]) if request["line_id"] else "",
        result.model_served, result.usage.get("input_tokens"), result.usage.get("output_tokens"), len(bad)))
    session.flush()
    return out


def explain_line(session: Session, batch_id: int, line_id: int, username: str, client: Any = None,
                 force: bool = False) -> AiOutput:
    return _generate(session, build_line_request(session, batch_id, line_id), batch_id, username, client, force)


def executive_summary(session: Session, batch_id: int, username: str, client: Any = None, force: bool = False) -> AiOutput:
    return _generate(session, build_summary_request(session, batch_id), batch_id, username, client, force)


# ---- reading back -----------------------------------------------------------------------------------
def latest_output(session: Session, kind: str, batch_id: int, line_id: Optional[int] = None) -> Optional[AiOutput]:
    stmt = select(AiOutput).where(AiOutput.kind == kind, AiOutput.batch_id == batch_id)
    stmt = stmt.where(AiOutput.line_id.is_(None)) if line_id is None else stmt.where(AiOutput.line_id == line_id)
    return session.scalar(stmt.order_by(AiOutput.id.desc()).limit(1))


def view(out: AiOutput) -> Dict[str, Any]:
    return {"id": out.id, "kind": out.kind, "data": json.loads(out.output_json),
            "ungrounded": json.loads(out.ungrounded_json) if out.ungrounded_json else [],
            "model": out.model_served or out.model_requested, "created_by": out.created_by, "created_at": out.created_at,
            "usage": json.loads(out.usage_json) if out.usage_json else {}, "analysis_run_id": out.analysis_run_id,
            "priority_run_id": out.priority_run_id, "prompt_version": out.prompt_version}


def stale_reasons(session: Session, out: AiOutput) -> list:
    """Why this text may no longer match the current results (empty = current)."""
    reasons = []
    latest_analysis = rootcause.latest_run(session, out.batch_id)
    if out.analysis_run_id and latest_analysis and latest_analysis.id != out.analysis_run_id:
        reasons.append("The root-cause analysis was re-run after this text was written.")
    latest_priority = prioritization.latest_run(session, out.batch_id)
    if out.kind == KIND_SUMMARY and (latest_priority.id if latest_priority else None) != out.priority_run_id:
        reasons.append("The worklist was rebuilt (or built) after this text was written.")
    if out.prompt_version != prompts.PROMPT_VERSION:
        reasons.append("The instructions given to the model have changed since this text was written.")
    return reasons


def as_markdown(v: Dict[str, Any]) -> str:
    """The summary as plain Markdown for pasting into an email or document, with its AI label."""
    d = v["data"]
    lines = ["# Executive summary (AI-generated)", "", "_Written by {} from de-identified results of a rule-based analysis. "
             "A person should check it against the tables before relying on it._".format(v["model"]), "", d["headline"], ""]
    for title, key in (("Key findings", "key_findings"), ("Where to focus", "where_to_focus"),
                       ("Risks and caveats", "risks_and_caveats"), ("What this data cannot tell you", "data_gaps")):
        lines += ["## " + title] + ["- " + item for item in d[key]] + [""]
    return "\n".join(lines)
