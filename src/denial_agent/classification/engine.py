"""Pure, deterministic classification: CARC (+ optional group code / RARC) -> denial category.

No database, no AI. A category is a *label for the denial code*, not a root cause: the
root-cause engine (M3) decides what evidence supports an explanation.

Matching precedence, most specific first (so a RARC rule always beats the generic CARC row):
    CARC + RARC + group  >  CARC + RARC  >  CARC + group  >  CARC alone
A mapping row with a blank group_code / rarc applies to any value.

When several equally specific rows disagree on the category:
  * if they carry a `priority`, the lowest number wins (rows without one rank last);
  * if that still leaves a disagreement the line is 'ambiguous' (never silently picked).
No matching row -> 'unmapped' (never guessed).

Generic CARCs (e.g. CARC 16): when the winning row is the generic CARC row but the line
carries RARC(s), `needs_rarc_rule` is set. The category is still reported, but flagged so
the RARC can be given its own rule rather than being silently lumped into the generic bucket.
"""
from __future__ import annotations

from typing import Dict, List, Tuple

import pandas as pd

MAPPED, UNMAPPED, AMBIGUOUS = "mapped", "unmapped", "ambiguous"

_MATCHED_BY = {3: "carc+rarc+group", 2: "carc+rarc", 1: "carc+group", 0: "carc"}

RESULT_COLUMNS = ["status", "category", "subcategory", "category_group", "matched_by", "suggested_action",
                  "is_denial", "generic", "needs_rarc_rule", "candidates"]

_EMPTY = {"status": UNMAPPED, "category": None, "subcategory": None, "category_group": None, "matched_by": None,
          "suggested_action": None, "is_denial": None, "generic": None, "needs_rarc_rule": None, "candidates": None}


def _score(row: Dict) -> int:
    return (2 if row["rarc"] else 0) + (1 if row["group_code"] else 0)


def _priority(row: Dict) -> float:
    value = str(row.get("priority", "") or "")
    return int(value) if value.isdigit() else float("inf")


def _identity(row: Dict) -> Tuple:
    return (row["category"], row["subcategory"], row.get("category_group", ""))


def classify_one(carc: str, group_code: str, rarcs: List[str], rows_for_carc: List[Dict]) -> Dict:
    matches = [r for r in rows_for_carc
               if (not r["group_code"] or r["group_code"] == group_code)
               and (not r["rarc"] or r["rarc"] in rarcs)]
    if not matches:
        return dict(_EMPTY)
    best = max(_score(r) for r in matches)
    top = [r for r in matches if _score(r) == best]
    matched_by = _MATCHED_BY[best]

    if len({_identity(r) for r in top}) > 1:
        lowest = min(_priority(r) for r in top)
        if lowest != float("inf"):
            top = [r for r in top if _priority(r) == lowest]
            matched_by += "(priority)"
        if len({_identity(r) for r in top}) > 1:
            names = sorted("{} / {}".format(c, s) if s else c for c, s, _g in {_identity(r) for r in top})
            return dict(_EMPTY, status=AMBIGUOUS, matched_by=matched_by, candidates=" | ".join(names))

    row = top[0]
    generic = row.get("is_generic") == "Y"
    return {"status": MAPPED, "category": row["category"], "subcategory": row["subcategory"] or None,
            "category_group": row.get("category_group") or row["category"], "matched_by": matched_by,
            "suggested_action": row["suggested_action"] or None, "is_denial": row.get("is_denial") or None,
            "generic": generic, "needs_rarc_rule": bool(generic and best < 2 and rarcs), "candidates": None}


def classify_lines(lines: pd.DataFrame, mapping: pd.DataFrame) -> pd.DataFrame:
    """Classify each row of `lines` (needs carc, group_code, rarc). Returns RESULT_COLUMNS,
    aligned to lines.index. `mapping` needs carc, group_code, rarc, category plus any of
    subcategory, category_group, is_denial, is_generic, priority, suggested_action
    (blank string = wildcard / absent)."""
    mapping = mapping.copy()
    for col in ("group_code", "rarc", "subcategory", "category_group", "is_denial", "is_generic", "priority",
                "suggested_action"):
        if col not in mapping:
            mapping[col] = ""
    by_carc: Dict[str, List[Dict]] = {}
    for rec in mapping.fillna("").to_dict("records"):
        by_carc.setdefault(rec["carc"], []).append(rec)

    keys = lines[["carc", "group_code", "rarc"]].fillna("").astype(str)
    cache: Dict[Tuple[str, str, str], Dict] = {}
    out: List[Dict] = []
    for carc, group, rarc in keys.itertuples(index=False):
        key = (carc, group, rarc)
        if key not in cache:
            cache[key] = classify_one(carc, group, [t for t in rarc.split(";") if t], by_carc.get(carc, []))
        out.append(cache[key])
    return pd.DataFrame(out, index=lines.index, columns=RESULT_COLUMNS)
