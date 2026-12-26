"""Plain data containers shared by the rule engine, the service and the UI."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

SUPPORTED, POSSIBLE, INSUFFICIENT, CONTRADICTED = "supported", "possible", "insufficient", "contradicted"
STATUS_ORDER = {SUPPORTED: 0, POSSIBLE: 1, INSUFFICIENT: 2, CONTRADICTED: 3}
STATUS_LABELS = {
    SUPPORTED: "Supported by claim data",
    POSSIBLE: "Possible",
    INSUFFICIENT: "Insufficient evidence",
    CONTRADICTED: "Contradicted by claim data",
}

# line outcomes
ANALYSED, NON_DENIAL, UNMAPPED = "analysed", "non_denial", "unmapped"

# evidence kinds
SUPPORTS, CONFLICTS, CONTEXT = "supports", "conflicts", "context"

# field states
PRESENT, ABSENT, UNKNOWN = "present", "absent", "unknown"


@dataclass(frozen=True)
class EvidenceItem:
    kind: str                 # supports | conflicts | context
    key: str
    label: str
    actual: str               # the value as found, in words ("none on claim", "not provided in this file", ...)
    result: Optional[bool]    # True = the check holds, False = it does not, None = could not be evaluated
    state: str                # present | absent | unknown

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "key": self.key, "label": self.label, "actual": self.actual,
                "result": self.result, "state": self.state}


@dataclass(frozen=True)
class MissingItem:
    type: str                 # "field" (could be supplied in the file) | "policy" (excluded by policy) | "external"
    key: str
    label: str
    why: str

    def to_dict(self) -> Dict[str, str]:
        return {"type": self.type, "key": self.key, "label": self.label, "why": self.why}


@dataclass
class HypothesisResult:
    rule_id: str
    hypothesis_id: str
    statement: str
    status: str
    rank: int = 0
    is_primary: bool = False
    evidence: List[EvidenceItem] = field(default_factory=list)
    missing: List[MissingItem] = field(default_factory=list)


@dataclass
class RecommendationResult:
    seq: int
    action_id: str
    label: str
    detail: str
    owner: str
    kind: str
    draft_only: bool
    source: str               # rule | mapping | system
    hypothesis_id: Optional[str]
    rationale: str
    evidence: List[EvidenceItem] = field(default_factory=list)
    missing: List[MissingItem] = field(default_factory=list)


@dataclass
class LineAnalysis:
    line_id: int
    outcome: str
    primary_status: Optional[str] = None
    primary_hypothesis_id: Optional[str] = None
    hypotheses: List[HypothesisResult] = field(default_factory=list)
    recommendations: List[RecommendationResult] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
