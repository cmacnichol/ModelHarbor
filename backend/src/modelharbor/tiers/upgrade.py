"""One-time changes to a database written by an older version. No file is touched.

Run at every start; each change finds nothing to do once it has been made.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Copy, Tier
from modelharbor.tiers.paths import copy_folder, is_absolute, relative_under

log = logging.getLogger("modelharbor.upgrade")


def add_enum_values(engine: Engine) -> None:
    """PostgreSQL keeps an enum's values in its type: add the ones a newer version
    declares (the job state `cancelling`). SQLite stores enums as text and needs nothing."""
    if engine.dialect.name != "postgresql":
        return
    from sqlalchemy import Enum as SAEnum
    from sqlalchemy import text

    from modelharbor.db import Base

    seen: set[str] = set()
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            kind = column.type
            if not isinstance(kind, SAEnum) or not kind.name or kind.name in seen:
                continue
            seen.add(kind.name)
            with engine.begin() as conn:
                for value in kind.enums:
                    conn.execute(text(
                        f"ALTER TYPE {kind.name} ADD VALUE IF NOT EXISTS '{value}'"))


def marker_ids(session: Session) -> int:
    """Give every tier without one a random marker id (docs/host-agent.md, "Tier marker")."""
    n = 0
    for tier in session.scalars(select(Tier).where(Tier.marker_id.is_(None))):
        tier.marker_id = str(uuid.uuid4())
        n += 1
    return n


def copy_paths(session: Session) -> int:
    """Store each copy's folder relative to its tier root (step 1). The new value is computed
    from the artifact, as every writer did; the old one is kept only when it does not match,
    and the copy is then marked so no job runs on it. Returns the rows rewritten."""
    n = 0
    for row in session.scalars(select(Copy).where(Copy.path_mismatch.is_not(True))):
        path = row.path or ""
        if path and not is_absolute(path):
            continue  # already relative
        expected = copy_folder(row.artifact.repo)
        if not path:
            row.path = expected
            n += 1
            continue
        rel = relative_under(row.tier.root, path)
        if rel is not None and rel.lower() == expected.lower():
            row.path = expected if rel == expected else rel
            n += 1
        else:
            row.path_mismatch = True
            log.warning("the copy of %s on %s is recorded at %s, which is not %s under the "
                        "tier root: no job runs on it until the tier root is fixed or the "
                        "record removed", row.artifact.label, row.tier.name, path, expected)
    return n


def run(session: Session) -> None:
    marker_ids(session)
    copy_paths(session)
    session.commit()
