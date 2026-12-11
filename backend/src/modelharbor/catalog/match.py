"""Match a found model to a source repository, variant and commit.

Metadata calls to the source only; nothing is downloaded and no file is read. A match made
here is at best "likely" (names and sizes agree): it becomes exact when an agent has hashed
the files during the import.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Protocol

from modelharbor.sources.base import Source, VariantInfo
from modelharbor.sources.variants import _SHARD, _WEIGHT_SUFFIXES

LIKELY, REPOSITORY, NONE = "likely", "repository", "none"
MAX_COMMITS = 20
MAX_SEARCH = 5


class Findable(Protocol):
    """What matching reads of a found model."""

    path: str
    key: str
    repo: str | None
    revision: str | None
    files: list[dict]
    extras: list[dict]


@dataclass
class Candidate:
    confidence: str
    reason: str
    repo: str | None = None
    variant: str | None = None
    revision: str | None = None
    license: str | None = None   # as the source states it; shown, never interpreted
    by_hand: bool = False        # the user named the repository

    def as_dict(self) -> dict:
        return asdict(self)


def _name(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _weights(v: VariantInfo) -> list[tuple[str, int]]:
    return [(_name(f.path), f.size or 0) for f in (*v.files, *v.dependencies)
            if is_weight(f.path)]


def agrees(found: Findable, v: VariantInfo, by_size: bool = False) -> bool:
    """Every weight file of the variant is on disk under the same name with the same size.
    `by_size` drops the name (for a file the user renamed and matched by hand)."""
    return _agrees(found, _weights(v), by_size)


def agrees_with_lock(found: Findable, files: list[tuple[str, int]]) -> bool:
    """Every weight file of a lock's file list is on disk under the same name and size."""
    return _agrees(found, [(_name(p), s) for p, s in files
                           if p.lower().endswith(_WEIGHT_SUFFIXES)])


def is_weight(path: str) -> bool:
    return path.lower().endswith(_WEIGHT_SUFFIXES)


def _agrees(found: Findable, want: list[tuple[str, int]], by_size: bool = False) -> bool:
    have = [(_name(f["path"]), f["size"]) for f in (*found.files, *found.extras)]
    if not want:
        return False
    if by_size:
        sizes = sorted(s for _, s in have)
        return all(s in sizes for _, s in want)
    return all(w in have for w in want)


def _variant(found: Findable, variants: list[VariantInfo], repo: str, key: str | None,
             by_size: bool = False) -> tuple[VariantInfo | None, bool]:
    """The variant of `repo` this found model would be, and whether its files agree."""
    own = [v for v in variants if v.repo in ("", repo)]
    named = [v for v in own if v.key == (key or found.key)]
    for v in named or own:
        if agrees(found, v, by_size):
            return v, True
    return (named[0] if named else None), False


def check(found: Findable, src: Source, repo: str, variant: str | None = None,
          revision: str | None = None, by_size: bool = False) -> Candidate:
    """How well one repository fits. Raises what the source raises for a repository that is
    missing, gated or unreachable."""
    first = revision or found.revision
    detail = src.detail(repo, first, 0)
    v, ok = _variant(found, detail.variants, repo, variant, by_size)
    if ok and v is not None:
        commit = v.revision or detail.revision
        return Candidate(LIKELY, f"file names and sizes agree with {repo} at {(commit or '')[:8]}",
                         repo, v.key, commit, detail.license)
    if revision is None:
        commits = [c for c in src.revisions(repo) if c != detail.revision][:MAX_COMMITS]
        for commit in commits:
            older = src.detail(repo, commit, 0)
            v2, ok = _variant(found, older.variants, repo, variant, by_size)
            if ok and v2 is not None:
                return Candidate(LIKELY, f"file names and sizes agree with {repo} at the "
                                 f"older commit {commit[:8]}", repo, v2.key, commit,
                                 older.license)
    return Candidate(REPOSITORY, f"{repo} has no commit whose files agree with these "
                     "(names or sizes differ)", repo, v.key if v else variant, None,
                     detail.license)


def _query(found: Findable) -> str:
    """What to search the source for: the largest file's name without shard, extension and
    quantization noise, or the folder's name."""
    files = sorted(found.files, key=lambda f: f["size"], reverse=True)
    name = _name(files[0]["path"]) if files else ""
    if not name.lower().endswith(".gguf"):
        name = _name(found.path) or name
    name = _SHARD.sub("", name)
    return re.sub(r"\.(gguf|safetensors|bin)$", "", name, flags=re.IGNORECASE)


def candidates(found: Findable, src: Source) -> list[dict]:
    """Ranked candidates, best first; never empty. One repository that cannot be read does
    not stop the others."""
    out: list[Candidate] = []
    errors: list[str] = []

    def consider(repo: str, searched: bool = False) -> None:
        if any(c.repo == repo for c in out):
            return
        try:
            c = check(found, src, repo)
        except Exception as e:  # missing, gated, unreachable: say so and go on
            errors.append(f"{repo}: {e}")
            return
        # A search hit is only a similar name: it counts when its files agree.
        if c.confidence == LIKELY or not searched:
            out.append(c)

    if found.repo:
        consider(found.repo)
    if not any(c.confidence == LIKELY for c in out):
        try:
            for hit in src.search(_query(found), "any", "best", MAX_SEARCH):
                for repo in (hit.members or [hit.repo]):
                    consider(repo, searched=True)
        except Exception as e:
            errors.append(str(e))
    out.sort(key=lambda c: c.confidence != LIKELY)
    if not out:
        reason = "; ".join(errors)[:300] if errors else "nothing at the source matches"
        out.append(Candidate(NONE, reason))
    return [c.as_dict() for c in out]
