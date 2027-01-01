"""The update check (docs/tiering.md, "Updates", "Update check").

An update is a newer commit of a current artifact's variant whose files differ from the
lock. At the lock's own commit the variant can list files the lock lacks (an older version did
not lock them): those are recorded too, as files to add to the entry. This module only looks
and records what it saw on the artifact (`update_*`); it queues nothing, moves no alias and
changes no lock but for filling in blob ids a lock written before they were recorded lacks, and
the model type (catalog/artifact_type.py).
A GGUF entry is compared with its own separate model files alone (`own_files`): another one
the source has under the same quantization is recorded (`update_others`), and is no change.
Metadata calls only: one source request per repository at its latest commit, plus one at the
lock's own commit when blob ids must be filled in, and one for the base model when neither
the repository nor the artifact has a type.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.orm import Session, object_session, selectinload

from modelharbor.catalog import limits
from modelharbor.catalog.artifact_type import SourceType
from modelharbor.catalog.models import Artifact, ArtifactFile, JobState, TierRole, TransferJob
from modelharbor.config import Settings
from modelharbor.sources.base import (
    ModelDetail,
    Source,
    SourceError,
    SourceNotFound,
    SourceRateLimited,
    VariantInfo,
    no_waiting,
)
from modelharbor.sources.variants import (
    _DOC_SUFFIXES,
    build_folder,
    companion_tables,
    has_weights,
    is_draft,
    is_projector,
    is_sample,
    is_test_dump,
    is_trunk,
    numbered_part,
    split_files,
)

log = logging.getLogger("modelharbor.updates")

State = Literal["current", "available", "held", "retired", "error"]
_GLOB = set("*?[")


# ------------------------------------------------------------------ comparing
def compare(lock_files: Iterable[Any], variant_files: Iterable[Any]) -> list[str]:
    """The paths that differ between a lock and a variant's files, sorted: a file added or
    gone, a file whose size differs, or whose content differs. Content is the sha256 where
    both sides have one; else the git blob id where both have one; else it is not compared.
    Each file is anything with `path`, `size`, `sha256` and `blob_id` (a missing attribute
    reads as None)."""
    lock = {f.path: f for f in lock_files}
    now = {f.path: f for f in variant_files}
    changed = set(lock) ^ set(now)
    for path in set(lock) & set(now):
        if _differs(lock[path], now[path]):
            changed.add(path)
    return sorted(changed)


def _differs(a: Any, b: Any) -> bool:
    size_a, size_b = getattr(a, "size", None), getattr(b, "size", None)
    if size_a is not None and size_b is not None and size_a != size_b:
        return True
    sha_a, sha_b = getattr(a, "sha256", None), getattr(b, "sha256", None)
    if sha_a and sha_b:
        return sha_a.lower() != sha_b.lower()
    blob_a, blob_b = getattr(a, "blob_id", None), getattr(b, "blob_id", None)
    if blob_a and blob_b:
        return blob_a.lower() != blob_b.lower()
    return False


# ------------------------------------------------------------------ which artifacts
def checkable(art: Artifact) -> bool:
    """Whether the update check looks at this artifact: a current one with a source and a
    commit. Superseded, removed and local artifacts are not checked, nor one whose first
    download a client asked for and the user has not approved (`awaiting_approval`)."""
    return (not art.superseded and not art.removed and art.source != "local"
            and bool(art.repo) and bool(art.revision) and not awaiting_approval(art))


def awaiting_approval(art: Artifact) -> bool:
    """A download request (rule `download-request`) for this artifact still waits for the
    user, and the artifact has no copy yet: the user has approved nothing for it, so no
    rule checks, supersedes or downloads it (issue 140)."""
    from modelharbor.tiers.jobs import DOWNLOAD_REQUEST

    session = object_session(art)
    if session is None or art.id is None or art.copies:
        return False
    return session.scalars(select(TransferJob.id).where(
        TransferJob.artifact_id == art.id, TransferJob.rule == DOWNLOAD_REQUEST,
        TransferJob.state == JobState.proposed).limit(1)).first() is not None


def why_not(art: Artifact) -> str | None:
    """Why the update check does not look at this artifact, or None when it does."""
    if art.superseded:
        return f"{art.label} is superseded: only the current artifact is checked"
    if art.removed:
        return f"{art.label} was removed from the library"
    if art.source == "local" or not art.repo:
        return f"{art.label} is a local artifact: it has no source to update from"
    if not art.revision:
        return f"{art.label} is not locked to a commit"
    if awaiting_approval(art):
        return f"{art.label} waits for your approval of its download"
    return None


def retired(art: Artifact) -> bool:
    """Assigned to the archive tier (storage policy archived)."""
    return art.assigned_tier is not None and art.assigned_tier.role == TierRole.archive


# ------------------------------------------------------------------ the source
def repo_detail(source: Source, repo: str, revision: str | None) -> ModelDetail:
    """One repository at `revision` (None: its latest commit), without the family's other
    repositories. A source without `repo_detail` answers with `detail`; only the
    repository's own variants are kept."""
    read = getattr(source, "repo_detail", None)
    detail = read(repo, revision, 0) if read is not None else source.detail(repo, revision, 0)
    detail.variants = [v for v in detail.variants if v.repo in ("", repo)]
    return detail


