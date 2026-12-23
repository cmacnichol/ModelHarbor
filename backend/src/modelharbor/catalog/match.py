"""Match a found model to a source repository, variant and commit.

Metadata calls to the source only; nothing is downloaded and no file is read. A match made
here is at best "likely" (names and sizes agree): it becomes exact when an agent has hashed
the files during the import.

The order: a repository the folder names; then the repositories a GGUF header names (the
scan's hint), checked the same way but by size, since a renamed file keeps its size and not
its name; then a source search, by the header's name and quantized-by when it has them, by
the file or folder name otherwise. The hint is untrusted text: it is only ever a repository
id to look up or a search query.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Protocol

from modelharbor.sources.base import FormatFilter, Source, SourceRateLimited, VariantInfo
from modelharbor.sources.variants import _DOC_SUFFIXES, _SHARD, _WEIGHT_SUFFIXES

LIKELY, REPOSITORY, NONE = "likely", "repository", "none"
MAX_COMMITS = 20
MAX_SEARCH = 5
MAX_HINT_REPOS = 4
# After an import's hash mismatch, the commits whose files are compared by sha256: the newest
# and MAX_COMMITS older ones, the walk matching makes. One listing call (at most one page)
# and one metadata call per commit, so 22 calls at most for one found model.
HASH_COMMITS = MAX_COMMITS + 1


class Findable(Protocol):
    """What matching reads of a found model."""

    path: str
    key: str
    repo: str | None
    revision: str | None
    files: list[dict]
    extras: list[dict]
    hint: dict | None


@dataclass
class Candidate:
    confidence: str
    reason: str
    repo: str | None = None
    variant: str | None = None
    revision: str | None = None
    license: str | None = None   # as the source states it; shown, never interpreted
    by_hand: bool = False        # the user named the repository
    by_hash: bool = False        # the sha256 a failed import read agree with this commit

    def as_dict(self) -> dict:
        return asdict(self)


def _name(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def file_map(row: Findable, wanted: list[tuple[str, int]]) -> dict[str, str]:
    """Map a lock to distinct scanned paths. Reserve exact paths before matching
    basenames and uniquely sized weights. The agent checks omitted documents in place."""
    have = {f["path"]: f["size"] for f in (*row.files, *row.extras)}
    out: dict[str, str] = {}
    for path, size in wanted:
        if path in have:
            if have.pop(path) != size:
                raise LookupError(path)
            out[path] = path
        elif path.lower().endswith(_DOC_SUFFIXES):
            out[path] = path
    for named in (True, False):
        for path, size in wanted:
            if path in out:
                continue
            choices = [p for p, n in have.items() if n == size
                       and (_name(p) == _name(path) if named else is_weight(p) and is_weight(path))]
            if len(choices) == 1:
                out[path] = choices[0]
                del have[choices[0]]
            elif not named:
                raise LookupError(path)
    return out


def missing_reason(path: str) -> str:
    return f"{path} is missing or has a different size. Use Set match to choose another commit."


def _missing(found: Findable, v: VariantInfo) -> str | None:
    try:
        file_map(found, [(f.path, f.size or 0) for f in (*v.files, *v.dependencies)])
    except LookupError as exc:
        return str(exc.args[0])
    return None


def _weights(v: VariantInfo) -> list[tuple[str, int]]:
    return [(_name(f.path), f.size or 0) for f in (*v.files, *v.dependencies)
            if is_weight(f.path)]


def with_found_projector(found: Findable, v: VariantInfo) -> VariantInfo:
    """The variant with the projector that is among the found files: the default one when it
    is there, else the first of the others that is (issue 280). By name and size, else by size
    alone, for a file the user renamed. The variant as it is when none is there."""
    files = [(_name(f["path"]), f["size"]) for f in (*found.files, *found.extras)]
    sizes = {s for _, s in files}
    there = [p.path for p in v.projectors if (_name(p.path), p.size or 0) in files] or [
        p.path for p in v.projectors if (p.size or 0) in sizes]
    return v.with_projector(there[0]) if there else v


def tables_found(found: Findable, v: VariantInfo) -> list[str]:
    """The paths of the split build's tables that are among the found files, by name and
    size. The main file's agreement is `agrees`; a table is never needed for a match."""
    have = {(_name(f["path"]), f["size"]) for f in (*found.files, *found.extras)}
    return [t.path for t in v.tables if (_name(t.path), t.size or 0) in have]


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
    own = [with_found_projector(found, v) for v in variants if v.repo in ("", repo)]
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
    what = "file sizes" if by_size else "file names and sizes"
    missing = _missing(found, v) if ok and v is not None else None
    if ok and v is not None and not missing:
        commit = v.revision or detail.revision
        return Candidate(LIKELY, f"{what} agree with {repo} at {(commit or '')[:8]}",
                         repo, v.key, commit, detail.license)
    if revision is None:
        commits = [c for c in src.revisions(repo) if c != detail.revision][:MAX_COMMITS]
        candidate = None
        for commit in commits:
            older = src.detail(repo, commit, 0)
            v2, ok = _variant(found, older.variants, repo, variant, by_size)
            if ok and v2 is not None:
                if absent := _missing(found, v2):
                    missing = missing or absent
                    continue
                if candidate:
                    return Candidate(REPOSITORY, "Several older commits fit these files. "
                                     "Use Set match to choose a commit.", repo, variant)
                candidate = Candidate(LIKELY, f"{what} agree with {repo} at the "
                                      f"older commit {commit[:8]}", repo, v2.key, commit,
                                      older.license)
        if candidate:
            return candidate
    if missing:
        return Candidate(REPOSITORY, missing_reason(missing), repo,
                         v.key if v else variant, revision, detail.license)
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


