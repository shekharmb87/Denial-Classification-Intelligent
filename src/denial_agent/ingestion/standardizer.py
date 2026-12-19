"""Map headers to the schema, drop non-whitelisted columns, parse and clean values."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

from denial_agent.ingestion import phi
from denial_agent.ingestion.issues import ERROR, INFO, WARNING, Issue
from denial_agent.ingestion.schema import (
    ALIAS_MAP,
    BLOCKED_HEADER_PATTERNS,
    COLUMN_BY_NAME,
    COLUMN_NAMES,
    GROUP_CODES,
    REQUIRED,
    normalize_header,
)

_BLANK_TOKENS = {"nan", "nat", "none", "null", "n/a"}
_TRUE = {"Y", "YES", "TRUE", "T", "1"}
_FALSE = {"N", "NO", "FALSE", "F", "0"}
_PAYER_TYPES = {
    "commercial": "Commercial", "medicare": "Medicare", "medicaid": "Medicaid", "other": "Other",
}
_AMOUNT_RE = re.compile(r"^\d+(\.\d+)?$")
_CARC_PREFIX_RE = re.compile(r"^({})[-_:\s]?([A-Z]?\d{{1,3}})$".format("|".join(GROUP_CODES)))
_DOT_ZERO_RE = re.compile(r"^(\d+)\.0+$")
_LIST_SPLIT_RE = re.compile(r"[;,\s]+")


@dataclass
class StandardizeResult:
    df: pd.DataFrame                      # typed canonical columns (+ source_row, payer_key)
    raw: pd.DataFrame                     # canonical columns as cleaned strings (for reject export)
    issues: List[Issue] = field(default_factory=list)
    mapped: Dict[str, str] = field(default_factory=dict)          # source header -> schema column
    dropped: List[Tuple[str, str]] = field(default_factory=list)  # (source header, reason)
    parse_failed: Set[Tuple[int, str]] = field(default_factory=set)  # (row, column)
    derived: List[str] = field(default_factory=list)


def _clean_strings(series: pd.Series) -> pd.Series:
    s = series.astype(str).str.strip()
    return s.mask(s.str.lower().isin(_BLANK_TOKENS), "")


def _to_amount(text: str) -> Tuple[float, bool]:
    """Return (value, failed). Blank -> (nan, False)."""
    if text == "":
        return np.nan, False
    t = text.replace("$", "").replace(",", "").replace(" ", "")
    negative = False
    if t.startswith("(") and t.endswith(")"):
        negative, t = True, t[1:-1]
    if t.startswith("-"):
        negative, t = True, t[1:]
    elif t.endswith("-"):
        negative, t = True, t[:-1]
    if not _AMOUNT_RE.match(t):
        return np.nan, True
    value = float(t)
    return round(-value if negative else value, 2), False


def _parse_dates(raw_col: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(raw_col.where(raw_col != "", None), errors="coerce", format="mixed")
    out_of_range = (parsed < pd.Timestamp("1990-01-01")) | (parsed > pd.Timestamp("2100-12-31"))
    return parsed.mask(out_of_range)


def _normalize_list(text: str) -> str:
    tokens = [t for t in _LIST_SPLIT_RE.split(text.upper()) if t]
    return ";".join(tokens)


def standardize(raw_df: pd.DataFrame) -> StandardizeResult:
    issues: List[Issue] = []
    mapped: Dict[str, str] = {}
    dropped: List[Tuple[str, str]] = []

    # ---- 1. header mapping (whitelist only) -------------------------------------------
    for header in raw_df.columns:
        norm = normalize_header(header)
        canon = ALIAS_MAP.get(norm)
        if canon and canon not in mapped.values():
            mapped[header] = canon
            continue
        if canon:
            reason = "duplicate of an already-mapped column ({})".format(canon)
            dropped.append((header, reason))
            issues.append(Issue(WARNING, "DUPLICATE_COLUMN", "Column '{}' ignored: {}.".format(header, reason),
                                field=canon))
            continue
        blocked_reason = next((why for pat, why in BLOCKED_HEADER_PATTERNS if pat.search(norm)), None)
        if blocked_reason:
            dropped.append((header, blocked_reason))
            issues.append(Issue(WARNING, "BLOCKED_COLUMN",
                                "Column '{}' was dropped and NOT stored ({}). "
                                "Do not include patient information in uploads.".format(header, blocked_reason)))
        else:
            dropped.append((header, "not part of the schema"))
            issues.append(Issue(INFO, "UNMAPPED_COLUMN", "Column '{}' is not in the schema and was ignored.".format(header)))

    # ---- 2. canonical raw frame of cleaned strings -----------------------------------
    n = len(raw_df)
    raw = pd.DataFrame({name: [""] * n for name in COLUMN_NAMES}, index=raw_df.index)
    for header, canon in mapped.items():
        raw[canon] = _clean_strings(raw_df[header])

    for name in COLUMN_NAMES:
        kind = COLUMN_BY_NAME[name].kind
        if kind in ("id", "int", "npi", "code", "codelist"):
            raw[name] = raw[name].str.replace(_DOT_ZERO_RE, r"\1", regex=True)
        if kind in ("code", "codelist", "npi"):
            raw[name] = raw[name].str.upper()

    raw.insert(0, "source_row", np.arange(n) + 2)

    # ---- 3. screen free text for patient identifiers; redact whole cell ----------------
    for name in COLUMN_NAMES:
        if COLUMN_BY_NAME[name].kind != "free_text":
            continue
        for idx in raw.index[raw[name] != ""]:
            found = phi.find_identifier(raw.at[idx, name])
            if found:
                raw.at[idx, name] = phi.REDACTED
                issues.append(Issue(WARNING, "POSSIBLE_PHI_TEXT",
                                    "Possible patient identifier ({}) in '{}'; the cell was redacted.".format(found, name),
                                    row=int(raw.at[idx, "source_row"]), field=name,
                                    invoice_number=raw.at[idx, "invoice_number"] or None))

    derived: List[str] = []

    # ---- 4. split "CO-45" style CARCs into group + code --------------------------------
    carc_upper = raw["carc"].str.upper()
    prefix = carc_upper.str.extract(_CARC_PREFIX_RE)
    has_prefix = prefix[0].notna()
    if has_prefix.any():
        for idx in raw.index[has_prefix]:
            grp, code = prefix.at[idx, 0], prefix.at[idx, 1]
            existing = raw.at[idx, "group_code"].upper()
            if existing and existing != grp:
                issues.append(Issue(WARNING, "GROUP_CODE_CONFLICT",
                                    "CARC '{}' has group {} but group_code column says {}; using {}.".format(
                                        raw.at[idx, "carc"], grp, existing, existing),
                                    row=int(raw.at[idx, "source_row"]), field="group_code",
                                    invoice_number=raw.at[idx, "invoice_number"] or None))
            elif not existing:
                raw.at[idx, "group_code"] = grp
            raw.at[idx, "carc"] = code
        derived.append("group_code")
        issues.append(Issue(INFO, "DERIVED_GROUP_CODE",
                            "{} row(s) had the group code embedded in the CARC (e.g. 'CO-45'); it was split out.".format(
                                int(has_prefix.sum())), field="carc"))
    raw["group_code"] = raw["group_code"].str.upper()

    # ---- 5. derive line numbers only when the column is absent ------------------------
    if "line_number" not in mapped.values():
        has_inv = raw["invoice_number"] != ""
        raw.loc[has_inv, "line_number"] = (raw[has_inv].groupby("invoice_number").cumcount() + 1).astype(str)
        derived.append("line_number")
        issues.append(Issue(INFO, "DERIVED_LINE_NUMBER",
                            "No line_number column found; line numbers were assigned from row order within each invoice.",
                            field="line_number"))

    # ---- 6. typed frame ---------------------------------------------------------------
    df = raw.copy()
    parse_failed: Set[Tuple[int, str]] = set()

    def _fail(idx: int, col: str, code: str, message: str, severity: str) -> None:
        row = int(raw.at[idx, "source_row"])
        parse_failed.add((row, col))
        issues.append(Issue(severity, code, message, row=row, field=col,
                            invoice_number=raw.at[idx, "invoice_number"] or None))

    for name in COLUMN_NAMES:
        spec = COLUMN_BY_NAME[name]
        severity = ERROR if spec.tier == REQUIRED else WARNING
        if spec.kind == "date":
            df[name] = _parse_dates(raw[name])
            for idx in raw.index[(raw[name] != "") & df[name].isna()]:
                _fail(idx, name, "INVALID_DATE", "'{}' is not a valid date: {!r}.".format(name, raw.at[idx, name]), severity)
        elif spec.kind == "amount":
            parsed = raw[name].map(_to_amount)
            df[name] = parsed.map(lambda t: t[0]).astype(float)
            for idx in raw.index[parsed.map(lambda t: t[1])]:
                _fail(idx, name, "INVALID_AMOUNT", "'{}' is not a valid amount: {!r}.".format(name, raw.at[idx, name]), severity)
        elif spec.kind == "int":
            nums = pd.to_numeric(raw[name], errors="coerce")
            bad = (raw[name] != "") & (nums.isna() | (nums % 1 != 0) | (nums < 1))
            df[name] = nums.where(~bad).astype("Int64")
            for idx in raw.index[bad]:
                _fail(idx, name, "INVALID_LINE_NUMBER", "'{}' must be a positive whole number: {!r}.".format(name, raw.at[idx, name]), ERROR)
        elif spec.kind == "flag":
            up = raw[name].str.upper()
            df[name] = np.where(up.isin(_TRUE), "Y", np.where(up.isin(_FALSE), "N", ""))
            for idx in raw.index[(raw[name] != "") & (df[name] == "")]:
                _fail(idx, name, "INVALID_FLAG", "'{}' must be Y or N: {!r}. Treated as unknown.".format(name, raw.at[idx, name]), WARNING)
        elif spec.kind == "codelist":
            df[name] = raw[name].map(_normalize_list)

    # payer_type: only the four documented values; anything else is left unknown, never guessed.
    pt_lower = raw["payer_type"].str.lower()
    df["payer_type"] = pt_lower.map(_PAYER_TYPES).fillna("")
    for idx in raw.index[(raw["payer_type"] != "") & (df["payer_type"] == "")]:
        _fail(idx, "payer_type", "INVALID_PAYER_TYPE",
              "payer_type {!r} is not Commercial/Medicare/Medicaid/Other. Treated as unknown.".format(raw.at[idx, "payer_type"]), WARNING)

    df["payer_key"] = raw["payer_name"].str.upper().str.replace(r"\s+", " ", regex=True)
    raw_out = raw.copy()
    return StandardizeResult(df=df, raw=raw_out, issues=issues, mapped=mapped, dropped=dropped,
                             parse_failed=parse_failed, derived=derived)


def completeness(df: pd.DataFrame) -> pd.DataFrame:
    """Share of rows with a value, per schema column."""
    rows = []
    total = len(df)
    for name in COLUMN_NAMES:
        col = df[name]
        populated = int((col.notna() & (col.astype(str) != "")).sum()) if total else 0
        spec = COLUMN_BY_NAME[name]
        rows.append({
            "column": name, "level": spec.level, "tier": spec.tier,
            "populated": populated, "total": total,
            "pct": round(100.0 * populated / total, 1) if total else 0.0,
            "impact_if_missing": spec.impact,
        })
    return pd.DataFrame(rows)
