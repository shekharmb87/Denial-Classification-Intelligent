from __future__ import annotations

import io
from typing import Dict, List

import pandas as pd
import pytest

from denial_agent import synthetic
from denial_agent.db import session as db_session
from denial_agent.ingestion import service


@pytest.fixture
def db(tmp_path):
    """A fresh SQLite database per test."""
    db_session.init_db("sqlite:///" + (tmp_path / "test.db").as_posix())
    yield
    db_session._engine = None
    db_session._factory = None


@pytest.fixture(scope="session")
def synthetic_clean():
    return synthetic.generate(300, 7)


@pytest.fixture(scope="session")
def synthetic_messy(synthetic_clean):
    clean, _truth = synthetic_clean
    return synthetic.make_messy(clean, 11)


def csv_bytes(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False).encode("utf-8")


def base_row(**overrides) -> Dict[str, str]:
    """One fully valid line using schema column names (all strings, like a CSV)."""
    row = {
        "invoice_number": "INV1", "payer_name": "Payer Alpha", "payer_type": "Commercial",
        "date_of_service": "2026-03-01", "claim_submission_date": "2026-03-10", "denial_date": "2026-04-05",
        "line_number": "1", "cpt_hcpcs": "99213", "modifiers": "", "billed_amount": "100.00",
        "denied_amount": "100.00", "outstanding_balance": "100.00",
        "group_code": "CO", "carc": "50", "rarc": "",
    }
    row.update(overrides)
    return row


def prepare(rows: List[Dict[str, str]], file_name: str = "t.csv", payer_rule_keys=None):
    return service.prepare_batch(file_name, csv_bytes(pd.DataFrame(rows)), payer_rule_keys=payer_rule_keys)


def codes(prepared, severity: str = None) -> List[str]:
    return [i.code for i in prepared.issues if severity is None or i.severity == severity]
