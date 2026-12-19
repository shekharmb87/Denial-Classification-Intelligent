"""Read an uploaded CSV / Excel file into a raw all-string DataFrame."""
from __future__ import annotations

import io
from typing import List, Optional

import pandas as pd

from denial_agent import config


class LoadError(ValueError):
    """The file can't be read at all (wrong type, too large, unreadable)."""


def excel_sheet_names(file_bytes: bytes) -> List[str]:
    try:
        return pd.ExcelFile(io.BytesIO(file_bytes), engine="openpyxl").sheet_names
    except Exception as exc:  # noqa: BLE001 - surface any parser failure as LoadError
        raise LoadError("Could not open the Excel file: {}".format(exc)) from exc


def load_raw(file_name: str, file_bytes: bytes, sheet_name: Optional[str] = None) -> pd.DataFrame:
    """Return every cell as a string; blanks become ''. Row order is preserved."""
    if len(file_bytes) > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise LoadError("File is larger than {} MB.".format(config.MAX_UPLOAD_MB))
    lower = file_name.lower()
    try:
        if lower.endswith(".csv"):
            try:
                df = pd.read_csv(io.BytesIO(file_bytes), dtype=str, keep_default_na=False,
                                 encoding="utf-8-sig")
            except UnicodeDecodeError:
                df = pd.read_csv(io.BytesIO(file_bytes), dtype=str, keep_default_na=False,
                                 encoding="latin-1")
        elif lower.endswith((".xlsx", ".xlsm")):
            df = pd.read_excel(io.BytesIO(file_bytes), dtype=str, keep_default_na=False,
                               sheet_name=sheet_name or 0, engine="openpyxl")
        else:
            raise LoadError("Unsupported file type. Upload a .csv or .xlsx file.")
    except LoadError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LoadError("Could not read the file: {}".format(exc)) from exc

    if df.empty:
        raise LoadError("The file has no data rows.")
    if len(df) > config.MAX_UPLOAD_ROWS:
        raise LoadError("File has {:,} rows; the limit is {:,}.".format(len(df), config.MAX_UPLOAD_ROWS))
    return df.fillna("")
