"""Best-effort screening of free-text cells for patient identifiers.

This is a heuristic safety net, NOT a de-identification guarantee. The primary
control is that only whitelisted schema columns are stored at all.
"""
from __future__ import annotations

import re
from typing import Optional

REDACTED = "[REDACTED - possible patient identifier]"

_PATTERNS = [
    ("SSN-like number", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("phone number", re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)")),
    ("email address", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("identifier label", re.compile(r"(?i:\b(?:mrn|ssn|member\s*id|subscriber\s*id|dob|date of birth)\b)")),
    ("title + name", re.compile(r"\b(?:Mr|Mrs|Ms|Miss)\.?\s+[A-Z][a-z]+")),
]


def find_identifier(text: str) -> Optional[str]:
    """Return a description of the first suspected identifier, else None."""
    for label, pattern in _PATTERNS:
        if pattern.search(text):
            return label
    return None
