"""Parse and validate a CARC -> denial-category mapping file (CSV or Excel).

The mapping is the user's (RCM SME's) property. This module never fills in or "corrects"
categories; it only reads, validates, and shows what would change.
"""
from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import pandas as pd

from denial_agent.ingestion.issues import ERROR, INFO, WARNING, Issue
from denial_agent.ingestion.loader import LoadError
from denial_agent.ingestion.schema import GROUP_CODES, normalize_header

MAX_ROWS = 20_000
MAX_LABEL_LEN = 200

COLUMNS = ["carc", "group_code", "rarc", "priority", "description", "category", "subcategory", "category_group",
           "is_denial", "is_generic", "suggested_action", "provenance", "source", "source_url", "notes"]

_ALIASES: Dict[str, str] = {}
for _canon, _names in {
    "carc": ["carc", "carc_code", "code", "denial_code", "reason_code"],
    "group_code": ["group_code", "group", "adjustment_group", "claim_adjustment_group_code"],
    "rarc": ["rarc", "rarc_code", "remark_code"],
    "priority": ["priority", "rarc_priority"],
    "description": ["description", "carc_description", "x12_description"],
    "category": ["primary_denial_category", "denial_category", "category"],
    "subcategory": ["subcategory", "sub_category", "denial_subcategory"],
    "category_group": ["category_group", "denial_category_group", "group_category", "rollup", "roll_up", "rollup_category"],
    "is_denial": ["is_denial", "is_true_denial", "true_denial", "denial_flag", "denial_y_n"],
    "is_generic": ["generic_carc", "is_generic", "generic", "generic_code"],
    "suggested_action": ["suggested_rcm_action", "suggested_action", "rcm_action", "action"],
    "provenance": ["mapping_provenance", "provenance"],
    "source": ["source"],
    "source_url": ["source_url", "url"],
    "notes": ["notes", "note", "comments"],
}.items():
    for _n in _names:
        _ALIASES[_n] = _canon

_CARC_RE = re.compile(r"^(\d{1,3}|[A-Z]\d{1,2})$")
_RARC_RE = re.compile(r"^[A-Z]{1,5}\d{1,4}$")
_BLANK = {"nan", "none", "null", "n/a"}
_YES = {"Y", "YES", "TRUE", "1"}
_NO = {"N", "NO", "FALSE", "0"}
_DENIAL_YES = _YES | {"DENIAL"}
_DENIAL_NO = _NO | {"NON-DENIAL", "NON DENIAL", "NONDENIAL", "NOT A DENIAL", "ADJUSTMENT"}


@dataclass
class PreparedMapping:
    file_name: str
    sha256: str
    df: pd.DataFrame                         # clean rows (only those without errors)
    issues: List[Issue]
    notes: Dict[str, str]                    # the workbook's Read Me, if present
    mapped_columns: Dict[str, str]
    ignored_columns: List[str]
    source_rows: int
    diff: pd.DataFrame = field(default_factory=pd.DataFrame)

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == ERROR)

    @property
    def warning_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == WARNING)

    @property
    def category_count(self) -> int:
        return int(self.df["category"].nunique()) if len(self.df) else 0

    @property
    def group_count(self) -> int:
        groups = self.df["category_group"] if len(self.df) else pd.Series(dtype=str)
        return int(groups[groups != ""].nunique())

    @property
    def can_activate(self) -> bool:
        return self.error_count == 0 and len(self.df) > 0

    def issues_df(self) -> pd.DataFrame:
        return pd.DataFrame([{"severity": i.severity, "code": i.code, "row": i.row, "field": i.field,
                              "message": i.message} for i in self.issues],
                            columns=["severity", "code", "row", "field", "message"])


def sheet_names(file_name: str, data: bytes) -> List[str]:
    if not file_name.lower().endswith((".xlsx", ".xlsm")):
        return []
    try:
        return pd.ExcelFile(io.BytesIO(data), engine="openpyxl").sheet_names
    except Exception as exc:  # noqa: BLE001
        raise LoadError("Could not open the Excel file: {}".format(exc)) from exc


def guess_sheet(names: List[str]) -> Optional[str]:
    for n in names:
        if "mapping" in n.lower():
            return n
    return names[0] if names else None


def _clean(series: pd.Series) -> pd.Series:
    s = series.astype(str).str.strip()
    return s.mask(s.str.lower().isin(_BLANK), "")