def _same(a: str | None, b: str | None) -> bool:
    return (a or "").lower() == (b or "").lower()


def variant_for(art: Artifact, variants: Sequence[VariantInfo]) -> VariantInfo | None:
    """The variant of the artifact's own repository that an update of it follows: the one of
    its format that fits it (`_fitting`).

    For an artifact that is not GGUF the format is a label, which the source works out from
    tags and the repository's name, and a registry import takes from the provisioning repo:
    the two can differ for the same files (issue 338). When no variant has the recorded
    format, the one variant of another that fits is the artifact's, as long as it is the only
    one, is not GGUF, and has weights the artifact selects. It comes back under the recorded
    format, so what is locked from it is an update of this artifact and not another one.
    Download and the model page go by the same rule (`library_format`); the match of found
    models goes by their files."""
    mine = [v for v in variants if v.repo in ("", art.repo)]
    fits = _fitting(art, [v for v in mine if v.format == art.format])
    if fits:
        return fits[0]
    v = _relabelled(art, mine)
    return v.model_copy(update={"format": art.format}) if v is not None else None


def _relabelled(art: Artifact, mine: Sequence[VariantInfo]) -> VariantInfo | None:
    """The one of `mine` that is the artifact's under another format label (`variant_for`),
    for an artifact with no variant of its own format there."""
    if _is_gguf(art):
        return None
    fits = _fitting(art, [v for v in mine if v.format not in ("gguf", art.format)])
    if len(fits) != 1 or not has_weights(filtered_variant(art, fits[0]).files):
        return None
    return fits[0]


def library_format(session: Session, v: VariantInfo,
                   variants: Sequence[VariantInfo]) -> str | None:
    """The format the library has `v` under when the source labels it with another one, or
    None (issue 348). `v` is one of `variants`, those of its repository at one commit. An
    entry of the variant's own format comes first; then the one the update check follows
    with this variant, with the same quantization. Of several, the one a download goes to
    (`registry.pick_entry`): at the variant's commit, else in the default folder."""
    if v.format == "gguf":
        return None
    entries = [a for a in session.scalars(select(Artifact).where(
        Artifact.superseded_by_id.is_(None), Artifact.repo == v.repo).options(
        selectinload(Artifact.files)).order_by(Artifact.id))
        if a.quantization == v.quantization]
    if any(a.format == v.format for a in entries):
        return None
    fits = [a for a in entries
            if (own := variant_for(a, variants)) is not None and own.key == v.key]
    fits.sort(key=lambda a: (a.revision != v.revision, a.folder is not None))
    return fits[0].format if fits else None


def _is_gguf(art: Artifact) -> bool:
    """Whether the artifact is GGUF, by its format or, whatever a registry import calls it,
    by its files."""
    paths = [*(art.include or []), *(f.path for f in art.files)]
    return art.format.lower() == "gguf" or any(p.lower().endswith(".gguf") for p in paths)


def no_variant(art: Artifact, detail: ModelDetail, where: str) -> str:
    """Why `variant_for` found nothing in `detail`, with the formats the source has now."""
    now = sorted({v.format for v in detail.variants if v.repo in ("", art.repo)})
    return (f"{art.repo} has no {art.format} {art.quantization or 'default'} variant at {where}"
            f" (the source has {' and '.join(now) or 'no variant'} there now)")


