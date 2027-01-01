"""The context length recorded with an artifact, for the front door's inventory
(docs/host-agent.md, "Context length").

It is what the artifact's own files at the source state, read once at the lock's commit: the
start of the GGUF file, or the build's `config.json`. The Hub's GGUF metadata is not used: it
is for a repository, not for one of its files. A local artifact has no source, so it never
gets one: no agent reads the length from a tier. `Artifact.context_length` is empty until a
read succeeded, and 0 once one did and the files state no length.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from modelharbor.agent import gguf
from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, ArtifactFile
from modelharbor.sources import gguf_roles
from modelharbor.sources.base import (
    Source,
    SourceError,
    SourceGated,
    SourceRateLimited,
    no_waiting,
)
from modelharbor.sources.variants import build_folder

log = logging.getLogger("modelharbor.context_length")

NONE = 0                     # read, and the files state no length
PER_PASS = 10                # artifacts read on one worker pass
RETRY_S = 6 * 3600.0         # after a read that failed
READ_BYTES = 256 * 2**10     # of a GGUF file; its key is in the first 4 KB
CONFIG_BYTES = 8 * 2**20     # a longer config.json is not read
MAX = 2**31 - 1              # a larger number is a stand-in for "no limit", and fits no column

# Their `max_position_embeddings` counts two positions no token can use (8194 for 8192).
_RESERVED = {"roberta", "xlm-roberta", "xlm-roberta-xl", "camembert"}


def of_config(config: Any) -> int | None:
    """The length a `config.json` states for its text model, or None. Only the text model's
    own keys count: the vision, drafter and rope sections name other lengths."""
    if not isinstance(config, dict):
        return None
    text = config.get("text_config")
    for part in (text, config) if isinstance(text, dict) else (config,):
        if part.get("model_type") in _RESERVED:
            return None
        for key in ("max_position_embeddings", "model_max_length"):
            if (length := _valid(part.get(key))) is not None:
                return length
    return None


def _valid(value: Any) -> int | None:
    return value if type(value) is int and 0 < value <= MAX else None


def _file(art: Artifact) -> ArtifactFile | None:
    """The file of the lock that states the length, if there is one."""
    if models := gguf_roles.assign((f.path for f in art.files), repo=art.repo).candidates:
        # Of several models the first: such an artifact is not offered (catalog/serving.py).
        return next(f for f in art.files if f.path == models[0][0])
    folder = build_folder(f.path for f in art.files)
    path = f"{folder}/config.json" if folder else "config.json"
    return next((f for f in art.files if f.path == path), None)


def _is_gguf(f: ArtifactFile) -> bool:
    return f.path.lower().endswith(".gguf")


def _same(f: ArtifactFile, data: bytes, art: Artifact) -> bool:
    """Whether `data`, read at the latest commit the update check saw, is the locked file's.
    A config is hashed here; of a GGUF file only the start was read, so the check's own
    comparison of its sha256 counts."""
    if _is_gguf(f):
        return bool(f.sha256) and art.update_state in ("current", "available", "held",
                                                       "retired") \
            and f.path not in (art.update_files or ())
    if f.sha256:
        return hashlib.sha256(data).hexdigest() == f.sha256.lower()
    blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
    return bool(f.blob_id) and blob == f.blob_id.lower()


def read(source: Source, art: Artifact) -> int | None:
    """The length the artifact's files state, NONE when they state none, or None when they
    could not be read. A commit gone from the source is read at its latest one, if the file
    there is the locked one. Writes nothing; raises SourceError."""
    f = _file(art)
    if f is None:
        return NONE
    limit = READ_BYTES if _is_gguf(f) else CONFIG_BYTES
    data = source.file_start(art.repo, art.revision, f.path, limit)
    if data is None and art.update_revision not in (None, art.revision):
        data = source.file_start(art.repo, art.update_revision, f.path, limit)
        if data is not None and not _same(f, data, art):
            data = None
    if data is None:
        return None
    if _is_gguf(f):
        return _valid(gguf.context_length(data)) or NONE
    try:
        return of_config(json.loads(data)) or NONE
    except ValueError:
        return NONE


def fill(session: Session, source: Source, later: dict[int, float],
         limit: int = PER_PASS) -> int:
    """Read and record the length of at most `limit` artifacts without one: the current ones
    with a source and a commit (`updates.checkable`). `later` keeps when a failed one is
    tried again (monotonic). No transaction is open during a read, and an artifact whose lock
    changed meanwhile gets nothing. Commits after each; returns how many were recorded. A
    rate limit is raised at once, and a source that does not answer ends the pass."""
    if getattr(source, "file_start", None) is None:
        return 0
    now = time.monotonic()
    ids = [i for i in session.scalars(select(Artifact.id).where(
        Artifact.context_length.is_(None), Artifact.superseded_by_id.is_(None),
        Artifact.removed_at.is_(None), Artifact.revision.is_not(None),
        Artifact.source != "local").order_by(Artifact.id)) if later.get(i, now) <= now]
    done = asked = 0
    for id_ in ids:
        if asked >= limit:
            break
        art = _load(session, id_)
        if art is None or not art.files or not updates.checkable(art):
            continue
        lock = updates._lock_of(art)
        session.commit()   # ends the read; the objects stay loaded
        asked += 1
        try:
            with no_waiting():
                length = read(source, art)
        except SourceRateLimited:
            raise
        except SourceError as e:
            log.info("the context length of %s was not read: %s", art.label, e)
            later[id_] = now + RETRY_S
            if not isinstance(e, SourceGated):
                break
            continue
        if length is None:
            log.info("the context length of %s was not read: its commit is gone from the "
                     "source", art.label)
            later[id_] = now + RETRY_S
            continue
        art = _load(session, id_)
        if art is not None and updates._lock_of(art) == lock:
            session.execute(update(Artifact).where(
                Artifact.id == id_, Artifact.revision == art.revision,
                Artifact.repo == art.repo).values(context_length=length))
            done += 1
        session.commit()
        later.pop(id_, None)
    return done


def _load(session: Session, id_: int) -> Artifact | None:
    return session.scalars(select(Artifact).where(Artifact.id == id_).options(
        selectinload(Artifact.files), selectinload(Artifact.copies))
        .execution_options(populate_existing=True)).first()
