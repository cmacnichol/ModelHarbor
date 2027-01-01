"""Scan a tier for model files no copy record covers. A scan reads; it changes no file.

`recognise` is pure: a listing of paths (relative to the tier root, POSIX separators) and
sizes in, found models out. `list_tier` and `add_hints` are the parts that touch the
filesystem: names and sizes, and a bounded number of header bytes per GGUF variant
(agent/gguf.py). No weight content is read.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modelharbor.agent import gguf
from modelharbor.agent.transfer import long_path
from modelharbor.agent.views import is_view_path
from modelharbor.filenames import model_path_problem
from modelharbor.sources.variants import (
    _DOC_SUFFIXES,
    _WEIGHT_SUFFIXES,
    RepoFile,
    companion_tables,
    group_variants,
    is_projector,
    undecided_tables,
)

_PARTIAL_SUFFIXES = (".part", ".partial", ".incomplete", ".tmp", ".lock", ".download",
                     ".crdownload")
_SKIP_ROOTS = ("manifests", "staging")
_CACHE_REPO = re.compile(r"^models--(.+)$")
_FIRST_SHARD = re.compile(r"-0*1-of-\d+\.gguf$", re.IGNORECASE)


@dataclass(frozen=True)
class FoundFile:
    path: str  # relative to the found model's folder
    size: int


@dataclass
class Found:
    """One variant's files on a tier, as a scan saw them."""

    path: str                 # folder, relative to the tier root ("" for the root itself)
    key: str                  # quantization token, or "default" for a whole-folder model
    layout: str               # library | hf-cache | owner-repo | folder | loose
    format: str
    quantization: str | None
    repo: str | None = None       # hint from the location
    revision: str | None = None   # hint from the location
    files: list[FoundFile] = field(default_factory=list)   # weights and projectors
    extras: list[FoundFile] = field(default_factory=list)  # small files beside them
    # What a GGUF header says (agent/gguf.py): untrusted, a match hint only.
    hint: dict[str, Any] | None = None

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def entries(self) -> int:
        """File entries this found model adds to a scan report page."""
        return len(self.files) + len(self.extras)

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "key": self.key, "layout": self.layout,
                "format": self.format, "quantization": self.quantization, "repo": self.repo,
                "revision": self.revision,
                "files": [[f.path, f.size] for f in self.files],
                "extras": [[f.path, f.size] for f in self.extras], "hint": self.hint}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Found:
        """A found model as a host agent reported it. Raises KeyError, TypeError or
        ValueError for one that is malformed."""
        def files(rows: list) -> list[FoundFile]:
            return [FoundFile(str(p), int(s)) for p, s in rows]

        # Nothing is cut here: the service refuses a found model whose names do not fit
        # its columns, and drops a location hint that does not (catalog/found.record).
        return cls(path=str(d["path"]), key=str(d["key"]), layout=str(d["layout"]),
                   format=str(d["format"]),
                   quantization=None if d.get("quantization") is None
                   else str(d["quantization"]),
                   repo=None if d.get("repo") is None else str(d["repo"]),
                   revision=None if d.get("revision") is None else str(d["revision"]),
                   files=files(d.get("files") or []), extras=files(d.get("extras") or []),
                   hint=gguf.checked(d.get("hint")))


def _skipped(parts: tuple[str, ...]) -> bool:
    if any(p.startswith(".") for p in parts) or parts[0] in _SKIP_ROOTS \
            or is_view_path(parts[0]):
        return True
    return parts[-1].lower().endswith(_PARTIAL_SUFFIXES)


def _root(parts: tuple[str, ...]) -> tuple[str, str, str | None, str | None] | None:
    """(folder, layout, repo hint, revision hint) for one file, or None when it is not part
    of a model folder (a cache's blob store, for example)."""
    dirs = parts[:-1]
    for i, part in enumerate(dirs):
        m = _CACHE_REPO.match(part)
        if not m:
            continue
        if len(dirs) < i + 3 or dirs[i + 1] != "snapshots":
            return None
        return "/".join(dirs[:i + 3]), "hf-cache", m.group(1).replace("--", "/", 1), dirs[i + 2]
    if dirs[:1] == ("hf",):
        if len(dirs) < 3:
            return None
        # hf/<owner>/<repo>@<short commit> holds an artifact added as a new alias beside a
        # held one. A repository name has no `@`; the short commit is no revision to read
        # the source at, so matching checks the commits itself.
        name = dirs[2].partition("@")[0] or dirs[2]
        return "/".join(dirs[:3]), "library", f"{dirs[1]}/{name}", None
    if len(dirs) >= 2:
        return "/".join(dirs[:2]), "owner-repo", "/".join(dirs[:2]), None
    if len(dirs) == 1:
        return dirs[0], "folder", None, None
    return "", "loose", None, None


