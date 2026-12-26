"""ModelKnots, the app that measures how fast the models are (optional; docs/plan.md,
"Benchmark records"). ModelHarbor only reads from it: the latest results for a model's page,
and how many requests its tests sent, because a test is not a use. Every read is a GET with a
token that can do nothing else."""

from __future__ import annotations

import datetime as dt
import logging
import math

import httpx
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Artifact, UsageEvent, UsageHour, utcnow
from modelharbor.config import Settings

log = logging.getLogger("modelharbor.modelknots")

# How far back a pass looks for tests. The days before the last WINDOW are read as well, so
# that a test at its edge is seen whole, but nothing is changed there.
WINDOW = dt.timedelta(days=30)
EDGE = dt.timedelta(days=1)
# An agent reports a request up to one engine interval after it ended, so its count can be in
# the hour after the test's last one.
LATE = dt.timedelta(minutes=5)


class ModelKnotsError(Exception):
    """It could not be read. The text is shown to the user."""


class Result(BaseModel):
    """The latest test of one model with one preset, one prompt and one answer length. What
    ModelKnots could not measure is unset."""

    source_repository: str | None
    quantization: str | None
    revision: str | None
    provider: str
    model: str                      # as the engine names it
    preset: str
    engine: str
    engine_version: str | None
    prompt: str
    prompt_tokens: int | None
    output_tokens: int
    samples: str | None             # "valid" or "unverified"
    samples_used: int | None
    prompt_tokens_per_s: float | None
    generation_tokens_per_s: float | None
    time_to_first_token_s: float | None
    load_s: float | None
    load_from_memory: bool | None
    end_to_end_s: float | None
    end_to_end_is_incomplete: bool | None
    started: dt.datetime
    url: str                        # its run's page
    series_url: str                 # the same model over time


class Asked(BaseModel):
    """What one test has asked its model. `ended` is unset while it is still going on."""

    alias: str | None               # unset: ModelKnots does not know which artifact it was
    source_repository: str | None
    revision: str | None
    started: dt.datetime
    ended: dt.datetime | None
    requests: int


class _Results(BaseModel):
    results: list[Result]


class _Tests(BaseModel):
    tests: list[Asked]


def _read[T: BaseModel](cfg: Settings, path: str, kind: type[T]) -> T:
    where = cfg.modelknots
    headers = {"Authorization": f"Bearer {cfg.modelknots_token}"} if cfg.modelknots_token else {}
    try:
        answer = httpx.get(f"{where.url}{path}", headers=headers, timeout=where.timeout_s)
        if answer.status_code == 401:
            raise ModelKnotsError("ModelKnots refused the token: MODELHARBOR_MODELKNOTS_TOKEN "
                                  "must be the same as its MODELKNOTS_API_TOKEN")
        if answer.status_code != 200:
            raise ModelKnotsError(f"ModelKnots answered with status {answer.status_code}")
        return kind.model_validate_json(answer.content)
    except httpx.HTTPError as e:
        raise ModelKnotsError(f"ModelKnots did not answer ({type(e).__name__})") from e
    except ValidationError as e:
        raise ModelKnotsError("ModelKnots gave an answer that this version of ModelHarbor does "
                              "not understand") from e


def results(cfg: Settings, repos: list[str]) -> list[Result]:
    """The latest results of the models from `repos`, the last tested first, with the whole
    address of each page. Raises ModelKnotsError."""
    where = cfg.modelknots
    wanted = {repo.casefold() for repo in repos}
    pages = where.ui_url or where.url or ""
    return [
        r.model_copy(update={"url": _page(pages, r.url), "series_url": _page(pages, r.series_url)})
        for r in _read(cfg, "/api/latest", _Results).results
        if r.source_repository is not None and r.source_repository.casefold() in wanted
    ]


def _page(base: str, path: str) -> str:
    """A page of ModelKnots. Whatever it answers, a link leads nowhere else."""
    return f"{base}/{path.lstrip('/')}"