def _read(file_name: str, data: bytes, sheet: Optional[str]) -> pd.DataFrame:
    lower = file_name.lower()
    try:
        if lower.endswith(".csv"):
            try:
                return pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding="utf-8-sig")
            except UnicodeDecodeError:
                return pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding="latin-1")
        if lower.endswith((".xlsx", ".xlsm")):
            return pd.read_excel(io.BytesIO(data), dtype=str, keep_default_na=False,
                                 sheet_name=sheet or guess_sheet(sheet_names(file_name, data)), engine="openpyxl")
    except LoadError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LoadError("Could not read the file: {}".format(exc)) from exc
    raise LoadError("Unsupported file type. Upload a .csv or .xlsx file.")


def _read_me(file_name: str, data: bytes) -> Dict[str, str]:
    """Capture the workbook's own Read Me (Item / Details) so its caveats stay with the version."""
    if not file_name.lower().endswith((".xlsx", ".xlsm")):
        return {}
    try:
        for name in sheet_names(file_name, data):
            if normalize_header(name) in ("read_me", "readme"):
                frame = pd.read_excel(io.BytesIO(data), sheet_name=name, dtype=str, keep_default_na=False,
                                      engine="openpyxl")
                if frame.shape[1] >= 2:
                    return {str(a).strip(): str(b).strip() for a, b in zip(frame.iloc[:, 0], frame.iloc[:, 1])
                            if str(a).strip()}
    except Exception:  # noqa: BLE001 - the Read Me is optional context, never a reason to fail the import
        return {}
    return {}


def prepare_mapping(file_name: str, data: bytes, sheet: Optional[str] = None,
                    active: Optional[pd.DataFrame] = None) -> PreparedMapping:
    raw = _read(file_name, data, sheet)
    if raw.empty:
        raise LoadError("The mapping sheet has no data rows.")
    if len(raw) > MAX_ROWS:
        raise LoadError("Mapping has {:,} rows; the limit is {:,}.".format(len(raw), MAX_ROWS))

    issues: List[Issue] = []
    mapped: Dict[str, str] = {}
    ignored: List[str] = []
    for header in raw.columns:
        norm = normalize_header(header)
        canon = _ALIASES.get(norm) or ("description" if norm.startswith("description") else None)
        if canon and canon not in mapped.values():
            mapped[header] = canon
        else:
            ignored.append(header)
            issues.append(Issue(INFO, "IGNORED_COLUMN", "Column '{}' was ignored.".format(header)))
    for required in ("carc", "category"):
        if required not in mapped.values():
            raise LoadError("Required column missing: '{}' (accepted headers include {}).".format(
                required, ", ".join(sorted(k for k, v in _ALIASES.items() if v == required))))

    df = pd.DataFrame({c: [""] * len(raw) for c in COLUMNS}, index=raw.index)
    for header, canon in mapped.items():
        df[canon] = _clean(raw[header])
    df["carc"] = df["carc"].str.upper().str.replace(r"^(\d+)\.0+$", r"\1", regex=True)
    df["group_code"] = df["group_code"].str.upper()
    df["rarc"] = df["rarc"].str.upper()
    df["priority"] = df["priority"].str.replace(r"^(\d+)\.0+$", r"\1", regex=True)
    df.insert(0, "source_row", range(2, len(df) + 2))

    bad_rows = set()

    def err(rec: Dict, code: str, message: str, fld: str) -> None:
        bad_rows.add(rec["source_row"])
        issues.append(Issue(ERROR, code, message, row=int(rec["source_row"]), field=fld))

    def warn(rec: Dict, code: str, message: str, fld: str) -> None:
        issues.append(Issue(WARNING, code, message, row=int(rec["source_row"]), field=fld))

    seen: Dict[tuple, int] = {}
    for rec in df.to_dict("records"):
        if not rec["carc"]:
            err(rec, "MISSING_CARC", "CARC is blank.", "carc")
        elif not _CARC_RE.match(rec["carc"]):
            err(rec, "INVALID_CARC", "CARC {!r} is not a valid code format.".format(rec["carc"]), "carc")
        if not rec["category"]:
            err(rec, "MISSING_CATEGORY", "Denial category is blank.", "category")
        for col in ("category", "subcategory"):
            if len(rec[col]) > MAX_LABEL_LEN:
                err(rec, "TOO_LONG", "'{}' is longer than {} characters.".format(col, MAX_LABEL_LEN), col)
        if rec["group_code"] and rec["group_code"] not in GROUP_CODES:
            err(rec, "INVALID_GROUP_CODE", "group_code {!r} must be one of {}.".format(
                rec["group_code"], "/".join(GROUP_CODES)), "group_code")
        if rec["rarc"] and not _RARC_RE.match(rec["rarc"]):
            err(rec, "INVALID_RARC", "RARC {!r} must be a single valid code (one RARC per row).".format(rec["rarc"]), "rarc")
        if rec["priority"] and not (rec["priority"].isdigit() and int(rec["priority"]) >= 1):
            err(rec, "INVALID_PRIORITY", "priority {!r} must be a whole number >= 1 (1 wins).".format(rec["priority"]), "priority")
        elif rec["priority"] and not rec["rarc"]:
            warn(rec, "PRIORITY_WITHOUT_RARC", "priority only breaks ties between RARC rows; ignored here.", "priority")
        if len(rec["category_group"]) > MAX_LABEL_LEN:
            err(rec, "TOO_LONG", "'category_group' is longer than {} characters.".format(MAX_LABEL_LEN), "category_group")
        if rec["carc"]:
            key = (rec["carc"], rec["group_code"], rec["rarc"])
            if key in seen:
                err(rec, "DUPLICATE_KEY", "Duplicate of row {} (same CARC / group / RARC).".format(seen[key]), "carc")
            else:
                seen[key] = rec["source_row"]

    # Soft normalisation (warnings only; the row is still usable)
    for col, yes, no, code in (("is_denial", _DENIAL_YES, _DENIAL_NO, "INVALID_IS_DENIAL"),
                               ("is_generic", _YES, _NO, "INVALID_IS_GENERIC")):
        up = df[col].str.upper()
        df[col] = pd.Series(["Y" if v in yes else "N" if v in no else "" for v in up], index=df.index)
        for idx in df.index[(up != "") & (df[col] == "")]:
            warn(df.loc[idx].to_dict(), code, "{} must be Y or N; treated as unknown.".format(col), col)
    if "category_group" not in mapped.values():
        issues.append(Issue(INFO, "NO_CATEGORY_GROUP", "No Category Group column: roll-up reporting will use the detailed category.", field="category_group"))
    else:
        blank_groups = int(((df["category_group"] == "") & ~df["source_row"].isin(bad_rows)).sum())
        if blank_groups:
            issues.append(Issue(WARNING, "CATEGORY_GROUP_BLANK", "{} row(s) have no Category Group; they will be reported under "
                                "their detailed category.".format(blank_groups), field="category_group"))
    unsafe = (df["source_url"] != "") & ~df["source_url"].str.lower().str.match(r"^https?://")
    for idx in df.index[unsafe]:
        warn(df.loc[idx].to_dict(), "INVALID_URL", "source_url must start with http:// or https://; cleared.", "source_url")
    df.loc[unsafe, "source_url"] = ""

    clean = df[~df["source_row"].isin(bad_rows)].reset_index(drop=True)
    if len(clean):
        n_groups = clean.loc[clean["category_group"] != "", "category_group"].nunique()
        issues.append(Issue(INFO, "SUMMARY", "{:,} mapping row(s), {} distinct categor{}{}.".format(
            len(clean), clean["category"].nunique(), "y" if clean["category"].nunique() == 1 else "ies",
            ", rolled up into {} group(s)".format(n_groups) if n_groups else "")))

    prepared = PreparedMapping(file_name=file_name, sha256=hashlib.sha256(data).hexdigest(), df=clean,
                               issues=issues, notes=_read_me(file_name, data), mapped_columns=mapped,
                               ignored_columns=ignored, source_rows=len(raw))
    prepared.diff = diff_mappings(active, clean) if active is not None else pd.DataFrame()
    return prepared


