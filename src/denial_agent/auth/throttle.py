"""Sign-in throttling: after MAX_FAILURES wrong passwords in a row, a known username is locked for LOCKOUT_MINUTES.

The lock expires on its own (a permanent lock would let anyone lock an admin out by guessing). Unknown usernames are not
tracked: guessing them gains an attacker nothing, and tracking them would let anyone fill the table. Every failure and every
lock-out is written to the audit log. The counters live in the database, so opening a new browser tab does not reset them.
"""
from __future__ import annotations

import datetime as dt
from typing import Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from denial_agent.db import repository
from denial_agent.db.models import LoginThrottle, User, utcnow

MAX_FAILURES = 5
LOCKOUT_MINUTES = 15


def _row(session: Session, username: str) -> Optional[LoginThrottle]:
    return session.get(LoginThrottle, username)


def current_failures(session: Session, username: str, now: Optional[dt.datetime] = None) -> int:
    """Failures that still count: zero once the lock window since the last failure has passed."""
    row = _row(session, username)
    if row is None or row.last_failure_at is None:
        return 0
    if (now or utcnow()) - row.last_failure_at >= dt.timedelta(minutes=LOCKOUT_MINUTES):
        return 0
    return row.failures


def is_locked(session: Session, username: str, now: Optional[dt.datetime] = None) -> bool:
    return current_failures(session, username, now) >= MAX_FAILURES


def minutes_left(session: Session, username: str, now: Optional[dt.datetime] = None) -> int:
    row = _row(session, username)
    if row is None or row.last_failure_at is None or not is_locked(session, username, now):
        return 0
    remaining = dt.timedelta(minutes=LOCKOUT_MINUTES) - ((now or utcnow()) - row.last_failure_at)
    return max(1, int(remaining.total_seconds() // 60) + 1)


def seed(session: Session, credentials: Dict) -> Dict[str, int]:
    """Copy each known user's live failure count into the credentials dict the sign-in form checks, and return the counts.
    The form refuses a locked user even when the password is right."""
    counts = {}
    for username, entry in credentials["usernames"].items():
        counts[username] = current_failures(session, username)
        entry["failed_login_attempts"] = counts[username]
    return counts


def record(session: Session, credentials: Dict, before: Dict[str, int]) -> List[str]:
    """After a sign-in attempt, store any change the form made to the counts and audit it. Returns the usernames that were
    locked by this attempt."""
    newly_locked = []
    for username, entry in credentials["usernames"].items():
        after = int(entry.get("failed_login_attempts", 0) or 0)
        was = before.get(username, 0)
        if after == was:
            continue
        row = _row(session, username)
        if after == 0:                                   # a good sign-in resets the count
            if row is not None:
                row.failures, row.last_failure_at = 0, None
            continue
        if row is None:
            row = LoginThrottle(username=username)
            session.add(row)
        row.failures, row.last_failure_at = after, utcnow()
        repository.audit(session, username, "login_failed", "wrong password ({} of {})".format(after, MAX_FAILURES))
        if after >= MAX_FAILURES:
            repository.audit(session, username, "login_locked", "locked for {} minutes".format(LOCKOUT_MINUTES))
            newly_locked.append(username)
    return newly_locked


def clear(session: Session, username: str, actor: str) -> bool:
    """Lift a lock early (admin). Returns whether there was anything to clear."""
    row = _row(session, username.strip().lower())
    if row is None or row.failures == 0:
        return False
    row.failures, row.last_failure_at = 0, None
    repository.audit(session, actor, "login_unlocked", row.username)
    return True


def locked_users(session: Session) -> List[str]:
    return [u for (u,) in session.execute(select(User.username).order_by(User.username)) if is_locked(session, u)]