class Tests:
    """Keeps what ModelKnots' tests asked out of the usage counts. The agents count every
    request of an engine and cannot tell whose it was, so the counts come first, and each pass
    of the worker works out which of them were tests (docs/host-agent.md, "Usage records")."""

    __test__ = False  # for pytest: not a test class

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._problem: str | None = None

    def leave_out(self, session: Session) -> None:
        """Before the rules are evaluated. When ModelKnots cannot be read, what was known to be
        a test stays one, and newer requests count until it can be read again."""
        if self._settings.modelknots.url is None:
            return
        session.commit()  # no write stays open while ModelKnots is asked
        now = utcnow()
        days = math.ceil((WINDOW + EDGE) / dt.timedelta(days=1))
        try:
            tests = _read(self._settings, f"/api/tests?days={days}", _Tests).tests
        except ModelKnotsError as e:
            if str(e) != self._problem:  # once, not every pass
                log.warning("the requests of ModelKnots' tests count as use for now: %s", e)
            self._problem = str(e)
            return
        if self._problem is not None:
            log.info("ModelKnots can be read again")
            self._problem = None
        session.expire_all()  # other threads and requests wrote while it was asked
        for artifact, own in _by_artifact(session, tests):
            mark(session, artifact, own, now)
        session.commit()


def _by_artifact(session: Session, tests: list[Asked]) -> list[tuple[Artifact, list[Asked]]]:
    """By the exact revision, as the usage counts are. ModelKnots has the names from here."""
    own: dict[tuple[str, str | None, str | None], list[Asked]] = {}
    for test in sorted(tests, key=lambda t: t.started):
        if test.alias is not None:
            own.setdefault((test.alias, test.source_repository, test.revision), []).append(test)
    if not own:
        return []
    found = session.scalars(select(Artifact).where(Artifact.alias.in_({k[0] for k in own})))
    return [(a, own[key]) for a in found if (key := (a.alias, a.repo, a.revision)) in own]


def mark(session: Session, artifact: Artifact, tests: list[Asked], now: dt.datetime) -> None:
    """Set how many requests of each hour were `tests`, and when the artifact was last used
    apart from them."""
    rows = list(session.scalars(
        select(UsageHour).where(UsageHour.artifact_id == artifact.id,
                                UsageHour.hour >= _hour(now - WINDOW - EDGE))
        .order_by(UsageHour.hour, UsageHour.id)))
    were = dict.fromkeys((row.id for row in rows), 0)
    for test in tests:
        # Nobody else is to use a model during its test, and ModelKnots says how many requests
        # are its own only as they are over. So until then, all of them count as its own.
        left = math.inf if test.ended is None else test.requests
        last = now if test.ended is None else test.ended + LATE
        for row in rows:
            if _hour(test.started) <= row.hour <= _hour(last):
                took = min(left, row.requests - were[row.id])
                were[row.id] += int(took)
                left -= took
    for row in rows:
        if row.hour >= _hour(now - WINDOW) and row.tests != were[row.id]:
            row.tests = were[row.id]
    session.flush()
    _set_last_used(session, artifact)


def _set_last_used(session: Session, artifact: Artifact) -> None:
    hour = session.scalar(select(func.max(UsageHour.hour)).where(
        UsageHour.artifact_id == artifact.id, UsageHour.requests > UsageHour.tests))
    event = session.scalar(select(func.max(UsageEvent.at)).where(
        UsageEvent.artifact_id == artifact.id))
    used = max((at for at in (hour, event) if at is not None), default=None)
    known = artifact.last_used
    if used is not None and known is not None and _hour(known) == _hour(used):
        return  # it is more exact than the hour
    if known != used:
        artifact.last_used = used


def _hour(at: dt.datetime) -> dt.datetime:
    return at.replace(minute=0, second=0, microsecond=0)
