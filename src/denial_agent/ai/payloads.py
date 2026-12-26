"""Build what the model is allowed to see. Every field is listed here by name (an allow-list); anything not listed
is never sent. Identifiers (invoice and claim numbers, NPIs, authorization numbers, patient-like fields, free-text
remark and note columns) are not in these structures at all, payers are replaced by placeholders, and dates are scrubbed.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import pandas as pd

from denial_agent.ai import redact
from denial_agent.analytics import metrics

LIMITATIONS = [
    "The file contains denied lines only, so there is no denial rate.",
    "There is no recovery, appeal-outcome or payment-after-appeal data, so nothing can be said about what will be recovered.",
    "Dollars are the outstanding balance on each denial line.",
    "Causes are hypotheses tested against the claim data, not confirmed reasons.",
]


def usd(value: Optional[float]) -> str:
    return "n/a" if value is None or pd.isna(value) else "${:,.2f}".format(float(value))


def pct(value: Optional[float]) -> str:
    return "n/a" if value is None or pd.isna(value) else "{:.1f}%".format(float(value))


class PayerAliases:
    """Real payer name <-> placeholder, so payer names never leave the app but can be put back in the text we show."""

    def __init__(self, names: List[str]):
        self.to_alias = {n: "PAYER_{:02d}".format(i) for i, n in enumerate(sorted({n for n in names if n}), start=1)}
        self.to_real = {a: n for n, a in self.to_alias.items()}

    def alias(self, name: Optional[str]) -> str:
        return self.to_alias.get(name or "", "PAYER_??")

    def restore(self, text: str) -> str:
        # longest alias first so PAYER_10 is never read as PAYER_1 followed by '0'
        for alias in sorted(self.to_real, key=len, reverse=True):
            text = re.sub(r"\b" + re.escape(alias) + r"\b", lambda _m, a=alias: self.to_real[a], text)
        return text

    def restore_deep(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.restore(obj)
        if isinstance(obj, list):
            return [self.restore_deep(v) for v in obj]
        if isinstance(obj, dict):
            return {k: self.restore_deep(v) for k, v in obj.items()}
        return obj


# ---- one denial line ---------------------------------------------------------------------------
def line_payload(facts: Dict[str, Any], detail: Dict[str, Any]) -> Dict[str, Any]:
    """`facts`: the line's own coded attributes. `detail`: rootcause.service.line_detail for the same line."""
    payload = {
        "denial": {
            "carc": facts["carc"], "rarc": facts.get("rarc") or None, "adjustment_group": facts.get("adjustment_group"),
            "procedure_code": facts.get("cpt_hcpcs"), "category_group": facts.get("category_group"),
            "category": facts.get("category"), "payer_type": facts.get("payer_type") or "not given",
            "outstanding_balance": usd(facts.get("outstanding_balance"))},
        "analysis_outcome": detail.get("outcome"),
        "warnings": list(detail.get("warnings") or []),
        "hypotheses": [{
            "id": h["id"], "statement": h["statement"], "status": h["status"], "is_most_likely": h["is_primary"],
            "evidence": [{"check": e["label"], "found": e["actual"], "role": e["kind"], "holds": e["result"]}
                         for e in h["evidence"]],
            "missing_information": [{"item": m["label"], "why": m["why"]} for m in h["missing"]]}
            for h in detail.get("hypotheses", [])],
        "suggested_steps": [{
            "order": r["seq"], "step": r["label"], "detail": r["detail"], "owner": r["owner"], "kind": r["kind"],
            "draft_only": r["draft_only"], "reason": r["rationale"]} for r in detail.get("recommendations", [])],
    }
    return redact.scrub_deep(payload)


# ---- one batch -----------------------------------------------------------------------------------
def _rows(df: pd.DataFrame, cols: Dict[str, str], money: List[str], percent: List[str]) -> List[Dict[str, Any]]:
    out = []
    for rec in df.to_dict("records"):
        row: Dict[str, Any] = {}
        for src, dst in cols.items():
            v = rec[src]
            row[dst] = usd(v) if src in money else pct(v) if src in percent else (v.item() if hasattr(v, "item") else v)
        out.append(row)
    return out


def summary_payload(frame: pd.DataFrame, lanes: Optional[pd.DataFrame], aliases: PayerAliases,
                    has_analysis: bool, has_worklist: bool) -> Dict[str, Any]:
    work = frame.copy()
    work["payer_name"] = work["payer_name"].map(aliases.alias)
    den = metrics.denial_lines(work)
    ov = metrics.overview(work)
    cats = metrics.by_dimension(den, "category_group")
    payers = metrics.by_dimension(den, "payer_name")
    codes = metrics.top_codes(den, 8)
    months = metrics.monthly(den)
    payload: Dict[str, Any] = {
        "scope": {
            "denial_lines": ov["lines"], "invoices": ov["invoices"], "payers": ov["payers"],
            "outstanding_dollars": usd(ov["outstanding"]), "denied_dollars": usd(ov["denied"]) if ov["denied"] is not None else None,
            "non_denial_adjustment_lines_excluded": ov["adjustment_lines"],
            "lines_with_code_not_in_mapping": ov["unmapped_lines"], "dollars_with_code_not_in_mapping": usd(ov["unmapped_dollars"])},
        "top_category_groups": _rows(cats.head(6), {"category_group": "group", "lines": "lines", "outstanding $": "outstanding",
                                                    "share %": "share"}, ["outstanding $"], ["share %"]),
        "number_of_category_groups": int(len(cats)),
        "top_payers": _rows(payers.head(5), {"payer_name": "payer", "lines": "lines", "outstanding $": "outstanding",
                                             "share %": "share"}, ["outstanding $"], ["share %"]),
        "number_of_payers": int(len(payers)),
        "top_codes": _rows(codes, {"code": "code", "category": "category", "lines": "lines", "outstanding $": "outstanding"},
                           ["outstanding $"], []),
        "by_denial_month": [] if months.empty else _rows(
            months.assign(month=months["month"].dt.strftime("%Y-%m")),
            {"month": "month", "lines": "lines", "outstanding $": "outstanding"}, ["outstanding $"], []),
        "limitations": LIMITATIONS,
    }
    if has_analysis:
        payload["how_well_the_data_explains_the_denials"] = _rows(
            metrics.cause_status(den), {"evidence": "evidence_level", "lines": "lines", "outstanding $": "outstanding",
                                        "share %": "share"}, ["outstanding $"], ["share %"])
        payload["most_likely_causes"] = _rows(
            metrics.top_causes(den, 6), {"hypothesis": "id", "cause": "statement", "lines": "lines", "supported": "lines_supported",
                                         "outstanding $": "outstanding"}, ["outstanding $"], [])
    else:
        payload["how_well_the_data_explains_the_denials"] = "root-cause analysis not run"
    if has_worklist and lanes is not None:
        payload["worklist_lanes"] = _rows(lanes.drop(columns=["what it means"], errors="ignore"),
                                          {"lane": "lane", "lines": "lines", "outstanding $": "outstanding"}, ["outstanding $"], [])
        payload["time_left_to_appeal"] = _rows(
            metrics.deadline_exposure(den), {"time left to appeal": "band", "lines": "lines", "outstanding $": "outstanding",
                                             "share %": "share"}, ["outstanding $"], ["share %"])
    else:
        payload["worklist_lanes"] = "worklist not built"
    return redact.scrub_deep(payload)