def _fitting(art: Artifact, mine: Sequence[VariantInfo]) -> list[VariantInfo]:
    """Those of `mine`, variants of the artifact's own repository and of one format, that
    are the artifact's by its quantization, as a download picks it: the one whose include is
    the artifact's first when several are.

    An artifact downloaded from a build folder is that folder's variant, whatever either is
    labelled now, and has no variant once the folder is gone from a repository that still
    keeps one build per folder: a label can pass to another build, the folder cannot.

    A split build is followed by its main file and comes back with the table the artifact
    was downloaded with (`own_table`); it is no variant of the artifact once that table, or
    every table, is gone. Any other artifact is never a split build's variant.

    An artifact whose files hold a Strata build's trunk is the variant of that trunk, for
    the same reason (its key gains the trunk marker when another variant takes the label),
    and has no variant once no complete build holds it. Any other artifact is never a
    Strata build's variant."""
    include = list(art.include or [])
    exact = not any(_GLOB & set(p) for p in include)
    folder = build_folder(include) if exact else None
    if exact and art.format == "gguf":
        trunks = {p for p in include if is_trunk(p)}
        if trunks:
            return [v for v in mine if trunks <= {f.path for f in v.files}]
        mine = [v for v in mine if not any(is_trunk(f.path) for f in v.files)]
        # A split build is followed by its main files in the same way: its label passes to
        # a complete build added later, its main files cannot.
        mains = split_files(include)
        if mains:
            return [w for v in mine if mains <= {f.path for f in v.files}
                    and (w := own_table(art, v)) is not None]
        mine = [v for v in mine if not split_files(f.path for f in v.files)]
    if folder and art.format != "gguf":
        builds = [v for v in mine if v.key != "default"]
        if builds:
            return [v for v in builds if build_folder(v.include) == folder]
        # No longer one build per folder: a whole-repository variant of that same folder.
        whole = [v for v in mine if build_folder(v.include) == folder]
        if whole:
            return whole
    own = [w for v in mine if _same(v.quantization, art.quantization)
           and (w := own_table(art, v)) is not None]
    if exact and art.format == "gguf" and not any(_holds(art, v) for v in own):
        # Its files are under another label now: renamed, or read with another quantization.
        own = [v for v in mine if _holds(art, v)] or own
    return sorted(own, key=lambda v: sorted(v.include) != sorted(include))


def own_table(art: Artifact, v: VariantInfo) -> VariantInfo | None:
    """`v` as the artifact has it. A variant that offers no tables is itself. A split build
    is the build with the artifact's own table chosen: the one table offered whose path is
    in the artifact's include (or fits its include filter). None when the artifact has no
    such table, or more than one: the update check never chooses a table."""
    include = list(art.include or [])
    if not v.tables:
        # Offered no table now, but locked with one: its table is gone from the source.
        lost = companion_tables((p for p in include if not _GLOB & set(p)), art.repo) \
            and split_files(f.path for f in v.files)
        return None if lost else v
    mine = [t.path for t in v.tables
            if any(fnmatch.fnmatchcase(t.path, p) if _GLOB & set(p) else t.path == p
                   for p in include)]
    return v.with_table(mine[0]) if len(mine) == 1 else None


class ProjectorGone(LookupError):
    """The source no longer has the projector an artifact is locked with. The message says
    so: an update never puts another one in its place."""


def locked_projectors(art: Artifact) -> list[str]:
    """The paths of the vision projectors in the artifact's own lock."""
    return [f.path for f in art.files
            if is_projector(f.path) and f.path.lower().endswith(".gguf")]


def own_projectors(art: Artifact, v: VariantInfo) -> VariantInfo:
    """`v` with the projectors in the artifact's lock in place of the default one, so the
    others a repository offers, or adds later, are no change (issue 280). An artifact locked
    with none keeps none, and one locked with several before one could be chosen keeps them
    until the user chooses. Raises ProjectorGone when `v` lacks one of them."""
    mine = locked_projectors(art)
    if v.format != "gguf" or not art.files:
        return v
    offered = {p.path for p in v.projectors} or {
        f.path for f in v.dependencies if is_projector(f.path)}
    gone = sorted(set(mine) - offered)
    if gone:
        left = f"it has {', '.join(sorted(offered))}" if offered else "it has none now"
        raise ProjectorGone(f"{art.repo} no longer has the projector {', '.join(gone)} at "
                            f"commit {(v.revision or '?')[:8]} ({left}). It is not replaced by "
                            "another one: download that commit with the projector you want")
    return v.with_projectors(mine) if v.projectors else v


