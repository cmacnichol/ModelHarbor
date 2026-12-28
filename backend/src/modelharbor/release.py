"""The release check: is a newer ModelHarbor available? Off unless the user turns it on in
Settings; it only notifies (docs/architecture.md, "Release check"). Not the update check, which
looks for newer commits of a model.

The version tags of the configured repository are read over git's own HTTP protocol
(`<repo>.git/info/refs`), which GitHub and other git hosts answer alike, so a fork can point to
its own. The tags are kept, and what is newer is worked out when asked, so a notice is gone as
soon as the service has been upgraded.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections.abc import Callable, Iterable

import httpx
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Setting

log = logging.getLogger(__name__)

SETTING_KEY = "release_check"       # {"enabled": bool}, written by Settings
STATE_KEY = "release_check_state"   # {"repo", "checked_at", "tags"}, written by the worker
EVERY = dt.timedelta(weeks=1)
TIMEOUT_S = 10.0
MAX_BYTES = 5_000_000

_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:rc(\d+))?")
_TAG = re.compile(r"refs/tags/([^\s\x00^]+)")

Fetch = Callable[[str], list[str]]  # repository URL -> its tag names


def web_url(repo_url: str) -> str:
    """The repository's page: what the UI links to."""
    return repo_url.strip().rstrip("/").removesuffix(".git")


def _key(version: str) -> tuple[int, int, int, int, int] | None:
    """A sort key for `X.Y.Z` or `X.Y.ZrcN`, with or without a `v`; None for anything else."""
    m = _VERSION.fullmatch(version)
    if m is None:
        return None
    major, minor, patch, rc = m.groups()
    # A final release is after every candidate for it.
    return (int(major), int(minor), int(patch), 1 if rc is None else 0, int(rc or 0))


def newer(current: str, tags: Iterable[str]) -> str | None:
    """The tag of the newest release after `current` that it is to be told about: a candidate
    hears of candidates and final releases, a final release of final releases only."""
    mine = _key(current)
    if mine is None:
        return None
    candidate = mine[3] == 0
    later = [(key, tag) for tag in tags
             if (key := _key(tag)) is not None and key > mine and (candidate or key[3] == 1)]
    return max(later)[1] if later else None


def read_tags(repo_url: str, transport: httpx.BaseTransport | None = None) -> list[str]:
    url = f"{web_url(repo_url)}.git/info/refs"
    body = bytearray()
    with (
        httpx.Client(transport=transport, timeout=TIMEOUT_S, follow_redirects=True,
                     headers={"User-Agent": "ModelHarbor"}) as client,
        client.stream("GET", url, params={"service": "git-upload-pack"}) as response,
    ):
        response.raise_for_status()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > MAX_BYTES:
                raise ValueError("the answer is too long")
    return sorted({t for t in _TAG.findall(body.decode("utf-8", "replace"))
                   if _key(t) is not None})


def enabled(session: Session) -> bool:
    row = session.get(Setting, SETTING_KEY)
    return bool(row is not None and row.value.get("enabled"))


def set_enabled(session: Session, on: bool) -> None:
    """Turning it on forgets the last result, so the next worker pass checks."""
    if on and not enabled(session):
        state = session.get(Setting, STATE_KEY)
        if state is not None:
            session.delete(state)
    _put(session, SETTING_KEY, {"enabled": on})
    session.commit()


def _put(session: Session, key: str, value: dict) -> None:
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value


def _state(session: Session, repo: str) -> dict | None:
    """The last check's result, unless it was of another repository."""
    row = session.get(Setting, STATE_KEY)
    return row.value if row is not None and row.value.get("repo") == repo else None


def check_due(session: Session, repo_url: str, now: dt.datetime,
              fetch: Fetch | None = None) -> None:
    """Read the tags when the check is on and a week has passed. When the repository cannot
    be reached, what was found before stays and the next try is a week later."""
    if not enabled(session):
        return
    repo = web_url(repo_url)
    state = _state(session, repo)
    if state is not None and now - dt.datetime.fromisoformat(state["checked_at"]) < EVERY:
        return
    session.commit()  # hold no transaction while waiting for the network
    try:
        tags = (fetch or read_tags)(repo)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        log.info("the release check could not read the tags of %s: %s", repo, e)
        tags = state["tags"] if state is not None else []
    _put(session, STATE_KEY, {"repo": repo, "checked_at": now.isoformat(), "tags": tags})
    session.commit()


def notice(session: Session, repo_url: str, current: str) -> dict | None:
    """`{version, url}` of a newer release, or None: none known, or the check is off."""
    if not enabled(session):
        return None
    repo = web_url(repo_url)
    state = _state(session, repo)
    tag = newer(current, state["tags"]) if state is not None else None
    if tag is None:
        return None
    return {"version": tag.removeprefix("v"), "url": f"{repo}/releases/tag/{tag}"}
