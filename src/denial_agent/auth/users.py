"""User accounts: bcrypt hashing, roles, and the credentials dict for streamlit-authenticator."""
from __future__ import annotations

import re
from typing import Dict, List, Optional

import bcrypt
from sqlalchemy import select
from sqlalchemy.orm import Session

from denial_agent import config
from denial_agent.db import repository
from denial_agent.db.models import LoginThrottle, User

MIN_PASSWORD_LEN = 10
MAX_PASSWORD_BYTES = 72  # bcrypt limit
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")

# What each role may do. Pages and services check these, not raw role names.
PERMISSIONS: Dict[str, frozenset] = {
    "analyst": frozenset({"view", "upload", "classify", "analyze"}),
    "reviewer": frozenset({"view", "review"}),
    "admin": frozenset({"view", "upload", "classify", "analyze", "review", "admin"}),
}


def can(role: Optional[str], permission: str) -> bool:
    return permission in PERMISSIONS.get(role or "", frozenset())


def hash_password(password: str) -> str:
    check_password_policy(password)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8")[:MAX_PASSWORD_BYTES], password_hash.encode("ascii"))
    except ValueError:
        return False


def check_password_policy(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError("Password must be at least {} characters.".format(MIN_PASSWORD_LEN))
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError("Password must be at most {} bytes.".format(MAX_PASSWORD_BYTES))


def create_user(session: Session, username: str, display_name: str, password: str, role: str,
                actor: str = "system") -> User:
    username = username.strip().lower()
    if not _USERNAME_RE.match(username):
        raise ValueError("Username must be 3-32 characters: lowercase letters, digits, '.', '_' or '-'.")
    if role not in config.ROLES:
        raise ValueError("Role must be one of: {}.".format(", ".join(config.ROLES)))
    if not display_name.strip():
        raise ValueError("Display name is required.")
    if session.scalar(select(User).where(User.username == username)):
        raise ValueError("User '{}' already exists.".format(username))
    user = User(username=username, display_name=display_name.strip(), password_hash=hash_password(password),
                role=role, active=True)
    session.add(user)
    repository.audit(session, actor, "user_created", "{} ({})".format(username, role))
    return user


def set_password(session: Session, username: str, new_password: str, actor: str) -> None:
    user = _get(session, username)
    user.password_hash = hash_password(new_password)
    repository.audit(session, actor, "password_reset", username)
    row = session.get(LoginThrottle, user.username)         # a reset also lifts any lock-out
    if row is not None:
        row.failures, row.last_failure_at = 0, None


def set_active(session: Session, username: str, active: bool, actor: str) -> None:
    user = _get(session, username)
    if not active and user.role == "admin":
        remaining = session.scalars(select(User).where(User.role == "admin", User.active.is_(True),
                                                       User.username != user.username)).all()
        if not remaining:
            raise ValueError("Cannot deactivate the last active admin.")
    user.active = active
    repository.audit(session, actor, "user_activated" if active else "user_deactivated", username)


def list_users(session: Session) -> List[User]:
    return list(session.scalars(select(User).order_by(User.username)))


def has_any_user(session: Session) -> bool:
    return session.scalar(select(User.id).limit(1)) is not None


def credentials(session: Session) -> Dict:
    """Active users in the shape streamlit-authenticator expects (hashes only)."""
    return {"usernames": {
        u.username: {"name": u.display_name, "email": u.username + "@local.invalid",
                     "password": u.password_hash, "roles": [u.role]}
        for u in list_users(session) if u.active}}


def get_role(session: Session, username: str) -> Optional[str]:
    user = session.scalar(select(User).where(User.username == username, User.active.is_(True)))
    return user.role if user else None


def _get(session: Session, username: str) -> User:
    user = session.scalar(select(User).where(User.username == username.strip().lower()))
    if not user:
        raise ValueError("User '{}' not found.".format(username))
    return user
