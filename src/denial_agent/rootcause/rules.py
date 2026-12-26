"""Load and strictly validate the root-cause rule files and the action catalog.

A rule file never needs code changes: it names the denial group / CARCs it applies to, then lists
hypotheses with the claim-data checks that support or conflict with each. Anything malformed raises
RuleConfigError with the file and rule named, so a typo can't silently disable a rule.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from denial_agent.rootcause.context import FIELD_SPECS

PACKAGE_DIR = Path(__file__).resolve().parent
RULES_DIR = PACKAGE_DIR / "rules"
ACTIONS_FILE = PACKAGE_DIR / "actions.yaml"

OPS_NO_VALUE = {"present", "absent", "true", "false"}
OPS_WITH_VALUE = {"eq", "ne", "in", "gt", "gte", "lt", "lte", "contains"}
OPS = OPS_NO_VALUE | OPS_WITH_VALUE
NUMERIC_OPS = {"gt", "gte", "lt", "lte"}
ACTION_KINDS = {"gather", "verify", "correct", "appeal", "resubmit", "escalate", "route", "map", "none"}
DRAFT_ONLY_KINDS = {"appeal", "resubmit"}       # these can never be executed by the tool: a person decides
_ID = re.compile(r"^[A-Z][A-Z0-9_\-]*$")

# Reserved action ids the engine uses itself.
SYSTEM_ACTIONS = ("NON_DENIAL_ADJUSTMENT", "MAP_CODE", "GATHER_MISSING_INFO", "VERIFY_WITH_PAYER",
                  "ADD_RARC_RULE")


class RuleConfigError(ValueError):
    """A rule or action file is malformed."""


@dataclass(frozen=True)
class Check:
    key: str
    op: str
    value: Any = None
    label: str = ""
    any_of: Tuple["Check", ...] = ()        # when set, this is an OR group (key/op unused)

    @property
    def keys(self) -> List[str]:
        return [k for c in self.any_of for k in c.keys] if self.any_of else [self.key]


@dataclass(frozen=True)
class ContextItem:
    key: str
    label: str


@dataclass
class Hypothesis:
    id: str
    statement: str
    requires: List[str] = field(default_factory=list)
    supports: List[Check] = field(default_factory=list)
    conflicts: List[Check] = field(default_factory=list)
    context: List[ContextItem] = field(default_factory=list)
    not_in_file: List[str] = field(default_factory=list)
    insufficient_reason: str = ""
    actions: List[str] = field(default_factory=list)
    actions_insufficient: List[str] = field(default_factory=lambda: ["GATHER_MISSING_INFO"])
    actions_contradicted: List[str] = field(default_factory=lambda: ["VERIFY_WITH_PAYER"])


@dataclass
class Rule:
    id: str
    title: str
    category_groups: List[str]
    carcs: List[str]
    exclude_carcs: List[str]
    fallback: bool
    hypotheses: List[Hypothesis]
    source_file: str = ""

    def applies(self, category_group: str, carc: str) -> bool:
        if self.fallback:
            return False
        if self.exclude_carcs and carc in self.exclude_carcs:
            return False
        if self.carcs and carc not in self.carcs:
            return False
        if self.category_groups and category_group not in self.category_groups:
            return False
        return True


@dataclass(frozen=True)
class ActionDef:
    id: str
    label: str
    detail: str
    owner: str
    kind: str
    draft_only: bool


@dataclass
class RuleSet:
    rules: List[Rule]
    actions: Dict[str, ActionDef]
    fingerprint: str

    def matching(self, category_group: str, carc: str) -> List[Rule]:
        return [r for r in self.rules if r.applies(category_group, carc)]

    @property
    def fallback(self) -> Optional[Rule]:
        return next((r for r in self.rules if r.fallback), None)

    @property
    def hypothesis_ids(self) -> List[str]:
        return [h.id for r in self.rules for h in r.hypotheses]


# ---- loading -----------------------------------------------------------------------------------
def _read_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RuleConfigError("{}: invalid YAML ({})".format(path.name, exc))


def _strs(value: Any, where: str, allow_empty: bool = True) -> List[str]:
    if value is None:
        value = []
    if not isinstance(value, list) or not all(isinstance(v, (str, int)) and str(v).strip() for v in value):
        raise RuleConfigError("{}: expected a list of non-empty values".format(where))
    out = [str(v).strip() for v in value]
    if not allow_empty and not out:
        raise RuleConfigError("{}: must not be empty".format(where))
    return out


def _check(raw: Any, where: str) -> Check:
    if not isinstance(raw, dict):
        raise RuleConfigError("{}: a check must be a mapping".format(where))
    if "any" in raw:
        extra = set(raw) - {"any", "label"}
        if extra:
            raise RuleConfigError("{}: unexpected key(s) {} in an 'any' group".format(where, sorted(extra)))
        label = str(raw.get("label") or "").strip()
        if not label:
            raise RuleConfigError("{}: an 'any' group needs a label".format(where))
        items = raw["any"]
        if not isinstance(items, list) or len(items) < 2:
            raise RuleConfigError("{}: 'any' needs a list of at least two checks".format(where))
        return Check("", "any", None, label, tuple(_check(i, where + " > any") for i in items))

    extra = set(raw) - {"key", "op", "value", "label"}
    if extra:
        raise RuleConfigError("{}: unexpected key(s) {}".format(where, sorted(extra)))
    key, op = raw.get("key"), raw.get("op")
    if key not in FIELD_SPECS:
        raise RuleConfigError("{}: unknown field '{}'. Known: {}".format(where, key, ", ".join(sorted(FIELD_SPECS))))
    if op not in OPS:
        raise RuleConfigError("{}: unknown op '{}'. Known: {}".format(where, op, ", ".join(sorted(OPS))))
    kind = FIELD_SPECS[key][1]
    if op in OPS_NO_VALUE and "value" in raw:
        raise RuleConfigError("{}: op '{}' takes no value".format(where, op))
    if op in OPS_WITH_VALUE and "value" not in raw:
        raise RuleConfigError("{}: op '{}' needs a value".format(where, op))
    if op in ("true", "false") and kind != "bool":
        raise RuleConfigError("{}: op '{}' needs a boolean field, '{}' is {}".format(where, op, key, kind))
    if op in NUMERIC_OPS and kind != "number":
        raise RuleConfigError("{}: op '{}' needs a numeric field, '{}' is {}".format(where, op, key, kind))
    if op == "in" and not isinstance(raw["value"], list):
        raise RuleConfigError("{}: op 'in' needs a list".format(where))
    if op == "contains" and kind not in ("list", "text"):
        raise RuleConfigError("{}: op 'contains' needs a list or text field".format(where))
    return Check(key, op, raw.get("value"), str(raw.get("label") or "").strip())


def _hypothesis(raw: Any, where: str) -> Hypothesis:
    if not isinstance(raw, dict):
        raise RuleConfigError("{}: a hypothesis must be a mapping".format(where))
    allowed = {"id", "statement", "requires", "supports", "conflicts", "context", "not_in_file", "insufficient_reason",
               "actions", "actions_insufficient", "actions_contradicted"}
    extra = set(raw) - allowed
    if extra:
        raise RuleConfigError("{}: unexpected key(s) {}".format(where, sorted(extra)))
    hid = str(raw.get("id") or "")
    if not _ID.match(hid):
        raise RuleConfigError("{}: id '{}' must be UPPER-CASE letters, digits, '-' or '_'".format(where, hid))
    where = "{} / {}".format(where, hid)
    statement = str(raw.get("statement") or "").strip()
    if not statement:
        raise RuleConfigError("{}: statement is required".format(where))
    requires = _strs(raw.get("requires"), where + " requires")
    for k in requires:
        if k not in FIELD_SPECS:
            raise RuleConfigError("{}: requires unknown field '{}'".format(where, k))
    ctx_items = []
    for item in raw.get("context") or []:
        if not isinstance(item, dict) or set(item) - {"key", "label"} or item.get("key") not in FIELD_SPECS:
            raise RuleConfigError("{}: bad context entry {!r}".format(where, item))
        ctx_items.append(ContextItem(item["key"], str(item.get("label") or FIELD_SPECS[item["key"]][0])))
    for text in [statement] + _strs(raw.get("not_in_file"), where + " not_in_file"):
        if text.count("(") != text.count(")"):
            raise RuleConfigError("{}: unbalanced parentheses in {!r}. If this text contains a comma inside a [...] list, "
                                  "put the whole item in quotes.".format(where, text))
    hyp = Hypothesis(
        id=hid, statement=statement, requires=requires,
        supports=[_check(c, where + " supports") for c in raw.get("supports") or []],
        conflicts=[_check(c, where + " conflicts") for c in raw.get("conflicts") or []],
        context=ctx_items, not_in_file=_strs(raw.get("not_in_file"), where + " not_in_file"),
        insufficient_reason=str(raw.get("insufficient_reason") or "").strip(),
        actions=_strs(raw.get("actions"), where + " actions"))
    if "actions_insufficient" in raw:
        hyp.actions_insufficient = _strs(raw["actions_insufficient"], where + " actions_insufficient")
    if "actions_contradicted" in raw:
        hyp.actions_contradicted = _strs(raw["actions_contradicted"], where + " actions_contradicted")
    return hyp


def load_actions(path: Path = ACTIONS_FILE) -> Dict[str, ActionDef]:
    data = _read_yaml(path)
    if not isinstance(data, dict) or not isinstance(data.get("actions"), list):
        raise RuleConfigError("{}: expected a top-level 'actions' list".format(path.name))
    out: Dict[str, ActionDef] = {}
    for raw in data["actions"]:
        if not isinstance(raw, dict) or set(raw) - {"id", "label", "detail", "owner", "kind", "draft_only"}:
            raise RuleConfigError("{}: bad action entry {!r}".format(path.name, raw))
        aid = str(raw.get("id") or "")
        if not _ID.match(aid):
            raise RuleConfigError("{}: bad action id '{}'".format(path.name, aid))
        if aid in out:
            raise RuleConfigError("{}: duplicate action id '{}'".format(path.name, aid))
        for req in ("label", "detail", "owner", "kind"):
            if not str(raw.get(req) or "").strip():
                raise RuleConfigError("{}: action {} needs '{}'".format(path.name, aid, req))
        kind = raw["kind"]
        if kind not in ACTION_KINDS:
            raise RuleConfigError("{}: action {} has unknown kind '{}'".format(path.name, aid, kind))
        draft_only = bool(raw.get("draft_only", False))
        if kind in DRAFT_ONLY_KINDS and not draft_only:
            raise RuleConfigError("{}: action {} is an {} step, so it must be draft_only: true (a person must "
                                  "review and submit it)".format(path.name, aid, kind))
        out[aid] = ActionDef(aid, str(raw["label"]).strip(), str(raw["detail"]).strip(), str(raw["owner"]).strip(),
                             kind, draft_only)
    missing = [a for a in SYSTEM_ACTIONS if a not in out]
    if missing:
        raise RuleConfigError("{}: required system action(s) missing: {}".format(path.name, ", ".join(missing)))
    return out


def load_rules(rules_dir: Path = RULES_DIR, actions_file: Path = ACTIONS_FILE) -> RuleSet:
    actions = load_actions(actions_file)
    files = sorted(rules_dir.glob("*.yaml"))
    if not files:
        raise RuleConfigError("No rule files found in {}".format(rules_dir))
    rules: List[Rule] = []
    seen_rules: Dict[str, str] = {}
    seen_hyp: Dict[str, str] = {}
    digest = hashlib.sha256()
    digest.update(actions_file.read_bytes())
    for path in files:
        digest.update(path.read_bytes())
        data = _read_yaml(path)
        if not isinstance(data, dict):
            raise RuleConfigError("{}: top level must be a mapping".format(path.name))
        extra = set(data) - {"rule_id", "title", "applies_to", "fallback", "hypotheses"}
        if extra:
            raise RuleConfigError("{}: unexpected key(s) {}".format(path.name, sorted(extra)))
        rid = str(data.get("rule_id") or "")
        if not _ID.match(rid):
            raise RuleConfigError("{}: rule_id '{}' must be UPPER-CASE letters, digits, '-' or '_'".format(path.name, rid))
        if rid in seen_rules:
            raise RuleConfigError("{}: rule_id '{}' already used in {}".format(path.name, rid, seen_rules[rid]))
        seen_rules[rid] = path.name
        fallback = bool(data.get("fallback", False))
        applies = data.get("applies_to") or {}
        if not isinstance(applies, dict) or set(applies) - {"category_group", "carc", "exclude_carc"}:
            raise RuleConfigError("{} ({}): applies_to may only contain category_group, carc, exclude_carc".format(path.name, rid))
        groups = _strs(applies.get("category_group"), "{} applies_to.category_group".format(rid))
        carcs = _strs(applies.get("carc"), "{} applies_to.carc".format(rid))
        excl = _strs(applies.get("exclude_carc"), "{} applies_to.exclude_carc".format(rid))
        if fallback and (groups or carcs or excl):
            raise RuleConfigError("{} ({}): a fallback rule cannot have applies_to".format(path.name, rid))
        if not fallback and not (groups or carcs):
            raise RuleConfigError("{} ({}): applies_to needs a category_group or carc list (a rule with neither "
                                  "would match everything)".format(path.name, rid))
        raw_hyps = data.get("hypotheses")
        if not isinstance(raw_hyps, list) or not raw_hyps:
            raise RuleConfigError("{} ({}): needs at least one hypothesis".format(path.name, rid))
        hyps = []
        for raw in raw_hyps:
            h = _hypothesis(raw, "{} ({})".format(path.name, rid))
            if h.id in seen_hyp:
                raise RuleConfigError("{}: hypothesis id '{}' already used in {}".format(path.name, h.id, seen_hyp[h.id]))
            seen_hyp[h.id] = path.name
            for aid in h.actions + h.actions_insufficient + h.actions_contradicted:
                if aid not in actions:
                    raise RuleConfigError("{} ({} / {}): unknown action '{}'".format(path.name, rid, h.id, aid))
            hyps.append(h)
        rules.append(Rule(rid, str(data.get("title") or rid), groups, carcs, excl, fallback, hyps, path.name))
    if sum(r.fallback for r in rules) > 1:
        raise RuleConfigError("Only one fallback rule is allowed")
    return RuleSet(rules, actions, digest.hexdigest())


_cached: Optional[RuleSet] = None


def _current_fingerprint() -> str:
    digest = hashlib.sha256()
    digest.update(ACTIONS_FILE.read_bytes())
    for path in sorted(RULES_DIR.glob("*.yaml")):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def get_ruleset(reload: bool = False) -> RuleSet:
    """The packaged rule set. Reloaded automatically if a rule or action file changed on disk."""
    global _cached
    if _cached is None or reload or _cached.fingerprint != _current_fingerprint():
        _cached = load_rules()
    return _cached
