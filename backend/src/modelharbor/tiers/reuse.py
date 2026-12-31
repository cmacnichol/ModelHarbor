"""Which files of an update are the same as in the older revision it replaces in place, so
that they need not be transferred again (docs/tiering.md, "Applying an update").

Read from the locks alone: no file is looked at here. The agent hashes each file where it is
before it keeps it (agent/transfer.keep_unchanged).
"""

from __future__ import annotations

from collections.abc import Iterable

from modelharbor.catalog.models import Artifact, ArtifactFile, Copy, CopyState


def unchanged_files(artifact: Artifact, older: Iterable[Copy]) -> dict[str, str]:
    """The lock paths of `artifact` whose file one of the copies `older` has unchanged, and
    the sha256 that file must have there. `older`: the copies on one tier of the older
    revisions it replaces in place (jobs.replaced_copies). Only a verified one in the same
    folder counts. Unchanged: the same path and size and the same sha256, or, for a file the
    source gives no sha256 for, the same blob id and a sha256 the older lock knows."""
    from modelharbor.tiers.dispatch import folder_of

    had: dict[str, list[ArtifactFile]] = {}
    for row in older:
        if row.state == CopyState.verified and folder_of(row) == artifact.library_folder:
            lacking = row.lacking   # in its lock, and not on the tier yet (issue 455)
            for f in row.artifact.files:
                if f.path not in lacking:
                    had.setdefault(f.path, []).append(f)
    if not had:
        return {}
    out: dict[str, str] = {}
    for f in artifact.files:
        for o in had.get(f.path, ()):
            if not o.sha256 or o.size != f.size:
                continue
            same = (o.sha256.lower() == f.sha256.lower() if f.sha256
                    else bool(f.blob_id) and o.blob_id == f.blob_id)
            if same:
                out[f.path] = o.sha256.lower()
                break
    return out


def unchanged_bytes(artifact: Artifact, older: Iterable[Copy]) -> int:
    """The size of `unchanged_files`: what a copy or download there needs no room for."""
    keeps = unchanged_files(artifact, older)
    return sum(f.size or 0 for f in artifact.files if f.path in keeps) if keeps else 0
