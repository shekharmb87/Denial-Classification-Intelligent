"""Safe CSV export. Cells starting with = + - @ are prefixed so spreadsheet apps
don't execute them as formulas (CSV injection)."""
from __future__ import annotations

import pandas as pd

_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _neutralize(value: object) -> object:
    if isinstance(value, str) and value.startswith(_DANGEROUS_PREFIXES):
        return "'" + value
    return value


def to_safe_csv(df: pd.DataFrame) -> bytes:
    safe = df.copy()
    for col in safe.columns:
        if safe[col].dtype == object:
            safe[col] = safe[col].map(_neutralize)
    return safe.to_csv(index=False).encode("utf-8")
