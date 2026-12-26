"""Read an uploaded CSV / Excel file into a raw all-string DataFrame."""
from __future__ import annotations

import io
import zipfile
from typing import List, Optional

import pandas as pd

from denial_agent import config


class LoadError(ValueError):
    """The file can't be read at all (wrong type, too large, unreadable)."""


def _check_xlsx(file_bytes: bytes) -> None:
    """An .xlsx is a zip. Refuse one that is not, or that would expand to an unreasonable size (a zip bomb), before any parser
    sees it: the 25 MB upload limit alone says nothing about how big the contents are."""
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            expanded = sum(info.file_size for info in zf.infolist())
    except zipfile.BadZipFile as exc:
        raise LoadError("This is not a valid Excel (.xlsx) file.") from exc
    if expanded > config.MAX_XLSX_EXPANDED_MB * 1024 * 1024:
        raise LoadError("The Excel file expands to more than {} MB, which is more than this tool will open. "
                        "Save the sheet as CSV instead.".format(config.MAX_XLSX_EXPANDED_MB))


def excel_sheet_names(file_bytes: bytes) -> List[str]:
    if len(file_bytes) > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise LoadError("File is larger than {} MB.".format(config.MAX_UPLOAD_MB))
    _check_xlsx(file_bytes)
    try:
        return pd.ExcelFile(io.BytesIO(file_bytes), engine="openpyxl").sheet_names
    except Exception as exc:  # noqa: BLE001 - surface any parser failure as LoadError
        raise LoadError("Could not open the Excel file: {}".format(exc)) from exc


def load_raw(file_name: str, file_bytes: bytes, sheet_name: Optional[str] = None) -> pd.DataFrame:
    """Return every cell as a string; blanks become ''. Row order is preserved."""
    if len(file_bytes) > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise LoadError("File is larger than {} MB.".format(config.MAX_UPLOAD_MB))
    lower = file_name.lower()
    cap = config.MAX_UPLOAD_ROWS + 1          # read one row past the limit so "too many rows" is detected without reading it all
    try:
        if lower.endswith(".csv"):
            try:
                df = pd.read_csv(io.BytesIO(file_bytes), dtype=str, keep_default_na=False,
                                 encoding="utf-8-sig", nrows=cap)
            except UnicodeDecodeError:
                df = pd.read_csv(io.BytesIO(file_bytes), dtype=str, keep_default_na=False,
                                 encoding="latin-1", nrows=cap)
        elif lower.endswith((".xlsx", ".xlsm")):
            _check_xlsx(file_bytes)
            df = pd.read_excel(io.BytesIO(file_bytes), dtype=str, keep_default_na=False,
                               sheet_name=sheet_name or 0, engine="openpyxl", nrows=cap)
        else:
            raise LoadError("Unsupported file type. Upload a .csv or .xlsx file.")
    except LoadError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LoadError("Could not read the file: {}".format(exc)) from exc

    if df.empty:
        raise LoadError("The file has no data rows.")
    if len(df) > config.MAX_UPLOAD_ROWS:
        raise LoadError("File has more than {:,} rows; the limit is {:,}.".format(config.MAX_UPLOAD_ROWS, config.MAX_UPLOAD_ROWS))
    return df.fillna("")
