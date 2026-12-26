"""Pure aggregations over the analytics frame (see service.line_frame). No database, no Streamlit.

"Denial lines" are lines whose mapping does not say the code is a non-denial adjustment. Lines whose CARC is not
in the mapping are kept (they may well be denials) under their own label, never dropped or guessed.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

UNMAPPED_LABEL = "Unmapped / ambiguous"
UNCLASSIFIED_LABEL = "Not classified yet"
NO_VALUE_LABEL = "(blank)"

# Fixed display bands for the appeal-deadline view. These describe the data; they are not a policy.
DEADLINE_BANDS = ("Passed", "0-14 days", "15-30 days", "31-60 days", "61+ days", "No deadline known")
STATUS_ORDER = ("supported", "possible", "insufficient", "contradicted", "not analysed")

MONEY_COLUMNS = ("denied_amount", "outstanding_balance")


def denial_lines(df: pd.DataFrame) -> pd.DataFrame:
    """Lines to analyse as denials: everything except mapped non-denial adjustments."""
    if df.empty:
        return df
    return df[df["is_denial"].fillna("") != "N"]


def non_denial_lines(df: pd.DataFrame) -> pd.DataFrame:
    return df[df["is_denial"].fillna("") == "N"] if not df.empty else df


def overview(df: pd.DataFrame) -> Dict[str, Any]:
    denials, adjustments = denial_lines(df), non_denial_lines(df)
    unmapped = denials[denials["category_group"] == UNMAPPED_LABEL]
    unclassified = denials[denials["category_group"] == UNCLASSIFIED_LABEL]
    return {
        "lines": int(len(denials)),
        "invoices": int(denials["invoice_number"].nunique()) if len(denials) else 0,
        "payers": int(denials["payer_name"].nunique()) if len(denials) else 0,
        "outstanding": float(denials["outstanding_balance"].fillna(0).sum()),
        "denied": float(denials["denied_amount"].sum(min_count=1)) if len(denials) and denials["denied_amount"].notna().any() else None,
        "denied_lines_with_amount": int(denials["denied_amount"].notna().sum()) if len(denials) else 0,
        "adjustment_lines": int(len(adjustments)),
        "adjustment_dollars": float(adjustments["outstanding_balance"].fillna(0).sum()),
        "unmapped_lines": int(len(unmapped)), "unmapped_dollars": float(unmapped["outstanding_balance"].fillna(0).sum()),
        "unclassified_lines": int(len(unclassified)),
    }


def by_dimension(df: pd.DataFrame, dim: str) -> pd.DataFrame:
    """Lines, invoices and dollars per value of `dim`, largest outstanding first, with share and cumulative share."""
    cols = [dim, "lines", "invoices", "denied $", "outstanding $", "share %", "cumulative %"]
    if df.empty:
        return pd.DataFrame(columns=cols)
    work = df.copy()
    work[dim] = work[dim].fillna("").replace("", NO_VALUE_LABEL)
    g = work.groupby(dim).agg(lines=("line_id", "size"), invoices=("invoice_number", "nunique"),
                              denied=("denied_amount", lambda s: s.sum(min_count=1)),
                              outstanding=("outstanding_balance", lambda s: s.fillna(0).sum()))
    g = g.reset_index().rename(columns={"denied": "denied $", "outstanding": "outstanding $"})
    g = g.sort_values(["outstanding $", "lines", dim], ascending=[False, False, True]).reset_index(drop=True)
    total = g["outstanding $"].sum()
    g["share %"] = (100 * g["outstanding $"] / total) if total else 0.0
    g["cumulative %"] = g["share %"].cumsum()
    return g[cols]


def concentration(table: pd.DataFrame, top_n: int) -> Optional[Dict[str, Any]]:
    """How much of the outstanding dollars the first `top_n` rows of a by_dimension table hold."""
    if table.empty or len(table) <= top_n:
        return None
    return {"top_n": top_n, "of": int(len(table)), "share": float(table["share %"].head(top_n).sum())}


def top_codes(df: pd.DataFrame, n: int = 15) -> pd.DataFrame:
    """The CARC (+RARC) combinations that hold the most outstanding dollars."""
    cols = ["code", "carc", "rarc", "category", "category_group", "lines", "outstanding $", "share %"]
    if df.empty:
        return pd.DataFrame(columns=cols)
    work = df.copy()
    work["rarc"] = work["rarc"].fillna("")
    for c in ("category", "category_group"):
        work[c] = work[c].fillna("")
    g = work.groupby(["carc", "rarc"]).agg(
        category=("category", lambda s: next((v for v in s if v), "")),
        category_group=("category_group", "first"), lines=("line_id", "size"),
        outstanding=("outstanding_balance", lambda s: s.fillna(0).sum())).reset_index()
    g = g.rename(columns={"outstanding": "outstanding $"})
    g["code"] = g.apply(lambda r: "CARC {}{}".format(r["carc"], " / " + r["rarc"] if r["rarc"] else ""), axis=1)
    total = g["outstanding $"].sum()
    g["share %"] = (100 * g["outstanding $"] / total) if total else 0.0
    g = g.sort_values(["outstanding $", "lines", "code"], ascending=[False, False, True]).head(n).reset_index(drop=True)
    return g[cols]


def monthly(df: pd.DataFrame, date_col: str = "denial_date") -> pd.DataFrame:
    """Lines and outstanding dollars per calendar month of `date_col`, including empty months in between."""
    cols = ["month", "lines", "outstanding $"]
    if df.empty or date_col not in df.columns:
        return pd.DataFrame(columns=cols)
    dates = pd.to_datetime(df[date_col], errors="coerce")
    work = pd.DataFrame({"month": dates.dt.to_period("M").dt.to_timestamp(), "line_id": df["line_id"],
                         "outstanding": df["outstanding_balance"].fillna(0)}).dropna(subset=["month"])
    if work.empty:
        return pd.DataFrame(columns=cols)
    g = work.groupby("month").agg(lines=("line_id", "size"), outstanding=("outstanding", "sum"))
    g = g.reindex(pd.date_range(g.index.min(), g.index.max(), freq="MS"), fill_value=0)
    g.index.name = "month"
    return g.reset_index().rename(columns={"outstanding": "outstanding $"})[cols]


def heatmap(df: pd.DataFrame, rows: str = "payer_name", cols: str = "category_group", top_rows: int = 10,
            top_cols: int = 8) -> pd.DataFrame:
    """Long-format outstanding dollars for the biggest `rows` x `cols` cells. Everything beyond the cap is folded
    into 'All other' so no cell is silently dropped and the grid stays readable."""
    out_cols = [rows, cols, "lines", "outstanding $"]
    if df.empty:
        return pd.DataFrame(columns=out_cols)
    work = df[[rows, cols, "line_id", "outstanding_balance"]].copy()
    for c in (rows, cols):
        work[c] = work[c].fillna("").replace("", NO_VALUE_LABEL)
    work["outstanding_balance"] = work["outstanding_balance"].fillna(0)

    def fold(series: pd.Series, n: int) -> pd.Series:
        ranked = work.groupby(series.name)["outstanding_balance"].sum().sort_values(ascending=False)
        keep = set(ranked.index[:n])
        return series.where(series.isin(keep), "All other") if len(ranked) > n else series

    work[rows], work[cols] = fold(work[rows], top_rows), fold(work[cols], top_cols)
    g = work.groupby([rows, cols]).agg(lines=("line_id", "size"), outstanding=("outstanding_balance", "sum")).reset_index()
    return g.rename(columns={"outstanding": "outstanding $"})[out_cols]


def adjustment_groups(df: pd.DataFrame) -> pd.DataFrame:
    return by_dimension(df, "adjustment_group")


# ---- needs a root-cause analysis / worklist -------------------------------------------------------------
def cause_status(df: pd.DataFrame) -> pd.DataFrame:
    """How well the claim data explained each denial line's most likely cause."""
    cols = ["evidence", "lines", "outstanding $", "share %"]
    if df.empty or "primary_status" not in df.columns:
        return pd.DataFrame(columns=cols)
    status = df["primary_status"].fillna("").replace("", "not analysed")
    work = pd.DataFrame({"evidence": status, "line_id": df["line_id"], "o": df["outstanding_balance"].fillna(0)})
    g = work.groupby("evidence").agg(lines=("line_id", "size"), outstanding=("o", "sum")).reset_index()
    g = g.rename(columns={"outstanding": "outstanding $"})
    g["_o"] = g["evidence"].map({k: i for i, k in enumerate(STATUS_ORDER)}).fillna(len(STATUS_ORDER))
    g = g.sort_values("_o").drop(columns="_o").reset_index(drop=True)
    total = g["outstanding $"].sum()
    g["share %"] = (100 * g["outstanding $"] / total) if total else 0.0
    return g[cols]


