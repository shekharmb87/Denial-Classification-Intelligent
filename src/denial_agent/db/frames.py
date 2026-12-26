"""Read a query straight into a DataFrame without building an ORM object per row.

The result tables run to hundreds of thousands of rows on a big file; creating three ORM objects for every row (a line, its invoice
and its classification) was the main cost of every page load. Selecting the columns needed is several times faster.
"""
from __future__ import annotations

import pandas as pd
from sqlalchemy import Select
from sqlalchemy.orm import Session


def read_frame(session: Session, stmt: Select) -> pd.DataFrame:
    """Run a select of (labelled) columns into a frame whose columns are the select's labels, in order."""
    result = session.execute(stmt)
    return pd.DataFrame(result.all(), columns=list(result.keys()))