# ------------------------------------------------------------------ separate model files
# One separate model file, or one numbered set of parts: (its path without the part's number,
# how many parts it says it has; 0 for a file without a number) -> its files by part number.
_Sets = dict[tuple[str, int], dict[int, Any]]


class FilesGone(LookupError):
    """The source has neither the path nor the content of a separate model file of the entry.
    The message says so: an update never drops it or puts another one in its place. `others`:
    as `own_files` answers."""

    def __init__(self, message: str, others: list[dict]):
        super().__init__(message)
        self.others = others


def _model_sets(files: Iterable[Any], repo: str | None = None) -> _Sets:
    """The separate model files among `files`. Drafts only when there is nothing else, as a
    source's variants have them. `repo` is for a lock, which also holds its companion table;
    a variant's `files` have none."""
    models = [f for f in files if f.path.lower().endswith(".gguf")
              and not is_projector(f.path) and not is_test_dump(f.path)]
    if repo is not None:
        tables = companion_tables((f.path for f in models), repo)
        models = [f for f in models if f.path not in tables]
    models = [f for f in models if not is_draft(f.path)] or models
    sets: _Sets = {}
    for f in models:
        stem, part, count = numbered_part(f.path) or (f.path[:-len(".gguf")], 1, 0)
        sets.setdefault((stem, count), {})[part] = f
    return sets


def _follows(mine: _Sets, there: _Sets) -> dict[tuple[str, int], tuple[str, int] | None]:
    """Where each of the entry's sets is in `there`, or None when it is gone: at its own
    path (in other letter case too); else in another number of parts; else the one with the
    same sha256s (renamed)."""
    out: dict[tuple[str, int], tuple[str, int] | None] = {}
    for key, parts in mine.items():
        now = there.get(key)
        out[key] = key if now is not None and set(parts) <= set(now) else None
    taken = {k for k in out.values() if k is not None}
    for key, parts in mine.items():
        if out[key] is not None:
            continue
        free = sorted((k for k in there if k not in taken and k not in mine),
                      key=lambda k: (k[1], k[0]))
        ids = _content(parts)
        found = next((k for k in free if k[0].lower() == key[0].lower()
                      and len(there[k]) == max(k[1], 1)), None) or next(
            (k for k in free if ids and _content(there[k]) == ids), None)
        if found is not None:
            out[key] = found
            taken.add(found)
    return out


def _content(parts: dict[int, Any]) -> list[str] | None:
    """The sha256s of a set's files, in order of their parts; None when one is not known."""
    ids = [(parts[n].sha256 or "").lower() for n in sorted(parts)]
    return ids if all(ids) else None


def _listed(sets: _Sets) -> list[dict]:
    """Sets as they are recorded and shown: the path (of the first part), the size of all
    parts and how many there are."""
    rows = [{"path": parts[min(parts)].path, "parts": len(parts),
             "size": sum(f.size or 0 for f in parts.values())} for parts in sets.values()]
    return sorted(rows, key=lambda r: r["path"])


def _by_group(art: Artifact, v: VariantInfo) -> bool:
    """Whether `art` takes its whole variant, whatever files that has: not GGUF, nothing
    locked, a Strata build, or an entry with an include filter, which decides itself."""
    return (v.format != "gguf" or _selects(art) is not None
            or any(is_trunk(f.path) for f in v.files)
            or not _model_sets(art.files, art.repo))


def _holds(art: Artifact, v: VariantInfo) -> bool:
    """Whether `v` has one of the entry's own separate model files."""
    return any(_follows(_model_sets(art.files, art.repo), _model_sets(v.files)).values())


