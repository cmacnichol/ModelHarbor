"""Found models: what scans report, kept until the user imports or ignores each.

Nothing here touches a model file. An agent lists a tier (modelharbor.agent.scan) and runs
the import job; this module keeps the records.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from sqlalchemy import null, select
from sqlalchemy.orm import Session

from modelharbor.agent.scan import Found
from modelharbor.catalog import match
from modelharbor.catalog.models import (
    OPEN_SCAN_STATES,
    Copy,
    CopyState,
    FoundModel,
    FoundState,
    Scan,
    ScanState,
    Tier,
    utcnow,
)
from modelharbor.sources.base import Source


def queue_scan(session: Session, tier: Tier) -> Scan:
    """A scan of `tier`, or the one already under way (one waiting for an agent stays as
    it is: an agent on the tier's host takes it up)."""
    current = session.scalars(select(Scan).where(
        Scan.tier_id == tier.id, Scan.state.in_(OPEN_SCAN_STATES))).first()
    if current is not None:
        return current
    scan = Scan(tier=tier)
    session.add(scan)
    session.flush()
    return scan


def park_scans(session: Session) -> None:
    """Mark the queued scans no agent can run as waiting, with the reason. Only an agent
    reads a tier's folder: the local agent where the tier has it enabled, otherwise an
    agent on the tier's host."""
    for scan in session.scalars(select(Scan).where(Scan.state == ScanState.queued.value)):
        if not scan.tier.local_agent:
            scan.state = ScanState.waiting.value
            scan.detail = (f"no agent works on {scan.tier.host}: the scan waits for an agent "
                           f"on {scan.tier.host}, or for the local agent to be enabled "
                           f"for {scan.tier.name}")[:500]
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
    from modelharbor.agent.local import copy_dir  # the one layout rule lives with the agent

    root = Path(tier.root)
    paths: set[str] = set()
    for row in session.scalars(select(Copy).where(Copy.tier_id == tier.id)):
        if row.state == CopyState.missing:
            continue
        folder = Path(row.path) if row.path else copy_dir(tier, row.artifact)
        try:
            rel = PurePosixPath(folder.relative_to(root).as_posix())
        except ValueError:
            continue
        paths |= {(rel / f.path).as_posix() for f in row.artifact.files}
    return paths


def record(session: Session, tier: Tier, found: list[Found]) -> int:
    """Bring the tier's found models in line with a finished scan: add the new ones, refresh
    the ones seen before, and drop those whose files are gone. One being imported is left
    alone. Returns how many wait for the user."""
    rows = {(r.path, r.key): r
            for r in session.scalars(select(FoundModel).where(FoundModel.tier_id == tier.id))}
    seen: set[tuple[str, str]] = set()
    for f in found:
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
            if row.state == FoundState.imported.value:
                row.state = FoundState.new.value
        row.layout, row.format, row.quantization = f.layout, f.format, f.quantization
        row.repo, row.revision, row.total_bytes = f.repo, f.revision, f.total_bytes
        row.files = files
        row.extras = [{"path": x.path, "size": x.size} for x in f.extras]
    for key, row in rows.items():
        if key not in seen and row.state != FoundState.importing.value:
            session.delete(row)
    session.flush()
    return sum(1 for (key, row) in rows.items() if key in seen
               and row.state == FoundState.new.value) + len(seen - set(rows))


def match_new(session: Session, src: Source) -> int:
    """Match the found models no matching has looked at yet. Metadata calls only."""
    rows = session.scalars(select(FoundModel).where(
        FoundModel.state == FoundState.new.value, FoundModel.candidates.is_(None))).all()
    for row in rows:
        row.candidates = match.candidates(row, src)
        session.commit()
    return len(rows)


def rematch(session: Session, row: FoundModel, src: Source, repo: str | None = None,
            variant: str | None = None, revision: str | None = None) -> None:
    """Run matching again, or put the repository the user names first. Raises what the
    source raises when that repository cannot be read."""
    if repo is None:
        row.candidates = match.candidates(row, src)
    else:
        chosen = match.check(row, src, repo, variant, revision, by_size=True)
        chosen.reason = f"chosen by hand; {chosen.reason}"
        rest = [c for c in (row.candidates or [])
                if c["repo"] != repo and c["confidence"] != match.NONE]
        row.candidates = [chosen.as_dict(), *rest]
    session.commit()


def file_map(row: FoundModel, wanted: list[tuple[str, int]]) -> dict[str, str]:
    """Where each of an artifact's files is among the files found: lock path -> path under
    the found model's folder. By path, then by file name, then (for a file the user
    renamed) by a size no other file has. Raises LookupError naming a file that is not
    there."""
    have = [(f["path"], f["size"]) for f in (*row.files, *row.extras)]
    out: dict[str, str] = {}
    for path, size in wanted:
        name = path.rsplit("/", 1)[-1]
        exact = [p for p, _ in have if p == path]
        named = [p for p, _ in have if p.rsplit("/", 1)[-1] == name]
        sized = [p for p, s in have if s == size and p not in out.values()]
        pick = exact or named or (sized if len(sized) == 1 else [])
        if not pick:
            raise LookupError(path)
        out[path] = pick[0]
    return out
