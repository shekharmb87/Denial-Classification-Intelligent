"""The review state machine. Pure rules, no database: which action is allowed from which status, by whom, and what it needs.

    pending      --approve-->       approved       (reviewer; must confirm they reviewed the evidence)
    pending      --request_info-->  info_needed    (reviewer; comment required)
    pending      --reject-->        rejected       (reviewer; comment required)
    pending      --mark_done-->     done           (analyst; ONLY for steps that do not need review)
    info_needed  --resubmit-->      pending        (analyst; comment required: what was gathered)
    info_needed  --reject-->        rejected       (reviewer; comment required)
    approved     --mark_done-->     done           (analyst; comment required for steps that need review)
    approved     --revoke-->        pending        (reviewer; comment required)
    rejected     --reopen-->        pending        (reviewer; comment required)

"Done" means a person did the work outside this tool. The tool never sends, files or appeals anything.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import FrozenSet, List, Optional

from denial_agent.auth import users
from denial_agent.rootcause.rules import DRAFT_ONLY_KINDS

PENDING, APPROVED, REJECTED, INFO_NEEDED, DONE = "pending", "approved", "rejected", "info_needed", "done"
STATUSES = (PENDING, INFO_NEEDED, APPROVED, REJECTED, DONE)
STATUS_LABELS = {PENDING: "Pending", INFO_NEEDED: "More information needed", APPROVED: "Approved",
                 REJECTED: "Rejected", DONE: "Done"}


class WorkflowError(ValueError):
    """Base class for every refusal the workflow gives."""


class InvalidTransition(WorkflowError):
    """That action is not available from the step's current status."""


class NeedsReview(WorkflowError):
    """The step drafts an appeal or corrected claim, so a reviewer must approve it first."""


@dataclass(frozen=True)
class Transition:
    action: str
    sources: FrozenSet[str]
    target: str
    permission: str                 # review | analyze
    comment_required: bool
    label: str


_T = [
    Transition("approve", frozenset({PENDING}), APPROVED, "review", False, "Approve"),
    Transition("request_info", frozenset({PENDING}), INFO_NEEDED, "review", True, "Ask for more information"),
    Transition("reject", frozenset({PENDING, INFO_NEEDED}), REJECTED, "review", True, "Reject"),
    Transition("resubmit", frozenset({INFO_NEEDED}), PENDING, "analyze", True, "Send back for review"),
    Transition("mark_done", frozenset({PENDING, APPROVED}), DONE, "analyze", False, "Mark done (completed outside this tool)"),
    Transition("revoke", frozenset({APPROVED}), PENDING, "review", True, "Withdraw approval"),
    Transition("reopen", frozenset({REJECTED}), PENDING, "review", True, "Reopen for review"),
]
TRANSITIONS = {t.action: t for t in _T}


def requires_review(kind: str, draft_only: bool) -> bool:
    """Steps that draft an appeal or a corrected claim must be approved by a reviewer before they can be actioned."""
    return bool(draft_only) or kind in DRAFT_ONLY_KINDS


def resolve(status: str, action: str, needs_review: bool) -> Transition:
    t = TRANSITIONS.get(action)
    if t is None:
        raise InvalidTransition("Unknown action '{}'.".format(action))
    if status not in t.sources:
        raise InvalidTransition("'{}' is not possible for a step that is {}.".format(
            t.label.lower(), STATUS_LABELS.get(status, status).lower()))
    if action == "mark_done" and status == PENDING and needs_review:
        raise NeedsReview("This step drafts an appeal or a corrected claim. A reviewer must approve it before it can be marked done.")
    return t


def comment_required(t: Transition, needs_review: bool) -> bool:
    return t.comment_required or (t.action == "mark_done" and needs_review)


def available_actions(status: str, needs_review: bool, role: Optional[str]) -> List[Transition]:
    """The actions this role may take on a step in this status, in a sensible order."""
    out = []
    for t in _T:
        if status not in t.sources or not users.can(role, t.permission):
            continue
        if t.action == "mark_done" and status == PENDING and needs_review:
            continue
        out.append(t)
    return out
