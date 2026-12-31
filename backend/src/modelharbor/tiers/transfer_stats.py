"""Transfer statistics: how many transfer jobs were done or failed, how much they moved, and
how long and how fast they typically were (docs/tiering.md, "Transfer statistics").

Read only, from the transfer jobs as they are stored. What a stored job can and cannot say
decides the figures:

- `started` is the first claim and stays through a release or a retry; `finished` is the last
  end. For a job claimed more than once the time between them includes every wait, for an
  agent, a back-off or the user, and the bytes of a resumed download came in more than one
  run. So only a job done in its first claim is timed; the others count in every other figure.
- A job whose lease ran out before its result arrived finished when the agent was heard again,
  not when the work ended, so it is not timed either.
- A job that kept files of the older revision an update replaces (`bytes_kept`) transferred
  less than its size, and read the kept files too, so it has no speed. Its size and its time
  count as any other's.
- `bytes_total` is 0 when the artifact's size was not known.
- A failed import that had written its registry entry leaves no job (jobs.drop_import_entry),
  so the failed imports that are stored are only the least there were.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass, field
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import JobState, Tier, TransferJob, utcnow
from modelharbor.tiers.dispatch import FINISHED_LATE

DEFAULT_DAYS = 30
OPS = ("download", "import", "copy", "remove", "trim", "repair")   # the order they are listed in
# A removal reads and writes no data: no speed.
MOVES_DATA = ("download", "import", "copy", "repair")


@dataclass(frozen=True)
class EndedJob:
    """What the figures use of one done or failed job, and nothing else of it."""

    op: str
    source_tier_id: int | None
    tier_id: int
    done: bool
    bytes: int | None        # None: the size was not known
    seconds: float | None    # None: not known, see `run_seconds`
    kept: bool = False       # it left some of its files where they were: no speed


@dataclass
class TransferGroup:
    """The figures for one operation between one pair of tiers. None is "not available"."""

    op: str
    source_tier_id: int | None   # None: no source tier (a download, an import, a removal)
    source_tier: str | None      # its name; None with an id set: the tier is no longer there
    tier_id: int
    tier: str | None
    done: int
    failed: int | None
    failed_at_least: bool        # there may have been more failures than `failed`
    bytes: int | None            # size of the models of the done jobs, each job once
    bytes_at_least: bool         # some done jobs' sizes are not known and not in `bytes`
    timed: int                   # the done jobs the two medians are from
    median_seconds: float | None
    median_bytes_per_s: float | None


@dataclass
class TransferStats:
    days: int                    # 0: every stored job
    since: dt.datetime | None
    until: dt.datetime
    groups: list[TransferGroup] = field(default_factory=list)


def run_seconds(*, attempts: int, started: dt.datetime | None, finished: dt.datetime | None,
                claim_id: str | None, lease_until: dt.datetime | None,
                late: bool) -> float | None:
    """How long a done job ran, or None when its times do not say. They do only for a job
    done in its first claim, reported while its lease ran. `late`: the job says it was not."""
    if attempts != 1 or started is None or finished is None or finished < started:
        return None
    # An expired claim has no lease any more (dispatch.expire); older jobs only say so.
    if late or (claim_id and lease_until is None):
        return None
    return (finished - started).total_seconds()


def summarize(jobs: Iterable[EndedJob], tiers: dict[int, tuple[str, int]]) -> list[TransferGroup]:
    """The figures per operation, source tier and destination tier. `tiers`: id -> name and
    level, of the tiers there are now."""
    by_key: dict[tuple[str, int | None, int], list[EndedJob]] = {}
    for job in jobs:
        by_key.setdefault((job.op, job.source_tier_id, job.tier_id), []).append(job)

    def order(key: tuple[str, int | None, int]) -> tuple:
        op, source, dest = key

        def level(tier_id: int | None) -> tuple[int, int]:
            return (tiers[tier_id][1] if tier_id in tiers else 99, tier_id or 0)
        return (OPS.index(op) if op in OPS else len(OPS), op, level(source), level(dest))

    out = []
    for key in sorted(by_key, key=order):
        op, source, dest = key
        done = [j for j in by_key[key] if j.done]
        failed = len(by_key[key]) - len(done)
        sizes = [j.bytes for j in done if j.bytes is not None]
        times = [j.seconds for j in done if j.seconds is not None]
        speeds = [j.bytes / j.seconds for j in done
                  if j.bytes and j.seconds and not j.kept] if op in MOVES_DATA else []
        incomplete = op == "import"
        out.append(TransferGroup(
            op=op, source_tier_id=source,
            source_tier=tiers[source][0] if source in tiers else None,
            tier_id=dest, tier=tiers[dest][0] if dest in tiers else None,
            done=len(done),
            failed=None if incomplete and not failed else failed,
            failed_at_least=incomplete and failed > 0,
            bytes=sum(sizes) if sizes or not done else None,
            bytes_at_least=0 < len(sizes) < len(done),
            timed=len(times),
            median_seconds=median(times) if times else None,
            median_bytes_per_s=median(speeds) if speeds else None,
        ))
    return out


def transfer_stats(session: Session, days: int = DEFAULT_DAYS,
                   now: dt.datetime | None = None) -> TransferStats:
    """The figures for the jobs that ended in the last `days` days; 0 is every stored job.
    A job counts once, by the state it is in now, on the day it last ended. Only the
    columns the figures need are read, never a job's reason, detail or artifact."""
    now = now or utcnow()
    since = now - dt.timedelta(days=days) if days else None
    j = TransferJob
    query = select(j.op, j.source_tier_id, j.tier_id, j.state, j.bytes_total, j.attempts,
                   j.started, j.finished, j.claim_id, j.lease_until, j.bytes_kept,
                   (j.detail == FINISHED_LATE).label("late")).where(
        j.state.in_((JobState.done, JobState.failed)))
    if since is not None:
        query = query.where(j.finished >= since)
    jobs = [EndedJob(
        op=r.op, source_tier_id=r.source_tier_id, tier_id=r.tier_id,
        done=r.state == JobState.done, bytes=r.bytes_total or None,
        seconds=run_seconds(attempts=r.attempts, started=r.started, finished=r.finished,
                            claim_id=r.claim_id, lease_until=r.lease_until, late=bool(r.late)),
        kept=bool(r.bytes_kept),
    ) for r in session.execute(query)]
    tiers = {t.id: (t.name, t.level) for t in session.execute(
        select(Tier.id, Tier.name, Tier.level))}
    return TransferStats(days=days, since=since, until=now, groups=summarize(jobs, tiers))
