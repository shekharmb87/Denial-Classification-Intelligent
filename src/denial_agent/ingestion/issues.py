from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

ERROR = "error"      # row (and its whole invoice) is rejected
WARNING = "warning"  # row is loaded, but the user should look
INFO = "info"


@dataclass(frozen=True)
class Issue:
    severity: str
    code: str
    message: str
    row: Optional[int] = None            # spreadsheet row number (header = row 1)
    field: Optional[str] = None
    invoice_number: Optional[str] = None
