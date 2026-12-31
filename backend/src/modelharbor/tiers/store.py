"""User-managed tiers: seeding, validation and changes. See docs/tiering.md, "Tiers"."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    OPEN_SCAN_STATES,
    TIER_LEVELS,
    Agent,
    Artifact,
    Copy,
    CopyState,
    FoundModel,
    MoveRequest,
    MoveState,
    Scan,
    StagingCleanup,
    Tier,
    TierReadOnly,
    TierRole,
    TransferJob,
)
from modelharbor.config import Settings
from modelharbor.tiers.paths import DEFAULT_FOLDER, FolderError, normal_folder, split_root


class TierError(ValueError):
    """A tier change that breaks a rule; `conflict` marks clashes with existing tiers."""

    def __init__(self, message: str, conflict: bool = False):
        super().__init__(message)
        self.conflict = conflict


@dataclass
class TierChange:
    name: str | None = None
    level: int | None = None
    role: str | None = None
    host: str | None = None
    folder: str | None = None       # relative to each machine's root for the tier
    local_agent: bool | None = None
    agent_id: int | None = None     # the host agent that does the tier's file work
    clear_agent: bool = False       # back to the local agent alone, or nobody
    budget_gb: float | None = None
    clear_budget: bool = False
    high_water: float | None = None
    low_water: float | None = None
    swap: bool = False  # moving to a taken level swaps with the tier there
    # Read-only for the local agent, and the full set of host agents the tier is read-only
    # for (issue 32); None leaves each as it is.
    local_read_only: bool | None = None
    read_only_agents: list[int] | None = None


def list_tiers(session: Session) -> list[Tier]:
    return list(session.scalars(select(Tier).order_by(Tier.level)))


def default_tier(tiers: list[Tier]) -> Tier | None:
    """Where a download lands when the user names no tier: the hottest ready tier, or the
    serving tier when no tier is ready (`GET /api/downloads/options`)."""
    ready = [t for t in tiers if t.role == TierRole.ready]
    working = [t for t in tiers if t.role != TierRole.archive]
    return (ready or working or [None])[0]


def seed_from_config(session: Session, settings: Settings) -> int:
    """Create the configured initial tiers when the database has none. Returns the count."""
    if session.scalar(select(func.count()).select_from(Tier)):
        return 0
    explicit = any(t.role == "serving" for t in settings.tiers)
    hottest = min((t.level for t in settings.tiers), default=None)
    for t in settings.tiers:
        # Without an explicit serving tier, the hottest one serves.
        role = t.role or ("serving" if not explicit and t.level == hottest else "ready")
        local_root: str | None = None
        if t.folder is not None:
            folder = normal_folder(t.folder)
        elif t.root:
            local_root, folder = split_root(t.root)   # an old-style root, as the upgrade
        else:
            folder = DEFAULT_FOLDER
        session.add(Tier(name=t.name, level=t.level, role=role, host=t.host, root="",
                         folder=folder, local_root=local_root, local_agent=t.local_agent,
                         budget_gb=t.budget_gb,
                         high_water=t.high_water, low_water=t.low_water))
    session.commit()
    return len(settings.tiers)


def copy_count(session: Session, tier: Tier) -> int:
    """The copies on the tier: not the records of those marked missing, which have no file."""
    query = select(func.count()).select_from(Copy).where(
        Copy.tier_id == tier.id, Copy.state != CopyState.missing)
    return session.scalar(query) or 0


def _check(session: Session, tier: Tier) -> None:
    if not tier.name or not tier.name.strip():
        raise TierError("a tier needs a name")
    if tier.level not in TIER_LEVELS:
        raise TierError("level must be between 1 and 10")
    if not 0 < tier.low_water < tier.high_water <= 1:
        raise TierError("water marks must satisfy 0 < low < high <= 1")
    if tier.budget_gb is not None and tier.budget_gb <= 0:
        raise TierError("budget must be positive, or unset")
    if tier.role not in set(TierRole):
        raise TierError("role must be serving, ready or archive")
    others = [t for t in list_tiers(session) if t.id != tier.id]
    for other in others:
        if other.name == tier.name:
            raise TierError(f"a tier named {tier.name} already exists", conflict=True)
        if other.level == tier.level:
            raise TierError(f"Tier {tier.level} is already {other.name}", conflict=True)
        if other.role == tier.role and tier.role != TierRole.ready:
            raise TierError(f"{other.name} is already the {tier.role} tier", conflict=True)
    # Roles are explicit, but the order must agree with them: promotion copies from a
    # colder tier, and retirement copies to the coldest.
    everyone = [*others, tier]
    for t in everyone:
        if t.role == TierRole.serving and any(o.level < t.level for o in everyone):
            raise TierError(f"{t.name} is the serving tier and must be the hottest; "
                            "change its role first", conflict=True)
        if t.role == TierRole.archive and any(o.level > t.level for o in everyone):
            raise TierError(f"{t.name} is the archive tier and must be the coldest; "
                            "change its role first", conflict=True)


def _folder(text: str) -> str:
    try:
        return normal_folder(text)
    except FolderError as e:
        raise TierError(str(e)) from e


def create_tier(session: Session, change: TierChange) -> Tier:
    tier = Tier(
        name=(change.name or "").strip(), level=change.level or 0,
        role=change.role or TierRole.ready.value, host=change.host or "", root="",
        folder=_folder(DEFAULT_FOLDER if change.folder is None else change.folder),
        local_agent=bool(change.local_agent),
        agent_id=change.agent_id, budget_gb=change.budget_gb,
        high_water=0.90 if change.high_water is None else change.high_water,
        low_water=0.80 if change.low_water is None else change.low_water,
    )
    _check(session, tier)
    session.add(tier)
    session.commit()
    return tier


def _forget_reach(session: Session, name: str, folder: str) -> None:
    """The tier's folder changed: an agent whose last report used another folder no longer
    reaches the tier (issue 154), as if that report had come in now, so no job or scan goes
    to it until its next hello reports the new folder (the next ping asks for one)."""
    for agent in session.scalars(select(Agent)):
        info = (agent.tiers or {}).get(name)
        if not info or not info.get("reached") or info.get("folder") == folder:
            continue
        why = (f"it used the folder {info.get('folder')!r}, and the tier's folder is "
               f"{folder!r}: it uses the new one after its next hello")
        agent.tiers = {**agent.tiers, name: {**info, "reached": False, "why": why}}


def update_tier(session: Session, tier: Tier, change: TierChange) -> Tier:
    """Rename, re-level or re-budget a tier. Copies follow the tier, so renaming is safe.
    The folder changes only while the tier holds no copies: every copy's path is relative to
    it, and agents would look for the marker in the new folder."""
    with session.no_autoflush:
        if change.folder is not None:
            folder = _folder(change.folder)
            if folder != tier.folder:
                n = copy_count(session, tier)
                if n:
                    raise TierError(f"{tier.name} holds {n} copies; its folder changes only "
                                    "while it holds none", conflict=True)
                tier.folder = folder
                tier.marker_written = None   # agents look for the marker in the new folder
                tier.local_access = None
                _forget_reach(session, tier.name, folder)
        old_level = tier.level
        if change.swap and change.level is not None and change.level != old_level:
            other = session.scalar(select(Tier).where(Tier.level == change.level))
            if other is not None and other.id != tier.id:
                other.level = old_level
        for field in ("name", "level", "role", "host", "local_agent", "agent_id",
                      "budget_gb", "high_water", "low_water", "local_read_only"):
            value = getattr(change, field)
            if value is not None:
                setattr(tier, field, value.strip() if isinstance(value, str) else value)
        if change.clear_agent:
            tier.agent_id = None
        if change.clear_budget:
            tier.budget_gb = None
        try:
            _check(session, tier)
        except TierError:
            session.rollback()
            raise
        if change.read_only_agents is not None:
            _set_read_only_agents(session, tier, set(change.read_only_agents))
    session.commit()
    session.refresh(tier)  # read_only_rows is view-only: read it again
    return tier


def _set_read_only_agents(session: Session, tier: Tier, agent_ids: set[int]) -> None:
    """Make `agent_ids` the host agents this tier is read-only for (issue 32)."""
    have = set(session.scalars(select(TierReadOnly.agent_id).where(
        TierReadOnly.tier_id == tier.id)))
    if have - agent_ids:
        session.execute(delete(TierReadOnly).where(
            TierReadOnly.tier_id == tier.id, TierReadOnly.agent_id.in_(have - agent_ids)))
    for agent_id in sorted(agent_ids - have):
        session.add(TierReadOnly(tier_id=tier.id, agent_id=agent_id))


def _check_archive(session: Session, tier: Tier) -> None:
    # A superseded revision has its own artifact id, even under the same alias.
    affected = set(session.scalars(select(Copy.artifact_id).where(
        Copy.tier_id == tier.id, Copy.state != CopyState.missing).with_for_update()))
    if not affected:
        return
    covered = session.scalars(select(Copy.artifact_id).join(Tier).where(
        Tier.role == TierRole.archive.value, Tier.id != tier.id,
        Copy.state == CopyState.verified, Copy.path_mismatch.is_not(True),
    ).with_for_update())
    covered = set(covered)
    for row in session.scalars(select(Copy).where(
            Copy.tier_id == tier.id, Copy.artifact_id.in_(covered))):
        # An archive copy that still lacks files the one here has does not stand for it.
        archived = next(c for c in row.artifact.copies if c.tier_id != tier.id
                        and c.tier.role == TierRole.archive)
        if archived.lacking.keys() - row.lacking.keys():
            covered.discard(row.artifact_id)
    missing = affected.difference(covered)
    if missing:
        raise TierError(f"{len(missing)} of {len(affected)} copies on {tier.name} lack a "
                        "verified copy of the same revision on a separate archive tier",
                        conflict=True)


def delete_tier(session: Session, tier: Tier, *, force: bool = False,
                expected_copies: int | None = None, expected_name: str | None = None) -> None:
    """Forget metadata only. Force Remove also permits archive-backed copies."""
    if force:
        # Serialize confirmation with writes, including changes to the archive role.
        # SQLite ignores FOR UPDATE, so start a write transaction without changing rows.
        if session.get_bind().dialect.name == "sqlite":
            session.execute(update(Tier).where(False).values(name=Tier.name))
        tiers = session.scalars(select(Tier).order_by(Tier.id).with_for_update()
                                .execution_options(populate_existing=True)).all()
        if (tier not in tiers or tier.name != expected_name
                or copy_count(session, tier) != expected_copies):
            raise TierError("tier or copy count changed; refresh and confirm again", conflict=True)
    elif (n := copy_count(session, tier)):
        raise TierError(f"{tier.name} still holds {n} copies; move them first", conflict=True)
    if session.scalar(select(func.count()).select_from(Tier)) == 1:
        raise TierError("at least one tier is required", conflict=True)
    assigned = session.scalar(
        select(func.count()).select_from(Artifact).where(Artifact.assigned_tier_id == tier.id)
    )
    if assigned:
        raise TierError(f"{assigned} models are assigned to {tier.name}; reassign them first",
                        conflict=True)
    on_tier = or_(TransferJob.tier_id == tier.id, TransferJob.source_tier_id == tier.id)
    if session.scalar(select(func.count()).select_from(TransferJob).where(
            on_tier, TransferJob.state.in_(OPEN_JOB_STATES))):
        raise TierError(f"transfer jobs on {tier.name} are under way; wait for them or "
                        "cancel them first", conflict=True)
    if session.scalar(select(func.count()).select_from(Scan).where(
            Scan.tier_id == tier.id, Scan.state.in_(OPEN_SCAN_STATES))):
        raise TierError(f"a scan of {tier.name} is under way; wait for it or cancel it first",
                        conflict=True)
    if session.scalar(select(func.count()).select_from(MoveRequest).where(
            MoveRequest.tier_id == tier.id,
            MoveRequest.state.in_((MoveState.pending.value, MoveState.approved.value)))):
        raise TierError(f"a move request to {tier.name} is open; approve, decline or let it "
                        "finish first", conflict=True)
    if force:
        _check_archive(session, tier)
    session.execute(delete(Copy).where(Copy.tier_id == tier.id))   # not forced: only missing ones
    # What remains refers to the tier only as history: finished jobs, scans and move requests,
    # found models it reported, and staging folders no agent will reach once it is gone; and
    # the read-only settings of its agents.
    session.execute(delete(TransferJob).where(on_tier))
    session.execute(delete(FoundModel).where(FoundModel.tier_id == tier.id))
    session.execute(delete(Scan).where(Scan.tier_id == tier.id))
    session.execute(delete(MoveRequest).where(MoveRequest.tier_id == tier.id))
    session.execute(delete(StagingCleanup).where(StagingCleanup.tier_id == tier.id))
    session.execute(delete(TierReadOnly).where(TierReadOnly.tier_id == tier.id))
    session.delete(tier)
    session.commit()