def diff_mappings(old: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """Rows added / removed / re-categorised relative to the active mapping."""
    key = ["carc", "group_code", "rarc"]
    cols = ["category", "subcategory", "category_group", "is_denial"]
    o = old[key + cols].copy() if len(old) else pd.DataFrame(columns=key + cols)
    n = new[key + cols].copy() if len(new) else pd.DataFrame(columns=key + cols)
    merged = o.merge(n, on=key, how="outer", suffixes=("_old", "_new"), indicator=True)
    merged["_merge"] = merged["_merge"].astype(str)   # categorical columns can't be fillna("")'d
    out = []
    for r in merged.fillna("").to_dict("records"):
        if r["_merge"] == "right_only":
            change = "added"
        elif r["_merge"] == "left_only":
            change = "removed"
        elif any(r[c + "_old"] != r[c + "_new"] for c in cols):
            change = "changed"
        else:
            continue
        out.append({"change": change, "carc": r["carc"], "group_code": r["group_code"], "rarc": r["rarc"],
                    "old_category": r["category_old"], "old_group": r["category_group_old"],
                    "old_is_denial": r["is_denial_old"], "new_category": r["category_new"],
                    "new_group": r["category_group_new"], "new_is_denial": r["is_denial_new"]})
    return pd.DataFrame(out, columns=["change", "carc", "group_code", "rarc", "old_category", "old_group",
                                      "old_is_denial", "new_category", "new_group", "new_is_denial"])
