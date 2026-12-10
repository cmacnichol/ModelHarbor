"""Database engine and session helpers."""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def init_db(url: str) -> Engine:
    global _engine, _SessionLocal
    from modelharbor.catalog import models  # noqa: F401  (register tables)

    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    _engine = create_engine(url, connect_args=connect_args)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    Base.metadata.create_all(_engine)
    return _engine


def new_session() -> Session:
    """A session for code outside a request; use it as a context manager."""
    if _SessionLocal is None:
        raise RuntimeError("init_db() has not been called")
    return _SessionLocal()


def get_session() -> Iterator[Session]:
    with new_session() as session:
        yield session
