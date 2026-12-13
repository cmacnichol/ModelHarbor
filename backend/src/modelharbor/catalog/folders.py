"""Library folders that would be one folder on a case-insensitive volume (issue 120).

macOS (APFS) and Windows (NTFS) compare file names without case, and APFS also without
Unicode normalization: `hf/local/LOOSE-LOCAL` there is the folder `hf/local/loose-local`,
so two artifacts given those folders would mix their files. Every path that writes a new
registry entry asks `folder_clash` first and refuses the entry when it answers. Two
artifacts with exactly the same folder (variants or revisions of one repository) are the
layout working as meant, never a clash.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Artifact
from modelharbor.tiers.paths import copy_folder


def folder_key(folder: str) -> str:
    """What a case-insensitive volume compares: the name without case or normalization."""
    return unicodedata.normalize("NFC", folder).casefold()


def case_clash(folder: str, others: Iterable[str]) -> str | None:
    """The first of `others` that is `folder` on a case-insensitive volume without being
    exactly `folder`, or None. Pure: the caller lists the folders."""
    key = folder_key(folder)
    return next((o for o in others if o != folder and folder_key(o) == key), None)


def folder_clash(session: Session, folder: str) -> str | None:
    """Why a new registry entry may not live in `folder`: the message names the existing
    folder it differs from only in case, and its artifact. None when it may. Every artifact
    counts, superseded and removed ones too (a removed one keeps its alias and folder). The
    comparison is done here, in Python, so it is the same on SQLite and PostgreSQL."""
    owners: dict[str, str] = {}
    for alias, repo, stored, revision, superseded in session.execute(select(
            Artifact.alias, Artifact.repo, Artifact.folder, Artifact.revision,
            Artifact.superseded_by_id).order_by(Artifact.id)):
        if stored is None and repo is None:
            continue
        label = f"{alias}@{(revision or '?')[:8]}" if superseded is not None else alias
        owners.setdefault(stored or copy_folder(repo), label)
    hit = case_clash(folder, owners)
    if hit is None:
        return None
    return (f"the library folder {folder} differs only in case from {hit}, the folder of "
            f"{owners[hit]}: on a case-insensitive volume (macOS, Windows) the two are one "
            "folder and the artifacts' files would mix. Use another name, or the existing "
            "one as it is written")