def _slug(text: str) -> str:
    """Header text as a search term: runs of anything but letters, digits, `.`, `_` and `-`
    become one `-` (a header's "Qwen3 8B" is the Hub's "Qwen3-8B")."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")[:100]


def hint_queries(found: Findable) -> list[tuple[str, FormatFilter]]:
    """Try the quantizer and name, then the name alone. A training run name may
    bear little resemblance to the repository. Limit the broader basename to GGUF."""
    hint = found.hint or {}
    base = _slug(hint.get("basename") or "")
    name = _slug(hint.get("name") or "") or base
    if not name:
        return []
    by = _slug(hint.get("quantized_by") or "")
    queries: list[tuple[str, FormatFilter]] = []
    if by:
        queries.append((f"{by}/{name}", "any"))
    queries.append((name, "any"))
    if base and base.casefold() != name.casefold():
        queries.append((base, "gguf"))
    return queries


def candidates(found: Findable, src: Source) -> list[dict]:
    """Ranked candidates, best first; never empty. One repository that cannot be read does
    not stop the others. A rate limit (`SourceRateLimited`) does: it is raised, and the
    found model keeps no match, to be matched again later."""
    out: list[Candidate] = []
    errors: list[str] = []

    def consider(repo: str, searched: bool = False, header: bool = False) -> None:
        # One candidate per repository. The header's check by size may still upgrade a
        # repository-only candidate the folder's check by name gave the same repository
        # (a renamed file in its repository's folder); a likely one is never re-checked.
        had = next((i for i, c in enumerate(out) if c.repo == repo), None)
        if had is not None and (not header or out[had].confidence == LIKELY):
            return
        try:
            c = check(found, src, repo, by_size=header)
        except SourceRateLimited:  # not an answer about this repository: no match is kept
            raise
        except Exception as e:  # missing, gated, unreachable: say so and go on
            errors.append(f"{repo}: {e}")
            return
        if header:
            c.reason = f"the GGUF header names {repo}; {c.reason}"
        if had is not None:
            if c.confidence == LIKELY:
                out[had] = c
            return
        # A search hit is only a similar name: it counts when its files agree.
        if c.confidence == LIKELY or not searched:
            out.append(c)

    def likely() -> bool:
        return any(c.confidence == LIKELY for c in out)

    if found.repo:
        consider(found.repo)
    for repo in ((found.hint or {}).get("repos") or [])[:MAX_HINT_REPOS]:
        if likely():
            break
        consider(repo, header=True)
    for query, fmt in hint_queries(found) or [(_query(found), "any")]:
        if likely():
            break
        try:
            for hit in src.search(query, [fmt], "best", MAX_SEARCH):
                for repo in (hit.members or [hit.repo]):
                    consider(repo, searched=True)
        except SourceRateLimited:
            raise
        except Exception as e:
            errors.append(str(e))
    out.sort(key=lambda c: c.confidence != LIKELY)
    if not out:
        reason = "; ".join(errors)[:300] if errors else "nothing at the source matches"
        out.append(Candidate(NONE, reason))
    return [c.as_dict() for c in out]


AGREE, DISAGREE, UNCHECKED = "agree", "disagree", "unchecked"


def _hash_outcome(found: Findable, v: VariantInfo, hashes: dict[str, str]) -> str:
    """Compare the weight files using the import's mapping to distinct scanned paths.

    AGREE: every such file's sha256 as read is the one the source lists. DISAGREE: a file is
    not there, or a sha256 the source lists differs. UNCHECKED: every sha256 the source lists
    agrees, but it lists none for one or more of the files (stored without LFS), so the
    variant can be neither proven nor ruled out."""
    weights = [f for f in (*v.files, *v.dependencies) if is_weight(f.path)]
    if not weights:
        return DISAGREE
    try:
        paths = file_map(found, [(f.path, f.size or 0) for f in weights])
    except LookupError:
        return DISAGREE
    unlisted = False
    for f in weights:
        if not f.sha256:
            unlisted = True
        elif hashes.get(paths[f.path]) != f.sha256.lower():
            return DISAGREE
    return UNCHECKED if unlisted else AGREE


def _commits(n: int) -> str:
    return f"{n} commit" if n == 1 else f"{n} commits"


@dataclass
class HashSearch:
    """How a search by hash ended: the commit found, or None; how many commits were read;
    and of those, how many could not be checked because the source lists no sha256 for one
    or more of the files (no variant of the commit agrees, and one would but for that)."""

    found: Candidate | None
    checked: int
    unchecked: int = 0
    incomplete: str | None = None

    def reason(self, repo: str) -> str:
        """Why no complete match was found, as the found model's row says it."""
        n, u = self.checked, self.unchecked
        if not n:
            return "No other commits were available to check."
        why = "the source lists no sha256 for one or more of these files"
        if self.incomplete:
            if not u:
                return self.incomplete
            other = "1 other commit" if u == 1 else f"{u} other commits"
            return f"{self.incomplete} {other} could not be checked because {why}."
        if not u:
            return f"the hashes read agree with no other commit of {repo} among the {n} checked"
        if u == n:
            where = "the 1 commit" if n == 1 else f"any of the {n} commits"
            return f"no commit of {repo} could be checked: {why} at {where} read"
        return (f"{u} of the {n} commits of {repo} read could not be checked ({why}), and "
                f"the hashes read agree with none of the other {n - u}")


