"""Data minimisation for anything sent to the model.

Payloads are built from an allow-list of fields (see payloads.py). This module adds two safety nets: exact dates
are replaced with a placeholder, and a final guard refuses to send a payload that contains any identifier from the
batch (invoice numbers, payer claim numbers, NPIs, authorization numbers, real payer names, the provider name).
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Set

from sqlalchemy import select
from sqlalchemy.orm import Session

from denial_agent import config
from denial_agent.db import repository
from denial_agent.db.models import Invoice

_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
MIN_IDENTIFIER_LEN = 3


class LeakError(ValueError):
    """The payload contains an identifier that must not leave the app. Nothing was sent."""


def scrub(text: str) -> str:
    return _ISO_DATE.sub("[date]", text)


def scrub_deep(obj: Any) -> Any:
    if isinstance(obj, str):
        return scrub(obj)
    if isinstance(obj, list):
        return [scrub_deep(v) for v in obj]
    if isinstance(obj, dict):
        return {k: scrub_deep(v) for k, v in obj.items()}
    return obj


def batch_identifiers(session: Session, batch_id: int) -> Set[str]:
    """Every value in the batch that identifies a claim, provider or payer and so must never be sent."""
    found: Set[str] = set()
    cols = (Invoice.invoice_number, Invoice.payer_claim_number, Invoice.rendering_npi, Invoice.billing_npi,
            Invoice.auth_number, Invoice.payer_name, Invoice.payer_key)
    for row in session.execute(select(*cols).where(Invoice.batch_id == batch_id)):
        found.update(str(v).strip() for v in row if v and len(str(v).strip()) >= MIN_IDENTIFIER_LEN)
    provider = repository.get_provider_name(session)
    if provider and provider != config.DEFAULT_PROVIDER_NAME:
        found.add(provider)
    return found


def find_leaks(payload: Any, identifiers: Iterable[str]) -> List[str]:
    text = json.dumps(payload, ensure_ascii=False)
    leaks = []
    for ident in sorted(set(identifiers)):
        pattern = r"(?<![A-Za-z0-9])" + re.escape(ident) + r"(?![A-Za-z0-9])"
        if re.search(pattern, text, re.IGNORECASE):
            leaks.append(ident)
    return leaks


def assert_clean(payload: Any, identifiers: Iterable[str]) -> None:
    leaks = find_leaks(payload, identifiers)
    if leaks:
        raise LeakError("Not sent: the request would have contained {} identifier(s) from this batch. This is a safety "
                        "check; nothing left the app.".format(len(leaks)))


def payload_json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