def recognise(listing: list[tuple[str, int]], covered: frozenset[str] | set[str] = frozenset(),
              tensors: Callable[[str], int | None] | None = None) -> list[Found]:
    """Group a tier's files into found models. `covered` holds the paths (relative to the
    tier root) that copy records already account for. `tensors` reads how many tensors a file
    lists, asked only where names do not say whether it is a companion table."""
    folders: dict[str, tuple[str, str | None, str | None, list[RepoFile]]] = {}
    for path, size in listing:
        parts = tuple(p for p in path.split("/") if p)
        if not parts or _skipped(parts):
            continue
        where = _root(parts)
        if where is None:
            continue
        folder, layout, repo, revision = where
        rel = "/".join(parts)[len(folder):].lstrip("/")
        folders.setdefault(folder, (layout, repo, revision, []))[3].append(RepoFile(rel, size))

    out: list[Found] = []
    for folder, (layout, repo, revision, files) in sorted(folders.items()):
        if not any(f.path.lower().endswith(_WEIGHT_SUFFIXES) for f in files):
            continue
        name = repo or folder or "model"
        small = [FoundFile(f.path, f.size or 0) for f in files
                 if not f.path.lower().endswith((*_DOC_SUFFIXES, *_WEIGHT_SUFFIXES))]
        prefix = f"{folder}/" if folder else ""
        counts = {p: n for p in undecided_tables((f.path for f in files), name)
                  if tensors and (n := tensors(prefix + p)) is not None}
        variants = group_variants(name, files, tensors=counts)
        # A file that is part of a variant (an MLX build's, a Strata pack's) is no extra.
        owned = {p for v in variants for p in v.include}
        small = [f for f in small if f.path not in owned]
        for v in variants:
            # A split build's found files include the companion tables beside it: the
            # import locks the one the user keeps (docs/tiering.md, "Importing models"). So
            # they do every projector: the registry entry these files match may list several.
            others = [p for p in v.projectors if p not in v.dependencies]
            mine = [FoundFile(f.path, f.size or 0)
                    for f in (*v.files, *v.dependencies, *others, *v.tables)]
            weights = [f for f in v.files if f.path.lower().endswith(_WEIGHT_SUFFIXES)]
            if not weights or all(prefix + f.path in covered for f in weights):
                continue
            out.append(Found(path=folder, key=v.key, layout=layout, format=v.format,
                             quantization=v.quantization, repo=repo, revision=revision,
                             files=mine, extras=small if v.format == "gguf" else []))
    return out


def list_tier(root: Path, check: Callable[[], None] | None = None) -> list[tuple[str, int]]:
    """Every file under a tier root with its size. Links are followed, so a cache
    snapshot's files report the size of what they point to. `check` is called at every
    folder; it stops the listing by raising."""
    # Ordinary Windows paths silently lose folders ending in a space or dot.
    root = long_path(root)
    listing: list[tuple[str, int]] = []
    for base, dirs, names in os.walk(root, followlinks=False):
        if check is not None:
            check()
        # The views folder holds only links to files this listing has already (issue 268).
        dirs[:] = [d for d in dirs if not d.startswith(".")
                   and not (Path(base) == root and is_view_path(d))]
        for name in names:
            full = Path(base) / name
            try:
                size = full.stat().st_size
            except OSError:
                continue  # a dangling link or a file that went away mid-scan
            listing.append((full.relative_to(root).as_posix(), size))
    return listing


def first_gguf(found: Found) -> FoundFile | None:
    """The file whose header a GGUF variant's hint comes from: its first shard, or its one
    weight file; never a projector or a companion table. A found model is never a table alone,
    so a file that only looks like one by its name is the model."""
    ggufs = sorted((f for f in found.files if f.path.lower().endswith(".gguf")
                    and not is_projector(f.path)), key=lambda f: f.path)
    tables = companion_tables((f.path for f in ggufs), found.repo or found.path)
    weights = [f for f in ggufs if f.path not in tables] or ggufs
    first = [f for f in weights if _FIRST_SHARD.search(f.path)]
    return (first or weights or [None])[0]


def add_hints(root: Path, found: list[Found], check: Callable[[], None] | None = None,
              limit: int | None = None) -> None:
    """Read each GGUF variant's header hint from its first file: read-only, in growing
    steps that stop where the metadata ends, at most `limit` bytes in all
    (gguf.HEADER_LIMIT unless given). A header that cannot be read leaves the hint empty
    and fails nothing."""
    limit = gguf.HEADER_LIMIT if limit is None else limit
    for f in found:
        if f.format != "gguf":
            continue
        first = first_gguf(f)
        if first is None or model_path_problem(f.path, [first.path]):
            continue
        if check is not None:
            check()
        folder = root.joinpath(*f.path.split("/")) if f.path else root
        f.hint = gguf.read_hint(folder.joinpath(*first.path.split("/")), root, limit)


def scan_tier(root: Path, covered: frozenset[str] | set[str],
              check: Callable[[], None] | None = None,
              limit: int | None = None) -> list[Found]:
    """The scan both agents run: list the tier root, recognise what no copy record covers,
    and read each GGUF variant's header hint. Reads only."""
    def tensors(path: str) -> int | None:
        if check is not None:
            check()
        if model_path_problem("", [path]):
            return None
        return gguf.read_tensor_count(root.joinpath(*path.split("/")), root)

    found = recognise(list_tier(root, check), covered, tensors)
    add_hints(root, found, check, limit)
    return found


def pages(found: list[Found], limit: int, models: int) -> list[list[Found]]:
    """Split a scan's result into report pages of at most `limit` file entries and
    `models` found models each; a found model is never split, so one with more entries
    goes alone. Always at least one page (an empty one for a scan that found nothing)."""
    out: list[list[Found]] = [[]]
    size = 0
    for f in found:
        if out[-1] and (size + f.entries > limit or len(out[-1]) >= models):
            out.append([])
            size = 0
        out[-1].append(f)
        size += f.entries
    return out
