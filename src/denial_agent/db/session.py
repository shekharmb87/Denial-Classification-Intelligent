from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Optional

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from denial_agent import config
from denial_agent.db.models import Base

_engine: Optional[Engine] = None
_factory: Optional[sessionmaker] = None


APPEND_ONLY_TABLES = ("audit_log", "review_decision")


def _protect_append_only(engine: Engine) -> None:
    """SQLite triggers that make the audit log and the review decisions append-only. This stops any code path in the app
    (or a mistake in a script) from editing or deleting history; it does not stop someone who can edit the database file."""
    if engine.dialect.name != "sqlite":
        return
    with engine.begin() as conn:
        for table in APPEND_ONLY_TABLES:
            for verb in ("UPDATE", "DELETE"):
                conn.exec_driver_sql(
                    "CREATE TRIGGER IF NOT EXISTS {t}_no_{v} BEFORE {V} ON {t} "
                    "BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END".format(t=table, v=verb.lower(), V=verb))


def make_engine(url: str) -> Engine:
    engine = create_engine(url, future=True, connect_args={"timeout": 15})     # wait for a busy writer instead of failing at once

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return engine


def init_db(url: Optional[str] = None) -> Engine:
    """Create the engine (once) and any missing tables. Pass a url in tests."""
    global _engine, _factory
    if url is not None or _engine is None:
        _engine = make_engine(url or config.db_url())
        _factory = sessionmaker(_engine, expire_on_commit=False, future=True)
        Base.metadata.create_all(_engine)
        _protect_append_only(_engine)
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    init_db()
    assert _factory is not None
    session = _factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