def own_files(art: Artifact, v: VariantInfo,
              detail: ModelDetail) -> tuple[VariantInfo, list[dict]]:
    """`v` with only the separate model files the entry has (issue 473), and the others the
    source has in the variant: another version, or a part the model needs. A file is followed
    by its path; a numbered set also into another number of parts, and a file whose path is
    gone to the same content elsewhere in the repository. `v`'s other files stay. Raises
    FilesGone when one cannot be followed. At the lock's own commit that takes all of them:
    a file the lock has beyond those a variant lists lacks nothing (`files_to_add`)."""
    if _by_group(art, v):
        return v, []
    mine, group = _model_sets(art.files, art.repo), _model_sets(v.files)
    there = dict(group)
    for other in detail.variants:
        if other.format == "gguf" and other.repo in ("", art.repo):
            for key, parts in _model_sets(other.files).items():
                there.setdefault(key, parts)
    follows = _follows(mine, there)
    keep = {k for k in follows.values() if k is not None}
    others = _listed({k: parts for k, parts in group.items() if k not in keep})
    gone = sorted(parts[min(parts)].path for k, parts in mine.items() if follows[k] is None)
    commit = _commit(detail, v)
    if gone and (commit != art.revision or not keep):
        names = ", ".join(gone[:3]) + (f" and {len(gone) - 3} more" if len(gone) > 3 else "")
        raise FilesGone(f"{art.repo} no longer has {names} at commit {(commit or '?')[:8]}, "
                        "under this name or another. Nothing is replaced, and the copies stay",
                        others)
    if keep == set(group):
        return v, []
    files = [f for f in v.files if not f.path.lower().endswith(".gguf")]
    files += [f for k in sorted(keep) for _, f in sorted(there[k].items())]
    before, after = {f.path for f in v.files}, {f.path for f in files}
    total = v.total_bytes + sum(f.size or 0 for f in files) - sum(f.size or 0 for f in v.files)
    return v.model_copy(update={
        "files": files, "total_bytes": total,
        "include": sorted((set(v.include) - before) | after)}), others


def added_by_download(art: Artifact, v: VariantInfo, detail: ModelDetail) -> list[dict]:
    """The separate model files a Download of `v`, which takes them all, brings to the entry
    beyond those it has. At the entry's own commit an include filter still decides."""
    if v.format != "gguf" or not art.files or any(is_trunk(f.path) for f in v.files):
        return []
    if _selects(art) is not None:
        if _commit(detail, v) == art.revision:
            return []
        chosen = {f.path for f in filtered_variant(art, v).files}
        return _listed({k: parts for k, parts in _model_sets(v.files).items()
                        if not any(f.path in chosen for f in parts.values())})
    try:
        return own_files(art, v, detail)[1]
    except FilesGone as e:
        return e.others


def _selects(art: Artifact) -> list[str] | None:
    """The artifact's include as a filter, or None. It filters when any entry is a pattern
    (a registry import's `include`), and then every entry counts, literal paths included
    (`['*.safetensors', 'config.json']`). A list of exact paths only (a download's) is not a
    filter, so a file added at a newer commit counts."""
    include = list(art.include or [])
    return include if any(_GLOB & set(p) for p in include) else None


def filtered_variant(art: Artifact, v: VariantInfo) -> VariantInfo:
    """The variant as the artifact selects it: through its include filter when it has one,
    keeping that include, so an update locks and downloads only the files the artifact had
    chosen, not the whole variant."""
    include = _selects(art)
    if include is None:
        return v

    def keep(f: Any) -> bool:
        return any(fnmatch.fnmatchcase(f.path, p) for p in include)

    files = [f for f in v.files if keep(f)]
    deps = [f for f in v.dependencies if keep(f)]
    total = sum(f.size or 0 for f in [*files, *deps])
    return v.model_copy(update={"files": files, "dependencies": deps, "include": include,
                                "total_bytes": total})


def missing_at_commit(art: Artifact) -> bool:
    """The last check found files the lock lacks at its own commit: they are added to the
    entry (tiers/missing_files.py), which is no update to another commit."""
    return (art.update_state in ("available", "retired") and bool(art.update_files)
            and bool(art.revision) and art.update_revision == art.revision)


def files_to_add(art: Artifact, v: VariantInfo) -> list[Any]:
    """The files `v`, the artifact's variant at the lock's own commit, lists and the lock
    lacks. Raises LockDiffers when a file they share is different, or when files are missing
    from both: a commit does not change, so that is not only a file an older version left out,
    and nothing is done about it by itself. A lock that only has more files than the variant
    lists lacks nothing, and a page, a sample recording, a test dump or a hidden file in it (a
    registry import's README.md) never counts: no variant lists those."""
    now = variant_files(art, v)
    have, listed = {f.path for f in art.files}, {f.path for f in now}
    other = [p for p in compare(art.files, now) if p in have]
    if listed <= have:
        other = [p for p in other if p in listed]
    other = [p for p in other if p in listed or not (
        p.lower().endswith(_DOC_SUFFIXES) or is_sample(p) or is_test_dump(p)
        or p.startswith(".") or "/." in p)]
    if other:
        raise LockDiffers(f"{len(other)} locked file{'' if len(other) == 1 else 's'} of "
                          f"{art.repo} differ{'s' if len(other) == 1 else ''} from the source at "
                          f"the same commit {(art.revision or '?')[:8]} ({', '.join(other)}). "
                          "Nothing is changed by itself")
    return sorted((f for f in now if f.path not in have), key=lambda f: f.path)


