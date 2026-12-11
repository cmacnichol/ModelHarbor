"""Whether the local agent is on. The user switches it in Settings; `local_agent.enabled`
in the config file is only the default until they do. Which hosts it works for stays in
the config file, because that says what is mounted on the service's machine."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Setting
from modelharbor.config import Settings

KEY = "local_agent"


def enabled(session: Session, cfg: Settings) -> bool:
    # Read the row as it is now: the worker keeps one session across a whole pass.
    row = session.scalars(
        select(Setting).where(Setting.key == KEY).execution_options(populate_existing=True)
    ).first()
    return bool(row.value.get("enabled")) if row is not None else cfg.local_agent.enabled


def set_enabled(session: Session, on: bool) -> None:
    row = session.get(Setting, KEY)
    if row is None:
        session.add(Setting(key=KEY, value={"enabled": on}))
    else:
        row.value = {"enabled": on}
    session.commit()


def hosts(session: Session, cfg: Settings) -> frozenset[str]:
    """Host names the local agent works for; empty when it is off."""
    return cfg.local_agent.all_hosts if enabled(session, cfg) else frozenset()
