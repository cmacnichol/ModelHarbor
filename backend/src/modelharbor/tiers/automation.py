"""Automation settings: which rules run on their own, and who may ask for a move.

The user owns these. A rule set to "auto" is the user's approval for that rule's actions; a
rule set to "propose" leaves proposed jobs that wait for approval; "off" is not evaluated.
The update rule set to "auto" still only proposes the update of an embedding model
(tiers/apply_update.py).
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Setting
from modelharbor.tiers.policy import (
    PROJECTOR,
    REDOWNLOAD,
    UPDATE,
    UPDATE_COPY,
    UPDATE_FILES,
)

KEY = "automation"
Mode = Literal["off", "propose", "auto"]
PublicSource = Literal["ui", "api", "agent", "mcp"]
Source = Literal[PublicSource, "front_door"]

# Rules whose actions come from the user's own explicit choice and so are queued at once:
# an assignment (pinned, policy, assigned, retire), an approved move request, the archive
# copy a Download click approved (download), the removals the user's confirmed Remove
# model approved (remove-model), and the copies of an approved update (update-copy, rule 12:
# its approval is the update's), and the removal of the projector files the user's choice of
# one gave up (projector).
APPROVED_RULES = frozenset({"pinned", "policy", "assigned", "retire", "request", "download",
                            "remove-model", UPDATE_COPY, PROJECTOR})
# Rules the user switches: off, propose or automatic.
RULES = ("demand", "idle", "pressure", "archive", UPDATE)
# Rules that tidy up; an "auto" one starts jobs only inside the time window, if one is set.
HOUSEKEEPING = frozenset({"idle", "pressure", "archive", UPDATE})
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Requests(BaseModel):
    """What a move request from each kind of requester does."""

    ui: Mode = "auto"      # the user, in the app
    api: Mode = "auto"     # a script or another service
    agent: Mode = "auto"   # an agent on a host (for example on a model an engine asks for)
    front_door: Mode = "auto"  # the front door prepares a model (Berth, via its host agent)
    mcp: Mode = "propose"  # an MCP client, usually a model: it suggests, the user approves


class Automation(BaseModel):
    demand: Mode = "propose"     # promote a used artifact that is not on the serving tier
    idle: Mode = "propose"       # demote an automatic artifact unused for idle_days
    pressure: Mode = "propose"   # demote least-recently-used when a tier is over high water
    archive: Mode = "propose"    # copy an artifact without an archive copy to the archive tier
    idle_days: int | None = Field(default=None, ge=1, le=3650)  # None: the config default
    demand_uses: int = Field(default=1, ge=1, le=1000)  # uses within demand_days that count
    demand_days: int = Field(default=7, ge=1, le=365)
    # Housekeeping rules start automatic jobs only between these local times ("HH:MM").
    window_start: str | None = None
    window_end: str | None = None
    dismiss_days: int = Field(default=7, ge=0, le=365)  # a dismissed proposal stays quiet
    # Updates (docs/tiering.md, "Updates", rule 11): download a newer commit whose files
    # differ from the lock and replace every copy of the older revision. The one rule that
    # starts automatic (decided 2026-12-13); a settings blob saved before it existed loads
    # with this default.
    update: Mode = "auto"
    # Hours between update checks of one artifact. None: the config default
    # (updates.check_hours); 0: only when asked.
    update_check_hours: float | None = Field(default=None, ge=0, le=8760)
    requests: Requests = Field(default_factory=Requests)

    @field_validator("window_start", "window_end")
    @classmethod
    def _clock(cls, v: str | None) -> str | None:
        if v in (None, ""):
            return None
        if not _CLOCK.match(v):
            raise ValueError("a time is HH:MM, 24-hour")
        return v

    def mode(self, rule: str) -> Mode:
        return getattr(self, rule)

    def enabled(self) -> frozenset[str]:
        """Rules to evaluate: everything not off."""
        return frozenset(r for r in RULES if self.mode(r) != "off")

    def in_window(self, now: dt.datetime | None = None) -> bool:
        """Whether housekeeping jobs may start now. No window, or half a window: always."""
        if not self.window_start or not self.window_end:
            return True
        clock = (now or dt.datetime.now()).strftime("%H:%M")
        if self.window_start <= self.window_end:
            return self.window_start <= clock < self.window_end
        return clock >= self.window_start or clock < self.window_end  # spans midnight

    def decide(self, rule: str, now: dt.datetime | None = None) -> Literal["queue", "propose",
                                                                           "hold"]:
        """What becomes of an action a rule produced. A download in place of a copy
        (`redownload`) is always proposed: no mode, assignment or request approves it."""
        if rule == REDOWNLOAD:
            return "propose"
        if (rule in (UPDATE_COPY, UPDATE_FILES) and self.update == "auto"
                and not self.in_window(now)):
            # The copies of an automatic update wait for the window, as the update does.
            # With the rule not automatic, an update is approved by the user's click or
            # approval, and its copies start at once.
            return "hold"
        # UPDATE_FILES was approved with the entry's missing files (tiers/missing_files.py). It
        # is not one of APPROVED_RULES, so cancelling its job keeps it quiet for dismiss_days.
        if rule in APPROVED_RULES or rule == UPDATE_FILES:
            return "queue"
        if self.mode(rule) != "auto":
            return "propose"
        return "queue" if rule not in HOUSEKEEPING or self.in_window(now) else "hold"

    def may_evict(self, now: dt.datetime | None = None) -> bool:
        """A promotion may push other artifacts out only when pressure runs on its own."""
        return self.pressure == "auto" and self.in_window(now)


def load(session: Session) -> Automation:
    row = session.get(Setting, KEY)
    return Automation(**row.value) if row is not None else Automation()


def save(session: Session, value: Automation) -> Automation:
    row = session.get(Setting, KEY)
    if row is None:
        session.add(Setting(key=KEY, value=value.model_dump()))
    else:
        row.value = value.model_dump()
    session.commit()
    return value
