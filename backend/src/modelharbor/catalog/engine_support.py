"""Engine support: which engine types an artifact works with (issue 235; CONTEXT.md). Two
facts are stored, what the user set and the loads engines reported; the states follow from
them and the registry entry. A linked DFlash2 draft makes a model compatible with Splash, and
without one Splash is never named for it. Choosing the engine is the front door's (ADR 0007)."""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Artifact, DependencyKind, EngineEvidence
from modelharbor.sources import splash
from modelharbor.sources.engine_hint import has_default
from modelharbor.sources.variants import build_folder, is_companion_table, is_projector

# The types that run a model themselves, as Berth's hook contract names them. Not here:
# llama-swap and Berth, which hand it to another engine.
ENGINE_TYPES = ("llama-server", "omlx", "splash", "basalt", "mlx-serve", "lm-studio", "crispasr")
DEFAULT_ENGINES = {"gguf": "llama-server", "mlx": "omlx"}
LLAMA_ENGINES = {"llama.cpp", "llama-cpp"}   # registry spellings of llama-server


class State(StrEnum):
    incompatible = "incompatible"   # the user set it so; nothing else does
    verified = "verified"           # an engine of the type reported this artifact loaded
    compatible = "compatible"       # the user or the registry entry names it, else the
                                    # format's default; or Splash's draft is linked
    unknown = "unknown"


@dataclass(frozen=True)
class Support:
    type: str
    state: State
    last_seen: dt.datetime | None   # last reported loaded, kept under the user's mark
    works: bool = False             # the user set it as working
    needs_draft: bool = False       # would be verified or compatible with a linked draft


def expected(artifact: Artifact) -> list[str]:
    """The types the registry entry names, else the format's default, which an image or video
    model has only as GGUF and a model for sound never."""
    default = (DEFAULT_ENGINES.get(artifact.format)
               if has_default(artifact.format, artifact.model_type) else None)
    names = artifact.engines or ([default] if default else [])
    return list(dict.fromkeys("llama-server" if n in LLAMA_ENGINES else n for n in names))


def splash_draft(artifact: Artifact) -> bool:
    """Whether Splash can draft with this artifact: a DFlash2 draft is safetensors, one of
    the table's or one whose engines name Splash, and not Denied for it."""
    named = [*(artifact.engines or []), *(artifact.compatible_engines or [])]
    return (artifact.format != "gguf"
            and splash.ENGINE not in (artifact.incompatible_engines or [])
            and (splash.is_splash_draft(artifact) or splash.ENGINE in named))


def has_draft(artifact: Artifact) -> bool:
    """Whether the artifact has a linked DFlash2 draft, which Splash can use."""
    return any(
        d.kind == DependencyKind.draft and not d.requires.removed and splash_draft(d.requires)
        for d in artifact.dependencies)


def lacks_draft(artifact: Artifact) -> bool:
    """Whether Splash may not be named for the artifact: it has no linked draft, and is not a
    draft itself."""
    if artifact.role == "draft" or splash.is_splash_draft(artifact):
        return False
    return not has_draft(artifact)


def support(artifact: Artifact) -> list[Support]:
    """The state of every type that can be named for the artifact, the expected ones first."""
    named = expected(artifact)
    marked = artifact.incompatible_engines or []
    works = artifact.compatible_engines or []
    lock = _lock_id(artifact) if artifact.engine_evidence else None
    seen = {e.engine_type: e.seen for e in artifact.engine_evidence if e.lock == lock}
    drafted = has_draft(artifact)
    out = []
    for t in dict.fromkeys([*named, *ENGINE_TYPES, *works, *marked]):
        state = (State.incompatible if t in marked else State.verified if t in seen
                 else State.compatible if t in named or t in works
                 or (t == splash.ENGINE and drafted) else State.unknown)
        needs = (t == splash.ENGINE and state in (State.verified, State.compatible)
                 and lacks_draft(artifact))
        out.append(Support(t, State.unknown if needs else state, seen.get(t), t in works, needs))
    return out


def hint(artifact: Artifact) -> list[str]:
    """The types the artifact works with as far as is known, those the user set first. Empty:
    unknown, not unusable."""
    known = [s for s in support(artifact) if s.state in (State.verified, State.compatible)]
    return [s.type for s in sorted(known, key=lambda s: not s.works)]


def suggested(artifact: Artifact) -> list[str]:
    """The types the user set as working, and nothing worked out here: the engines to suggest
    to the front door, whose own setting for the model comes before them."""
    return [s.type for s in support(artifact)
            if s.works and not s.needs_draft and s.state is not State.incompatible]


def incompatible(artifact: Artifact) -> list[str]:
    """The types the user set to Denied, and nothing worked out here. Told to the front
    door on their own: a type that is only missing from `hint` may be one nothing is known of,
    which it is free to try."""
    return [s.type for s in support(artifact) if s.state is State.incompatible]


def files_added(artifact: Artifact, before: str) -> None:
    """Files were added to the lock at its own commit: what was seen loaded is still the
    artifact, so the evidence for the lock `before` (its `_lock_id`) counts for this one."""
    for e in artifact.engine_evidence:
        if e.lock == before:
            e.lock = _lock_id(artifact)


def is_model_path(artifact: Artifact, folder: str, path: str) -> bool:
    """Whether `path`, as an engine named it, is this artifact's own model in its copy's
    `folder` (both relative to the tier root). More than the in-use guard asks for: another
    quantization or build in the same folder guards the artifact, and proves nothing of it."""
    asked, root = path.lower().strip("/"), PurePosixPath(folder.lower())
    files = [f.path for f in artifact.files]
    if artifact.format == "gguf":
        models = [f for f in files if f.lower().endswith(".gguf")
                  and not is_projector(f) and not is_companion_table(f)]
    else:   # the model's folder, or a file directly in it
        name = build_folder(files)
        build = PurePosixPath(name or "")
        inside = [f for f in files if PurePosixPath(f).parent == build]
        # An image model may have its parts in several folders and no file beside them.
        whole = inside or (name is None and files)
        models = [str(build), *inside] if whole else []
    return asked in {str(root / m.lower()) for m in models}


def record(session: Session, loads: Iterable[tuple[Artifact, str]], now: dt.datetime) -> None:
    """Keep that an engine of each type reported the artifact loaded. An upsert, since two
    agents may report the same load at once; the caller commits."""
    rows = {(a.id, kind): _lock_id(a) for a, kind in loads if kind in ENGINE_TYPES}
    insert = (postgresql if session.get_bind().dialect.name == "postgresql" else sqlite).insert
    for (artifact_id, kind), lock in sorted(rows.items()):   # one order: no deadlock
        new = insert(EngineEvidence).values(artifact_id=artifact_id, engine_type=kind,
                                            lock=lock, seen=now)
        session.execute(new.on_conflict_do_update(
            index_elements=["artifact_id", "engine_type"],
            set_={"lock": new.excluded.lock, "seen": new.excluded.seen}))


def _lock_id(artifact: Artifact) -> str:
    """The exact artifact a load was seen for. A registry import can lock the same row to
    other files, and that is another artifact."""
    paths = sorted(f.path for f in artifact.files)
    return hashlib.sha256("\n".join(
        [artifact.repo, artifact.exact_revision, *paths]).encode()).hexdigest()
