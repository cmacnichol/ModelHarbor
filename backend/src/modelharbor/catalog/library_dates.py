"""When a model was added to the library and when it was last updated (issue 421).

Both belong to the alias, not to one revision: an update makes a new artifact under the same
alias, so every artifact of an alias reports the same two dates. Read from what the catalog
already holds (`Artifact.created`, `RevisionEvent`); nothing is asked of a source.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Artifact, RevisionEvent


class LibraryDates(NamedTuple):
    added: dt.datetime
    updated: dt.datetime | None  # None: it was updated, but the catalog cannot say when


def of_aliases(session: Session, aliases: Iterable[str]) -> dict[str, LibraryDates]:
    """The dates of each alias in `aliases` that has a current artifact.

    Added is the first artifact the alias had, so a later revision, or a removal and a
    restore, keeps it. Last updated is when the alias moved to its current revision; with
    one artifact it never moved, and that is the date added. Revision events are recorded
    since issue 222: without a dated one, the current artifact's own date stands in only
    when it is the alias's newest, as the artifact an update made is. An older one is current
    again, or newer ones were only recorded beside it, and the two cannot be told apart.
    """
    wanted = select(Artifact.id).where(Artifact.alias.in_(set(aliases)))
    rows: dict[str, list] = {}
    for row in session.execute(select(
            Artifact.id, Artifact.alias, Artifact.created, Artifact.superseded_by_id
    ).where(Artifact.id.in_(wanted))):
        rows.setdefault(row.alias, []).append(row)
    # The last event of each artifact: the latest time it became current.
    became = {e.artifact_id: e.became_current for e in session.execute(
        select(RevisionEvent.artifact_id, RevisionEvent.became_current)
        .where(RevisionEvent.artifact_id.in_(wanted))
        .order_by(RevisionEvent.id))}
    out: dict[str, LibraryDates] = {}
    for alias, had in rows.items():
        current = next((r for r in had if r.superseded_by_id is None), None)
        if current is None:
            continue
        added = min(r.created for r in had)
        if len(had) == 1:
            updated = added
        else:
            updated = became.get(current.id)
            if updated is None and current.created == max(r.created for r in had):
                updated = current.created
        out[alias] = LibraryDates(added, updated)
    return out