class LockDiffers(LookupError):
    """A file of the lock is gone or different at the lock's own commit. The message says so."""


def variant_files(art: Artifact, v: VariantInfo) -> list[Any]:
    """The variant's files and projector, as the artifact selects them (`filtered_variant`)."""
    f = filtered_variant(art, v)
    return [*f.files, *f.dependencies]


def changed_files(art: Artifact, v: VariantInfo) -> list[str]:
    """The paths in which `v`, the artifact's variant at another commit, differs from the
    lock. A sample recording or test dump an older version locked is no longer listed: not a
    change."""
    return compare([f for f in art.files if not (is_sample(f.path) or is_test_dump(f.path))],
                   variant_files(art, v))


def _commit(detail: ModelDetail, v: VariantInfo | None) -> str | None:
    return (v.revision if v is not None else None) or detail.revision


# ------------------------------------------------------------------ checking
def _needs_blob_ids(art: Artifact) -> list[ArtifactFile]:
    return [f for f in art.files if not f.blob_id and not f.sha256]


def _backfill(art: Artifact, detail: ModelDetail) -> int:
    """Fill in the blob ids the lock lacks from the variant at the lock's own commit.
    Returns how many were filled."""
    v = variant_for(art, detail.variants)
    if v is None:
        return 0
    ids = {f.path: f.blob_id for f in [*v.files, *v.dependencies, *v.projectors]}
    n = 0
    for f in _needs_blob_ids(art):
        blob = ids.get(f.path)
        if blob and limits.problem("a blob id", blob, ArtifactFile.blob_id) is None:
            f.blob_id = blob
            n += 1
    return n


def _record(art: Artifact, state: State, revision: str | None, files: list[str],
            now: dt.datetime, others: Sequence[dict] = ()) -> None:
    art.update_state, art.update_revision = state, revision
    art.update_others = list(others) or None
    art.update_files, art.update_error, art.update_checked_at = files, None, now


def _record_error(art: Artifact, reason: str, now: dt.datetime) -> None:
    """The source could not answer: the previous revision and files stay readable."""
    art.update_state = "error"
    art.update_error = limits.cut(reason, Artifact.update_error)
    art.update_checked_at = now


def record_current(art: Artifact, revision: str | None, now: dt.datetime,
                   others: Sequence[dict]) -> None:
    _record(art, "current", revision, [], now, others)


def record_gone(art: Artifact, gone: FilesGone, now: dt.datetime) -> None:
    _record_error(art, str(gone), now)
    art.update_others = gone.others or None


@dataclass
class _Answer:
    """What the source said about one repository, read before anything is recorded."""

    latest: ModelDetail | SourceError   # at its latest commit, or why it could not be read
    kind: SourceType | None = None
    # At the locks' own commits, for their blob ids: None when the commit is gone from the
    # source (the small files are compared by size alone, rather than never checked).
    at_commit: dict[str | None, ModelDetail | SourceError | None] = field(default_factory=dict)
    ids: list[int] = field(default_factory=list)   # the artifacts it answers for
    limited: SourceRateLimited | None = None       # the rate limit that ended the reads


def _reads_lock_commit(art: Artifact, latest: ModelDetail) -> bool:
    """Whether checking `art` against `latest` needs the source at the lock's own commit:
    the latest commit is another one, and blob ids are missing or the artifact is held. A held
    one takes no newer commit, so files missing from its entry are only found at its own."""
    v = variant_for(art, latest.variants)
    return (v is not None and _commit(latest, v) != art.revision
            and (art.held or bool(_needs_blob_ids(art))))


def _missing_when_held(art: Artifact, detail: Any) -> list[str]:
    """The files missing from the entry of a held artifact, by `detail`, the source at its own
    commit. None when that could not be read or something else is different: its newer commit
    is what there is to show then."""
    v = variant_for(art, detail.variants) if isinstance(detail, ModelDetail) else None
    if v is None or not art.files:
        return []
    try:
        v, _ = own_files(art, own_projectors(art, v), detail)
        return [f.path for f in files_to_add(art, v)]
    except (ProjectorGone, FilesGone, LockDiffers):
        return []


