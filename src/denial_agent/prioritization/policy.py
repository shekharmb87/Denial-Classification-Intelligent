"""Load and strictly validate the prioritisation policy (weights, bands and thresholds).

The policy file holds judgement calls (how much money vs time vs evidence matters), not payer facts. A typo
raises PolicyError rather than silently changing how the worklist is ranked.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml

POLICY_FILE = Path(__file__).resolve().parent / "policy.yaml"
STATUSES = ("supported", "possible", "insufficient", "contradicted", "unmapped")
WEIGHT_KEYS = ("value", "urgency", "evidence")


class PolicyError(ValueError):
    """The prioritisation policy file is malformed."""


@dataclass(frozen=True)
class Policy:
    weights: Dict[str, float]
    full_score_at: float
    bands: Tuple[Tuple[int, float], ...]        # (within_days, score), ascending
    beyond_bands: float
    unknown: float
    passed: float
    evidence: Dict[str, float]
    urgent_within_days: int
    low_value_below: float
    fingerprint: str


def _unit(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise PolicyError("{}: must be a number between 0 and 1".format(where))
    return float(value)


def _number(value: Any, where: str, minimum: float, strict: bool = False) -> float:
    ok = (not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
          and (value > minimum if strict else value >= minimum))
    if not ok:
        raise PolicyError("{}: must be a number {} {}".format(where, ">" if strict else ">=", minimum))
    return float(value)


def _section(raw: Dict[str, Any], key: str, allowed: set) -> Dict[str, Any]:
    section = raw.get(key)
    if not isinstance(section, dict):
        raise PolicyError("'{}' section is missing or not a mapping".format(key))
    extra = set(section) - allowed
    if extra:
        raise PolicyError("{}: unexpected key(s) {}".format(key, sorted(extra)))
    missing = allowed - set(section)
    if missing:
        raise PolicyError("{}: missing key(s) {}".format(key, sorted(missing)))
    return section


def parse_policy(raw: Any) -> Policy:
    if not isinstance(raw, dict):
        raise PolicyError("The policy must be a mapping")
    extra = set(raw) - {"version", "weights", "value", "urgency", "evidence", "tiers"}
    if extra:
        raise PolicyError("unexpected top-level key(s) {}".format(sorted(extra)))
    if raw.get("version") != 1:
        raise PolicyError("version must be 1")

    w_raw = _section(raw, "weights", set(WEIGHT_KEYS))
    weights = {k: _unit(w_raw[k], "weights." + k) for k in WEIGHT_KEYS}
    if abs(sum(weights.values()) - 1.0) > 1e-6:
        raise PolicyError("weights must add up to 1.0 (they add up to {:g})".format(sum(weights.values())))

    value = _section(raw, "value", {"full_score_at"})
    full = _number(value["full_score_at"], "value.full_score_at", 0, strict=True)

    u_raw = _section(raw, "urgency", {"bands", "beyond_bands", "unknown", "passed"})
    bands_raw = u_raw["bands"]
    if not isinstance(bands_raw, list) or not bands_raw:
        raise PolicyError("urgency.bands must be a non-empty list")
    bands = []
    for i, b in enumerate(bands_raw):
        if not isinstance(b, dict) or set(b) != {"within_days", "score"}:
            raise PolicyError("urgency.bands[{}]: needs exactly 'within_days' and 'score'".format(i))
        days = b["within_days"]
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            raise PolicyError("urgency.bands[{}].within_days: must be a whole number >= 0".format(i))
        bands.append((days, _unit(b["score"], "urgency.bands[{}].score".format(i))))
    if [d for d, _ in bands] != sorted({d for d, _ in bands}):
        raise PolicyError("urgency.bands: within_days must be strictly increasing")
    if any(bands[i][1] < bands[i + 1][1] for i in range(len(bands) - 1)):
        raise PolicyError("urgency.bands: scores must not rise as the deadline gets further away")
    beyond = _unit(u_raw["beyond_bands"], "urgency.beyond_bands")
    if beyond > bands[-1][1]:
        raise PolicyError("urgency.beyond_bands: must not exceed the last band's score")

    e_raw = _section(raw, "evidence", set(STATUSES))
    evidence = {k: _unit(e_raw[k], "evidence." + k) for k in STATUSES}

    t_raw = _section(raw, "tiers", {"urgent_within_days", "low_value_below"})
    urgent = t_raw["urgent_within_days"]
    if isinstance(urgent, bool) or not isinstance(urgent, int) or urgent < 0:
        raise PolicyError("tiers.urgent_within_days: must be a whole number >= 0")
    low = _number(t_raw["low_value_below"], "tiers.low_value_below", 0)

    canonical = json.dumps(raw, sort_keys=True, default=str)       # comments / whitespace do not change it
    return Policy(weights, full, tuple(bands), beyond, _unit(u_raw["unknown"], "urgency.unknown"),
                  _unit(u_raw["passed"], "urgency.passed"), evidence, urgent, low,
                  hashlib.sha256(canonical.encode("utf-8")).hexdigest())


def load_policy(path: Optional[Path] = None) -> Policy:
    path = path or POLICY_FILE
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise PolicyError("{}: invalid YAML ({})".format(path.name, exc))
    return parse_policy(raw)


def get_policy() -> Policy:
    """The packaged policy, re-read each call (it is small), so an edit shows up without a restart."""
    return load_policy()