def by_hash(found: Findable, src: Source, repo: str, hashes: dict[str, str],
            skip: str | None = None, variant: str | None = None) -> HashSearch:
    """The commit of `repo` whose files have these sha256 values, among the newest
    HASH_COMMITS (`skip`, the commit the failed import was checked against, is not read
    again), with how many commits were read and how many of those could not be checked.
    Metadata calls only; raises what the source raises."""
    checked = unchecked = 0
    incomplete = None
    for commit in src.revisions(repo, limit=HASH_COMMITS)[:HASH_COMMITS]:
        if commit == skip:
            continue
        detail = src.detail(repo, commit, 0)
        checked += 1
        own = [with_found_projector(found, v) for v in detail.variants
               if v.repo in ("", repo)]
        named = [v for v in own if v.key == (variant or found.key)]
        outcomes = set()
        for v in [*named, *(v for v in own if v not in named)]:
            outcome = _hash_outcome(found, v, hashes)
            outcomes.add(outcome)
            if outcome == AGREE:
                if missing := _missing(found, v):
                    if incomplete is None:
                        incomplete = (f"Weight hashes agree with {repo} at {commit[:8]}. "
                                      f"{missing_reason(missing)}")
                    continue
                return HashSearch(Candidate(LIKELY, f"hashes agree with {repo} at {commit[:8]}",
                                            repo, v.key, commit, detail.license, by_hash=True),
                                  checked, unchecked)
        # Matching weights take precedence over an unchecked sibling variant.
        if UNCHECKED in outcomes and AGREE not in outcomes:
            unchecked += 1
    return HashSearch(None, checked, unchecked, incomplete)