def _check_one(art: Artifact, latest: ModelDetail, answer: _Answer, now: dt.datetime) -> None:
    v = variant_for(art, latest.variants)
    commit = _commit(latest, v)
    if v is None:
        _record_error(
            art, no_variant(art, latest, f"its latest commit {(commit or '?')[:8]}"), now)
        return
    if _needs_blob_ids(art):
        at_lock = latest if commit == art.revision else answer.at_commit.get(art.revision)
        if isinstance(at_lock, SourceError):
            _record_error(art, str(at_lock), now)
            return
        if at_lock is not None:
            _backfill(art, at_lock)
    if commit == art.revision and not art.files:
        _record(art, "current", commit, [], now)   # nothing is locked, so nothing is missing
        return
    try:
        v, others = own_files(art, own_projectors(art, v), latest)
        if commit == art.revision:
            missing = [f.path for f in files_to_add(art, v)]
            # Held does not matter: the commit stays.
            _record(art, "current" if not missing else "retired" if retired(art)
                    else "available", commit, missing, now, others)
            return
    except FilesGone as e:
        record_gone(art, e, now)
        return
    except (ProjectorGone, LockDiffers) as e:
        _record_error(art, str(e), now)
        return
    if art.held and (missing := _missing_when_held(art, answer.at_commit.get(art.revision))):
        _record(art, "retired" if retired(art) else "available", art.revision, missing, now,
                others)
        return
    changed = changed_files(art, v)
    if not changed:
        state: State = "current"   # the same files at a newer commit: not an update
    elif art.held:
        state = "held"
    elif retired(art):
        state = "retired"
    else:
        state = "available"
    _record(art, state, commit, changed, now, others)


def _ask(source: Source, repo: str, arts: Iterable[Artifact]) -> _Answer:
    """Make every request that checking these artifacts of `repo` takes: its latest commit,
    a lock's own commit where blob ids must be filled in, and the base model for a type
    nothing else gives. Writes nothing. A rate limit ends the reads: the answer is then
    only for the artifacts before the one it stopped at."""
    arts = list(arts)
    try:
        latest = repo_detail(source, repo, None)
    except SourceRateLimited as e:
        return _Answer(e, limited=e)
    except SourceError as e:
        return _Answer(e, ids=[a.id for a in arts])
    kind = SourceType(source, latest)
    answer = _Answer(latest, kind)
    for art in arts:
        if _reads_lock_commit(art, latest) and art.revision not in answer.at_commit:
            try:
                answer.at_commit[art.revision] = repo_detail(source, repo, art.revision)
            except SourceRateLimited as e:
                answer.limited = e
                break
            except SourceError as e:
                # A commit gone from the source (history rewritten) is an answer; the
                # repository itself being gone is an error.
                gone = isinstance(e, SourceNotFound) and e.revision is not None
                answer.at_commit[art.revision] = None if gone else e
        kind.ask(art)
        answer.ids.append(art.id)
    return answer


def _read(session: Session, ids: Iterable[int]) -> list[Artifact]:
    """These artifacts as the database has them now, whatever the session already loaded, in
    the order of `ids`. Without those that are gone or no longer `checkable`."""
    ids = list(ids)
    rows = {a.id: a for a in session.scalars(
        select(Artifact).where(Artifact.id.in_(ids))
        .options(selectinload(Artifact.files), selectinload(Artifact.copies))
        .execution_options(populate_existing=True))}
    return [rows[i] for i in ids if i in rows and checkable(rows[i])]


def _lock_of(art: Artifact) -> tuple:
    """What a check compares with the source: when it changed during the requests, their
    answer is not about this artifact any more. Blob ids are left out, since another check
    may have filled them in."""
    return (art.source, art.repo, art.revision, art.format, art.quantization,
            tuple(art.include or ()),
            tuple(sorted((f.path, f.size, f.sha256 or "") for f in art.files)))


@dataclass
class Checked:
    """What one run of the check did. At a rate limit it also says what it did not reach."""

    artifacts: list[Artifact] = field(default_factory=list)   # those with a result
    not_reached: list[int] = field(default_factory=list)      # ids: left exactly as they were
    limited: SourceRateLimited | None = None                  # the rate limit that ended it


