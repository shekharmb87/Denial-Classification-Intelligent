from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Optional

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from denial_agent import config
from denial_agent.db.models import Base

_engine: Optional[Engine] = None
_factory: Optional[sessionmaker] = None


def make_engine(url: str) -> Engine:
    engine = create_engine(url, future=True)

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