def top_causes(df: pd.DataFrame, n: int = 15) -> pd.DataFrame:
    """Most likely causes ranked by dollars (best-supported hypothesis per line, not a confirmed cause)."""
    cols = ["cause", "hypothesis", "lines", "supported", "outstanding $"]
    if df.empty or "primary_hypothesis" not in df.columns:
        return pd.DataFrame(columns=cols)
    work = df[df["primary_hypothesis"].fillna("") != ""]
    if work.empty:
        return pd.DataFrame(columns=cols)
    g = work.groupby("primary_hypothesis").agg(
        cause=("most_likely_cause", "first"), lines=("line_id", "size"),
        supported=("primary_status", lambda s: int((s == "supported").sum())),
        outstanding=("outstanding_balance", lambda s: s.fillna(0).sum())).reset_index()
    g = g.rename(columns={"primary_hypothesis": "hypothesis", "outstanding": "outstanding $"})
    g = g.sort_values(["outstanding $", "lines", "hypothesis"], ascending=[False, False, True]).head(n).reset_index(drop=True)
    return g[cols]


def deadline_band(days: Any) -> str:
    if days is None or (isinstance(days, float) and np.isnan(days)) or pd.isna(days):
        return "No deadline known"
    days = int(days)
    if days < 0:
        return "Passed"
    if days <= 14:
        return "0-14 days"
    if days <= 30:
        return "15-30 days"
    if days <= 60:
        return "31-60 days"
    return "61+ days"


def deadline_exposure(df: pd.DataFrame) -> pd.DataFrame:
    """Outstanding dollars by time left to appeal (needs a built worklist). Every band is always listed."""
    cols = ["time left to appeal", "lines", "outstanding $", "share %"]
    if df.empty or "appeal_days_remaining" not in df.columns:
        return pd.DataFrame(columns=cols)
    df = df[df["tier"].notna()]                      # only lines that are on the worklist have a deadline view
    if df.empty:
        return pd.DataFrame(columns=cols)
    work = pd.DataFrame({"band": df["appeal_days_remaining"].map(deadline_band), "line_id": df["line_id"],
                         "o": df["outstanding_balance"].fillna(0)})
    g = work.groupby("band").agg(lines=("line_id", "size"), outstanding=("o", "sum"))
    g = g.reindex(list(DEADLINE_BANDS), fill_value=0).reset_index().rename(
        columns={"band": "time left to appeal", "outstanding": "outstanding $"})
    total = g["outstanding $"].sum()
    g["share %"] = (100 * g["outstanding $"] / total) if total else 0.0
    return g[cols]