def check(session: Session, source: Source, artifacts: Iterable[Artifact],
          now: dt.datetime) -> list[Artifact]:
    """Check these artifacts (those `checkable`) now and record the result on each. One
    source request per repository at its latest commit; a source error is recorded on
    every artifact of that repository. Returns the artifacts checked.

    Commits, first what the caller left open and then after each repository, so that no
    write is open during a source request (issue 296) and an error keeps the results before
    it. Each repository's artifacts are read again before its requests and before its
    results are recorded. One that was superseded, removed or deleted meanwhile, or whose
    lock changed, gets no result and stays due.

    A rate limit (`SourceRateLimited`, only inside `no_waiting`) is not an answer: nothing is
    recorded for the artifact it stopped at, and it is raised once the results of those
    checked before it are committed."""
    out = _check(session, source, artifacts, now)
    if out.limited is not None:
        raise out.limited
    return out.artifacts


def check_now(session: Session, source: Source, artifacts: Iterable[Artifact],
              now: dt.datetime) -> Checked:
    """Check now, for a user's request: as `check`, inside `no_waiting`. The first rate limit
    ends it, which is an answer and not an error: the artifacts it did not reach keep their
    previous result and the time of it, so those that were due stay due (issue 314)."""
    with no_waiting():
        return _check(session, source, artifacts, now)


def _check(session: Session, source: Source, artifacts: Iterable[Artifact],
           now: dt.datetime) -> Checked:
    by_repo: dict[str, list[int]] = {}
    for art in artifacts:
        if checkable(art):
            by_repo.setdefault(art.repo, []).append(art.id)
    session.commit()
    out, later = Checked(), dict(by_repo)
    for repo, ids in by_repo.items():
        del later[repo]
        arts = [a for a in _read(session, ids) if a.repo == repo]
        locks = {a.id: _lock_of(a) for a in arts}
        session.commit()   # ends the read; the objects stay loaded (expire_on_commit=False)
        if not arts:
            continue
        answer = _ask(source, repo, arts)
        out.artifacts += _save(session, answer, locks, now)
        if answer.limited is not None:
            out.limited = answer.limited
            out.not_reached = [a.id for a in arts if a.id not in answer.ids]
            out.not_reached += [i for rest in later.values() for i in rest]
            break
    return out


def _save(session: Session, answer: _Answer, locks: dict[int, tuple],
          now: dt.datetime) -> list[Artifact]:
    """Record an answer on its artifacts whose lock is still the one in `locks`, and commit.
    Makes no source request."""
    if not answer.ids:
        return []
    # Take the write first (SQLite: the database, PostgreSQL: these rows), so that nothing
    # changes these artifacts between reading them again and recording.
    session.execute(update(Artifact).where(Artifact.id.in_(answer.ids))
                    .values(update_checked_at=Artifact.update_checked_at)
                    .execution_options(synchronize_session=False))
    arts = [a for a in _read(session, answer.ids) if _lock_of(a) == locks[a.id]]
    for art in arts:
        if isinstance(answer.latest, SourceError):
            _record_error(art, str(answer.latest), now)
        else:
            _check_one(art, answer.latest, answer, now)
            answer.kind.record(art)
    session.commit()
    return arts


def interval_hours(settings: Settings, automation: Any) -> float:
    """The update interval: Settings' value, else the config default."""
    hours = getattr(automation, "update_check_hours", None)
    return settings.updates.check_hours if hours is None else hours


def due(session: Session, settings: Settings, automation: Any,
        now: dt.datetime) -> list[Artifact]:
    """The checkable artifacts whose last check is older than the update interval, or that
    were never checked. None with an interval of 0 (only when asked)."""
    hours = interval_hours(settings, automation)
    if hours <= 0:
        return []
    before = now - dt.timedelta(hours=hours)
    rows = session.scalars(select(Artifact).where(
        Artifact.superseded_by_id.is_(None), Artifact.removed_at.is_(None),
        Artifact.revision.is_not(None)).order_by(Artifact.id)).all()
    return [a for a in rows if checkable(a)
            and (a.update_checked_at is None or a.update_checked_at <= before)]


def check_due(session: Session, source: Source, settings: Settings, automation: Any,
              now: dt.datetime) -> list[Artifact]:
    """Check the artifacts that are due (a worker pass); `check` commits. Reads never wait out
    a rate limit: at the first 429 the results so far are saved and `SourceRateLimited` is
    raised; the artifact it stopped at, and those after it, stay due (issue 155). The
    Check now route (`POST /api/catalog/updates/check`, the model page's per-repository
    check) stops at the first 429 in the same way and answers what it did not reach
    (`check_now`)."""
    rows = due(session, settings, automation, now)
    if not rows:
        return []
    with no_waiting():
        return check(session, source, rows, now)
