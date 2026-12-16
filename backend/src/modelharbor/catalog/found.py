"""Found models: what scans report, kept until the user imports or ignores each.

Nothing here touches a model file. An agent lists a tier (modelharbor.agent.scan) and runs
the import job; this module keeps the records.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from sqlalchemy import null, select, update
from sqlalchemy.orm import Session

from modelharbor.agent.scan import Found
from modelharbor.catalog import limits, match
from modelharbor.catalog.models import (
    OPEN_SCAN_STATES,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    FoundModel,
    FoundState,
    Scan,
    ScanState,
    Tier,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.sources.base import Source, SourceRateLimited, no_waiting
from modelharbor.sources.variants import _DOC_SUFFIXES


def queue_scan(session: Session, tier: Tier) -> Scan:
    """A scan of `tier`, or the one already under way (one waiting for an agent stays as
    it is: the tier's agent takes it up once it can)."""
    current = session.scalars(select(Scan).where(
        Scan.tier_id == tier.id, Scan.state.in_(OPEN_SCAN_STATES))).first()
    if current is not None:
        return current
    scan = Scan(tier=tier)
    session.add(scan)
    session.flush()
    return scan


def scan_wait(scan: Scan, settings: Settings) -> str | None:
    """Why an open scan has no agent to run it now, naming the agent it waits for, or None
    (docs/host-agent.md, "Scans and imports")."""
    from modelharbor.tiers.dispatch import scan_runner

    return scan_runner(scan, settings)[1]


def park_scans(session: Session, settings: Settings) -> None:
    """Mark the open scans no agent can run now as waiting, with the reason, and keep that
    reason current. Only an agent reads a tier's folder: the tier's host agent, or the local
    agent where the tier has it ticked. A waiting scan is taken up as soon as one can."""
    for scan in session.scalars(select(Scan).where(Scan.state.in_(
            (ScanState.queued.value, ScanState.waiting.value)))):
        why = scan_wait(scan, settings)
        if why is not None:
            scan.state, scan.detail = ScanState.waiting.value, limits.cut(why, Scan.detail)
    session.commit()


def cancel_scan(scan: Scan) -> None:
    """Cancel a scan that has not finished. One that is running stops at the next folder
    and records nothing. Raises ValueError for a finished scan."""
    if scan.state not in OPEN_SCAN_STATES:
        raise ValueError(f"a {scan.state} scan cannot be cancelled")
    scan.state, scan.detail = ScanState.cancelled.value, "cancelled by the user"
    scan.finished = utcnow()


def covered_paths(session: Session, tier: Tier) -> set[str]:
    """Paths under the tier root that copy records account for, relative to the root."""
    from modelharbor.tiers.dispatch import folder_of

    paths: set[str] = set()
    for row in session.scalars(select(Copy).where(Copy.tier_id == tier.id)):
        if row.state == CopyState.missing:
            continue
        folder = folder_of(row)
        if folder is None:
            continue
        rel = PurePosixPath(folder) if folder else PurePosixPath()
        paths |= {(rel / f.path).as_posix() for f in row.artifact.files}
    return paths


def oversize(f: Found) -> limits.TooLong | None:
    """Why this found model cannot be recorded, or None. Its folder, key, layout, format and
    quantization, and each file's path (the path an import writes in the lock), are stored
    as they are and used to find it again, so one longer than its column is refused, never
    cut (catalog/limits.py)."""
    err = limits.problem("the folder", f.path, FoundModel.path)
    if err is not None:
        return err
    where = limits.shown(f.path) if f.path else "the tier root"
    for what, value, column in (
            ("key", f.key, FoundModel.key), ("layout", f.layout, FoundModel.layout),
            ("format", f.format, FoundModel.format),
            ("quantization", f.quantization, FoundModel.quantization)):
        err = limits.problem(f"the {what} in {where}", value, column)
        if err is not None:
            return err
    for x in (*f.files, *f.extras):
        err = limits.problem(f"a file name in {where}", x.path, ArtifactFile.path)
        if err is not None:
            return err
    return None


def _hint_fits(value: str | None, column) -> str | None:
    """A location hint (repository, commit) as found, or None when it does not fit its
    column: a hint is optional, so a bad one is dropped and the found model kept."""
    return None if limits.problem("hint", value, column) else value


def record(session: Session, tier: Tier, found: list[Found]) -> tuple[int, str | None]:
    """Bring the tier's found models in line with a finished scan: add the new ones, refresh
    the ones seen before, and drop those whose files are gone. One being imported is left
    alone. A found model whose names do not fit (`oversize`) is not recorded; the rest are.
    Returns how many wait for the user, and what was not recorded and why (the scan's
    detail), or None."""
    rows = {(r.path, r.key): r
            for r in session.scalars(select(FoundModel).where(FoundModel.tier_id == tier.id))}
    seen: set[tuple[str, str]] = set()
    skipped: list[str] = []
    for f in found:
        err = oversize(f)
        if err is not None:
            skipped.append(str(err))
            continue
        seen.add((f.path, f.key))
        row = rows.get((f.path, f.key))
        files = [{"path": x.path, "size": x.size} for x in f.files]
        if row is None:
            row = FoundModel(tier=tier, path=f.path, key=f.key)
            session.add(row)
        elif row.state == FoundState.importing.value:
            continue
        elif row.files != files or row.state == FoundState.imported.value:
            # Different files in the same place: it is a new find, so match it again.
            row.candidates = null()
            row.artifact_id = None
            row.hashes = row.hash_check = null()
            row.import_error = None
            if row.state == FoundState.imported.value:
                row.state = FoundState.new.value
        elif row.hint != f.hint and not _by_hand(row):
            # The header says something new (a row recorded before headers were read, for
            # one): match again with it, unless the user chose the match by hand.
            row.candidates = null()
        row.hint = f.hint
        row.layout, row.format, row.quantization = f.layout, f.format, f.quantization
        row.repo = _hint_fits(f.repo, FoundModel.repo)
        row.revision = _hint_fits(f.revision, FoundModel.revision)
        row.total_bytes = f.total_bytes
        row.files = files
        row.extras = [{"path": x.path, "size": x.size} for x in f.extras]
    for key, row in rows.items():
        if key not in seen and row.state != FoundState.importing.value:
            session.delete(row)
    session.flush()
    waiting = sum(1 for (key, row) in rows.items() if key in seen
                  and row.state == FoundState.new.value) + len(seen - set(rows))
    note = None
    if skipped:
        note = limits.cut(f"{len(skipped)} found model(s) not recorded: " + "; ".join(skipped),
                          Scan.detail)
    return waiting, note


def _by_hand(row: FoundModel) -> bool:
    return bool((row.candidates or [{}])[0].get("by_hand"))


def local_defaults(row: FoundModel) -> tuple[str, str | None]:
    """The name and quantization an import as a local artifact starts from: the GGUF
    header's, else the folder's or file's name and the quantization in the file name. A
    header name becomes a name only as a safe token: letters, digits, `.`, `_`, `-`."""
    hint = row.hint or {}
    files = [*row.files, *row.extras]
    stem = (row.path.rsplit("/", 1)[-1] if row.path
            else files[0]["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0] if files else "model")
    named = _token(hint.get("name")) or _token(hint.get("basename"))
    return named or stem, hint.get("file_type") or row.quantization


def _token(text: object) -> str | None:
    if not isinstance(text, str):
        return None
    out = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")[:80].strip("-.")
    return out or None


def _unmatched():
    return (FoundModel.state == FoundState.new.value, FoundModel.candidates.is_(None))


def _match_inputs(row: FoundModel) -> tuple:
    """The scan identity and the data matching read before the source call."""
    return (row.tier_id, row.path, row.key, row.files, row.extras, row.hint,
            row.repo, row.revision)


def match_new(session: Session, src: Source, limit: int) -> int:
    """Match at most `limit` of the found models no matching has looked at yet, oldest
    first; the rest wait for the next pass (issue 155). Returns how many were matched.

    Metadata calls only, and none waits out a rate limit: the source's first 429 raises
    `SourceRateLimited` and ends matching for this pass, with the matches made so far kept
    and the found model it was on left unmatched. Each found model is read again just
    before it is matched, so one the user ignored or imported, or a rescan dropped, since
    the pass began is skipped. If the scan changed during the search, discard the
    result and leave the new files for a later pass."""
    ids = session.scalars(select(FoundModel.id).where(*_unmatched())
                          .order_by(FoundModel.id).limit(max(limit, 0))).all()
    done = 0
    for found_id in ids:
        row = session.scalars(select(FoundModel).where(
            FoundModel.id == found_id, *_unmatched())).first()
        if row is None:
            continue
        original = _match_inputs(row)
        try:
            with no_waiting():
                cands = match.candidates(row, src)
        except SourceRateLimited:
            session.rollback()
            raise
        # A scan or user action can race the source call. SQLite can reuse a
        # deleted id, so require the original creation time as well.
        result = session.execute(update(FoundModel).where(
            FoundModel.id == found_id, FoundModel.created == row.created,
            *_unmatched()).values(candidates=cands).execution_options(synchronize_session=False))
        if not result.rowcount:
            session.rollback()
            continue
        # The conditional write now holds the row until commit. Check the scan
        # data under that lock, without holding a lock during source requests.
        session.refresh(row)
        if _match_inputs(row) != original:
            session.rollback()
            continue
        session.commit()
        done += 1
    return done


def rematch(session: Session, row: FoundModel, src: Source, repo: str | None = None,
            variant: str | None = None, revision: str | None = None) -> None:
    """Run matching again, or put the repository the user names first. Raises what the
    source raises when that repository cannot be read. Matching again also searches again
    for the commit of hashes a failed import kept (the worker's next pass)."""
    if repo is None:
        row.candidates = match.candidates(row, src)
        if row.hashes and row.hash_check:
            row.hash_check = {**row.hash_check, "state": SEARCHING, "reason": None}
    else:
        chosen = match.check(row, src, repo, variant, revision, by_size=True)
        chosen.reason, chosen.by_hand = f"chosen by hand; {chosen.reason}", True
        rest = [c for c in (row.candidates or [])
                if c["repo"] != repo and c["confidence"] != match.NONE]
        row.candidates = [chosen.as_dict(), *rest]
    session.commit()


def registry_entry(session: Session, row: FoundModel) -> Artifact | None:
    """The current registry entry these files are, if any: an entry for the repository the
    match (or the folder) names, whose lock's weight files are all here under the same names
    and sizes. The entry's own lock decides, not the source: a provisioning repo downloads
    with include filters and labels formats its own way, so the source's newest commit and
    its format may not look like what is on disk. A repository the user chose by hand at
    another commit wins over the entry."""
    best = (row.candidates or [None])[0]
    if (best or {}).get("by_hand"):
        repos = [best["repo"]]
    else:   # the match's repository, the folder's, then those the GGUF header names
        repos = [(best or {}).get("repo"), row.repo, *((row.hint or {}).get("repos") or [])]
    for repo in dict.fromkeys(r for r in repos if r):
        entries = session.scalars(select(Artifact).where(
            Artifact.superseded_by_id.is_(None), Artifact.repo == repo,
            Artifact.revision.is_not(None)).order_by(Artifact.id))
        for art in entries:
            if (best or {}).get("by_hand") and best.get("revision") not in (None, art.revision):
                continue
            if match.agrees_with_lock(row, [(f.path, f.size) for f in art.files]) \
                    and not hashes_disagree(row, art):
                return art
    return None


def hashes_disagree(row: FoundModel, art: Artifact) -> bool:
    """A failed import read these files, and a sha256 in the artifact's lock is not what it
    read: the files are not that artifact, whatever their names and sizes say."""
    if not row.hashes:
        return False
    try:
        where = file_map(row, [(f.path, f.size) for f in art.files])
    except LookupError:
        return False
    return any(f.sha256 and row.hashes.get(where[f.path], f.sha256.lower()) != f.sha256.lower()
               for f in art.files)


def found_entries(session: Session) -> dict[str, list[str]]:
    """For each registry entry that found models waiting for the user are: the tiers they
    were found on. Label -> tier names."""
    out: dict[str, list[str]] = {}
    for row in session.scalars(select(FoundModel).where(
            FoundModel.state == FoundState.new.value)):
        art = registry_entry(session, row)
        if art is not None and row.tier.name not in out.get(art.label, []):
            out.setdefault(art.label, []).append(row.tier.name)
    return out


def file_map(row: FoundModel, wanted: list[tuple[str, int]]) -> dict[str, str]:
    """Where each of an artifact's files is among the files found: lock path -> path under
    the found model's folder. By path, then by file name, then (for a file the user
    renamed) by a size no other file has. A scan never lists text and image files (a model
    card, `merges.txt`), so such a lock file keeps its own path: the import job finds and
    hashes it there or fails. Raises LookupError naming any other file that is not there."""
    have = [(f["path"], f["size"]) for f in (*row.files, *row.extras)]
    out: dict[str, str] = {}
    for path, size in wanted:
        name = path.rsplit("/", 1)[-1]
        exact = [p for p, _ in have if p == path]
        named = [p for p, _ in have if p.rsplit("/", 1)[-1] == name]
        sized = [p for p, s in have if s == size and p not in out.values()]
        pick = exact or named or (sized if len(sized) == 1 else [])
        if not pick and path.lower().endswith(_DOC_SUFFIXES):
            pick = [path]
        if not pick:
            raise LookupError(path)
        out[path] = pick[0]
    return out


# ------------------------------------------------------------------ after a hash mismatch
SEARCHING, FOUND, NOT_FOUND, ERROR = "searching", "found", "none", "error"
_SHA256 = re.compile(r"[0-9a-f]{64}")


def keep_hashes(row: FoundModel, reported: dict[str, str], art: Artifact) -> bool:
    """Keep the sha256 an import that failed on a hash mismatch read, and ask the worker to
    look for the commit they came from. The report is an agent's, so it is checked: no
    more entries than the lock has files, every value 64 hex characters, or the report is
    dropped whole (False) and changes nothing. Only the found model's own files are kept: a
    lock file a scan never lists (a model card) is hashed too, and proves nothing here. For
    a local artifact (no source) the hashes are kept with no search."""
    paths = {f["path"] for f in (*row.files, *row.extras)}
    if not reported or len(reported) > len(art.files):
        return False
    if not all(isinstance(v, str) and _SHA256.fullmatch(v.lower()) for v in reported.values()):
        return False
    clean = {k: v.lower() for k, v in reported.items() if k in paths}
    if not clean:
        return False
    row.hashes = clean
    if art.source == "local" or not art.repo or not art.revision:
        row.hash_check = null()
        return True
    best = (row.candidates or [{}])[0]
    row.hash_check = {"state": SEARCHING, "repo": art.repo, "failed": art.revision,
                      "variant": best.get("variant") if best.get("repo") == art.repo
                      else None, "revision": None, "reason": None}
    return True


def check_hashes(session: Session, src: Source) -> int:
    """Look for the commit whose files have the sha256 a failed import kept, for each found
    model waiting for that search. Metadata calls only, bounded (match.HASH_COMMITS).

    Found: the match becomes that commit, shown as found by hash; the user still clicks
    Import. A match the user set by hand is not replaced: the commit is offered beside it.
    None: the match says no commit checked agrees, or that commits could not be checked
    because the source lists no sha256 for these files, so Import is not offered; the user
    sets the match by hand or imports a local artifact. A source error leaves the match as it was
    and says why; the user searches again. A rate limit raises `SourceRateLimited`, as in
    `match_new`, and the search waits."""
    rows = session.scalars(select(FoundModel).where(
        FoundModel.state == FoundState.new.value, FoundModel.hash_check.is_not(None))).all()
    done = 0
    for row in rows:
        check = dict(row.hash_check or {})
        if check.get("state") != SEARCHING or not row.hashes:
            continue
        repo = check["repo"]
        try:
            with no_waiting():
                search = match.by_hash(row, src, repo, row.hashes, check.get("failed"),
                                       check.get("variant"))
        except SourceRateLimited:  # still searching: the next pass after the rest tries again
            session.rollback()
            raise
        except Exception as e:  # unreachable, gated, gone: the match stays as it was
            row.hash_check = {**check, "state": ERROR,
                              "reason": f"{repo} could not be read at the source: {e}"[:300]}
            session.commit()
            continue
        cands = list(row.candidates or [])
        by_hand = _by_hand(row)
        found, counts = search.found, {"checked": search.checked,
                                       "unchecked": search.unchecked}
        if found is not None:
            row.hash_check = {**check, **counts, "state": FOUND, "revision": found.revision,
                              "variant": found.variant, "reason": found.reason}
            if not by_hand:
                row.candidates = [found.as_dict(), *[c for c in cands if c["repo"] != repo]]
        else:
            why = search.reason(repo)
            row.hash_check = {**check, **counts, "state": NOT_FOUND, "reason": why}
            if not by_hand:
                failed = next((c for c in cands if c["repo"] == repo), {})
                row.candidates = [match.Candidate(
                    match.REPOSITORY, why, repo, failed.get("variant"), None,
                    failed.get("license")).as_dict(),
                    *[c for c in cands if c["repo"] != repo]]
        session.commit()
        done += 1
    return done