"""Read the audit log: filter, search, count and export. Writing is `repository.audit`; nothing here can change an entry
(and a database trigger blocks UPDATE and DELETE on the table)."""
from __future__ import annotations

import datetime as dt
from typing import Iterable, List, Optional, Tuple

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from denial_agent.db.models import AuditLog

COLUMNS = ["id", "when (UTC)", "user", "action", "detail"]


def _filtered(stmt, users: Optional[Iterable[str]], actions: Optional[Iterable[str]], since: Optional[dt.date],
              until: Optional[dt.date], text: str):
    if users:
        stmt = stmt.where(AuditLog.username.in_(list(users)))
    if actions:
        stmt = stmt.where(AuditLog.action.in_(list(actions)))
    if since:
        stmt = stmt.where(AuditLog.at >= dt.datetime.combine(since, dt.time.min))
    if until:
        stmt = stmt.where(AuditLog.at < dt.datetime.combine(until + dt.timedelta(days=1), dt.time.min))
    text = (text or "").strip().lower()
    if text:
        like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        stmt = stmt.where(func.lower(AuditLog.detail).like(like, escape="\\") | func.lower(AuditLog.action).like(like, escape="\\"))
    return stmt


def query(session: Session, users: Optional[Iterable[str]] = None, actions: Optional[Iterable[str]] = None,
          since: Optional[dt.date] = None, until: Optional[dt.date] = None, text: str = "",
          limit: int = 500) -> Tuple[pd.DataFrame, int]:
    """Newest first. Returns (rows up to `limit`, total number of matching entries)."""
    total = session.scalar(_filtered(select(func.count()).select_from(AuditLog), users, actions, since, until, text)) or 0
    stmt = _filtered(select(AuditLog), users, actions, since, until, text).order_by(AuditLog.id.desc()).limit(max(1, limit))
    rows = [{"id": e.id, "when (UTC)": e.at.strftime("%Y-%m-%d %H:%M:%S"), "user": e.username, "action": e.action,
             "detail": e.detail or ""} for e in session.scalars(stmt)]
    return pd.DataFrame(rows, columns=COLUMNS), int(total)


def distinct_users(session: Session) -> List[str]:
    return list(session.scalars(select(AuditLog.username).distinct().order_by(AuditLog.username)))


def distinct_actions(session: Session) -> List[str]:
    return list(session.scalars(select(AuditLog.action).distinct().order_by(AuditLog.action)))
