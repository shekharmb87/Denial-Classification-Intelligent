"""Check that the numbers in AI text come from the data it was given.

The prompt tells the model to quote figures exactly. This catches the cases where it does not: any number in the
output that is not in the input is returned so the page can warn the reader to verify it. Small whole numbers
(10 or less, for 'three findings', 'top 3') are allowed because they are counting words, not data.
"""
from __future__ import annotations

import re
from typing import Any, List, Set

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
FREE_UP_TO = 10


def _norm(token: str) -> str:
    t = token.replace(",", "")
    if "." in t:
        t = t.rstrip("0").rstrip(".")
    return t.lstrip("0") or "0"


def numbers(text: str) -> Set[str]:
    return {_norm(m) for m in _NUMBER.findall(text)}


def texts(obj: Any) -> List[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        return [t for v in obj for t in texts(v)]
    if isinstance(obj, dict):
        return [t for v in obj.values() for t in texts(v)]
    return []


def ungrounded_numbers(output: Any, source_text: str) -> List[str]:
    """Numbers that appear in the model's output (any string inside it) but not in `source_text`."""
    allowed = numbers(source_text)
    bad = set()
    for piece in texts(output):
        for n in numbers(piece):
            if n in allowed:
                continue
            if n.isdigit() and int(n) <= FREE_UP_TO:
                continue
            bad.add(n)
    return sorted(bad)
