"""Catalog schema.

Artifact metadata is kept apart from physical copies (research handoff, Catalog
requirements). One artifact = one exact repo + commit + variant.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from modelharbor.db import Base


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class UTCDateTime(TypeDecorator):
    """A timestamp that is always timezone-aware UTC in Python.

    SQLite stores no timezone and returns naive values; comparing those with an aware
    "now" raises. Values are converted to UTC on the way in and marked UTC on the way out.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: dt.datetime | None, dialect) -> dt.datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC)
        return value.astimezone(dt.UTC)

    def process_result_value(self, value: dt.datetime | None, dialect) -> dt.datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC)
        return value.astimezone(dt.UTC)


class StoragePolicy(StrEnum):
    """Derived from an artifact's assigned tier; never stored."""

    pinned = "pinned"
    cached = "cached"
    nas_only = "nas-only"
    archived = "archived"


class CopyState(StrEnum):
    verified = "verified"
    transferring = "transferring"
    partial = "partial"
    missing = "missing"


class DependencyKind(StrEnum):
    draft = "draft"
    projector = "projector"
    tokenizer = "tokenizer"
    adapter = "adapter"
    other = "other"


class TierRole(StrEnum):
    serving = "serving"  # inference reads here and only here
    ready = "ready"      # holds ready copies; a source for promotion
    archive = "archive"  # retention; never served from


TIER_LEVELS = range(1, 11)  # Tier 1 (hottest) .. Tier 10 (coldest)
NOTE_MAX = 4000  # characters in the user's note on an artifact


class Tier(Base):
    """A user-managed storage location with an explicit role and a level for ordering.
    At most one tier is the serving tier (it must be the hottest) and at most one is the
    archive tier (it must be the coldest). Each level holds at most one tier (checked in
    tiers.store, so two tiers can swap levels in one transaction). Everything refers to a
    tier by id, so a rename is safe."""

    __tablename__ = "tier"
    __table_args__ = (CheckConstraint("level BETWEEN 1 AND 10", name="ck_tier_level"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40), unique=True)
    level: Mapped[int] = mapped_column()
    role: Mapped[str] = mapped_column(String(20), default=TierRole.ready.value)
    host: Mapped[str] = mapped_column(String(100))
    root: Mapped[str] = mapped_column(String(500))
    # The service's built-in local agent does this tier's file work, reading `root` as a
    # path on the service's own machine. Unset: the work waits for an agent on `host`.
    local_agent: Mapped[bool] = mapped_column(Boolean, default=False)
    budget_gb: Mapped[float | None] = mapped_column(Float)
    high_water: Mapped[float] = mapped_column(Float, default=0.90)
    low_water: Mapped[float] = mapped_column(Float, default=0.80)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    copies: Mapped[list[Copy]] = relationship(back_populates="tier")


class Artifact(Base):
    """One exact artifact. Several revisions may share an alias; only one is current.

    The current artifact for an alias has ``superseded_by_id`` unset. When the alias moves
    to a newer revision, the old artifact is superseded and keeps its copies until it is
    replaced in place or retired.
    """

    __tablename__ = "artifact"
    __table_args__ = (
        UniqueConstraint("alias", "revision"),
        Index(
            "uq_artifact_current_alias",
            "alias",
            unique=True,
            sqlite_where=text("superseded_by_id IS NULL"),
            postgresql_where=text("superseded_by_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    alias: Mapped[str] = mapped_column(String(100), index=True)
    superseded_by_id: Mapped[int | None] = mapped_column(ForeignKey("artifact.id"))
    source: Mapped[str] = mapped_column(String(40), default="huggingface")
    repo: Mapped[str] = mapped_column(String(200), index=True)
    revision: Mapped[str | None] = mapped_column(String(64))  # 40-char commit once locked
    format: Mapped[str] = mapped_column(String(20))  # mlx | gguf | safetensors | pytorch
    quantization: Mapped[str | None] = mapped_column(String(40))
    role: Mapped[str] = mapped_column(String(20), default="target")
    license: Mapped[str | None] = mapped_column(String(100))
    personal_use: Mapped[bool] = mapped_column(default=False)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger)
    include: Mapped[list[str] | None] = mapped_column(JSON)
    engines: Mapped[list[str]] = mapped_column(JSON, default=list)
    purpose: Mapped[list[str]] = mapped_column(JSON, default=list)

    # Storage policy: the tier the user assigned, or unset for automatic placement.
    assigned_tier_id: Mapped[int | None] = mapped_column(ForeignKey("tier.id"))
    protected: Mapped[bool] = mapped_column(default=False)

    # Compatibility / validation notes (free-form until benchmarks exist)
    validation: Mapped[dict | None] = mapped_column(JSON)
    notes: Mapped[str | None] = mapped_column(String(2000))
    # The note: the user's own text about this model. Nothing but the user writes it.
    user_note: Mapped[str | None] = mapped_column(Text)

    last_used: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    superseded_by: Mapped[Artifact | None] = relationship(
        remote_side="Artifact.id", foreign_keys=[superseded_by_id]
    )

    assigned_tier: Mapped[Tier | None] = relationship(foreign_keys=[assigned_tier_id])

    @property
    def storage_policy(self) -> StoragePolicy:
        """What the assignment means to the policy engine (docs/tiering.md)."""
        if self.assigned_tier is None:
            return StoragePolicy.cached
        return {
            TierRole.serving: StoragePolicy.pinned,
            TierRole.archive: StoragePolicy.archived,
        }.get(self.assigned_tier.role, StoragePolicy.nas_only)

    @property
    def superseded(self) -> bool:
        return self.superseded_by_id is not None

    @property
    def label(self) -> str:
        """Unique display name: the alias, or alias@revision for a superseded artifact."""
        return f"{self.alias}@{(self.revision or '?')[:8]}" if self.superseded else self.alias

    files: Mapped[list[ArtifactFile]] = relationship(
        back_populates="artifact", cascade="all, delete-orphan"
    )
    copies: Mapped[list[Copy]] = relationship(
        back_populates="artifact", cascade="all, delete-orphan"
    )
    dependencies: Mapped[list[Dependency]] = relationship(
        back_populates="artifact",
        cascade="all, delete-orphan",
        foreign_keys="Dependency.artifact_id",
    )


class ArtifactFile(Base):
    __tablename__ = "artifact_file"
    __table_args__ = (UniqueConstraint("artifact_id", "path"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"))
    path: Mapped[str] = mapped_column(String(500))
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64))
    required: Mapped[bool] = mapped_column(default=True)

    artifact: Mapped[Artifact] = relationship(back_populates="files")


class Dependency(Base):
    __tablename__ = "dependency"
    __table_args__ = (UniqueConstraint("artifact_id", "requires_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"))
    requires_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"))
    kind: Mapped[DependencyKind] = mapped_column(
        Enum(DependencyKind, values_callable=lambda e: [m.value for m in e])
    )

    artifact: Mapped[Artifact] = relationship(
        back_populates="dependencies", foreign_keys=[artifact_id]
    )
    requires: Mapped[Artifact] = relationship(foreign_keys=[requires_id])


class Copy(Base):
    """One physical placement of an artifact on a tier."""

    __tablename__ = "copy"
    __table_args__ = (UniqueConstraint("artifact_id", "tier_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"))
    tier_id: Mapped[int] = mapped_column(ForeignKey("tier.id"))
    path: Mapped[str] = mapped_column(String(500))
    state: Mapped[CopyState] = mapped_column(
        Enum(CopyState, values_callable=lambda e: [m.value for m in e])
    )
    bytes: Mapped[int | None] = mapped_column(BigInteger)
    verified_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    artifact: Mapped[Artifact] = relationship(back_populates="copies")
    tier: Mapped[Tier] = relationship(back_populates="copies")


class Workload(Base):
    """A stable name clients ask for, mapped to one artifact and a serving config."""

    __tablename__ = "workload"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"))
    engine: Mapped[str] = mapped_column(String(40))
    profile: Mapped[dict | None] = mapped_column(JSON)
    local_only: Mapped[bool] = mapped_column(default=False)

    artifact: Mapped[Artifact] = relationship()


class EngineProfile(Base):
    """What one engine on a host serves. Agents report which profile is active."""

    __tablename__ = "engine_profile"
    __table_args__ = (UniqueConstraint("host", "engine", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    host: Mapped[str] = mapped_column(String(100))
    engine: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(100))
    artifact_id: Mapped[int | None] = mapped_column(ForeignKey("artifact.id"))
    active: Mapped[bool] = mapped_column(default=False)
    settings: Mapped[dict | None] = mapped_column(JSON)

    artifact: Mapped[Artifact | None] = relationship()


class Setting(Base):
    """A value the user changes at run time (for example the memory budget). Config files
    hold defaults; a row here overrides one."""

    __tablename__ = "setting"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)
    updated: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class JobState(StrEnum):
    proposed = "proposed"    # an automation rule proposes it; waits for the user's approval
    queued = "queued"        # approved; waiting for an agent on the right host
    running = "running"
    done = "done"
    failed = "failed"        # needs a retry from the user
    cancelled = "cancelled"


OPEN_JOB_STATES = (JobState.queued, JobState.running)


class TransferJob(Base):
    """One approved file action for an agent: copy an artifact to a tier, remove a copy, or
    download an artifact from its source to a tier (no source tier)."""

    __tablename__ = "transfer_job"

    id: Mapped[int] = mapped_column(primary_key=True)
    op: Mapped[str] = mapped_column(String(10))  # copy | remove | download
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"), index=True)
    tier_id: Mapped[int] = mapped_column(ForeignKey("tier.id"))
    source_tier_id: Mapped[int | None] = mapped_column(ForeignKey("tier.id"))
    state: Mapped[JobState] = mapped_column(
        Enum(JobState, values_callable=lambda e: [m.value for m in e]), default=JobState.queued
    )
    rule: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str | None] = mapped_column(String(500))  # wait reason, step or error
    bytes_total: Mapped[int] = mapped_column(BigInteger, default=0)
    bytes_done: Mapped[int] = mapped_column(BigInteger, default=0)
    attempts: Mapped[int] = mapped_column(default=0)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    started: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    finished: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    artifact: Mapped[Artifact] = relationship()
    tier: Mapped[Tier] = relationship(foreign_keys=[tier_id])
    source_tier: Mapped[Tier | None] = relationship(foreign_keys=[source_tier_id])


class MoveState(StrEnum):
    pending = "pending"      # waits for the user's approval
    approved = "approved"    # being carried out by transfer jobs
    done = "done"
    cancelled = "cancelled"


class MoveRequest(Base):
    """A request to move one artifact to a tier, from the UI, an API client, an agent or an
    MCP client. `assign` makes it a tier assignment; otherwise it is a one-time move."""

    __tablename__ = "move_request"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"), index=True)
    tier_id: Mapped[int] = mapped_column(ForeignKey("tier.id"))
    source: Mapped[str] = mapped_column(String(20))  # ui | api | agent | mcp
    assign: Mapped[bool] = mapped_column(default=False)
    remove_hotter: Mapped[bool] = mapped_column(default=False)
    state: Mapped[str] = mapped_column(String(20), default=MoveState.pending.value)
    note: Mapped[str | None] = mapped_column(String(300))    # the requester's reason
    detail: Mapped[str | None] = mapped_column(String(300))  # how it ended
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    artifact: Mapped[Artifact] = relationship()
    tier: Mapped[Tier] = relationship()


class UsageEvent(Base):
    """Last successful inference use (not filesystem access time)."""

    __tablename__ = "usage_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"), index=True)
    engine: Mapped[str] = mapped_column(String(40))
    at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class FoundState(StrEnum):
    new = "new"              # reported by a scan; waits for the user
    importing = "importing"  # an import job is hashing and moving it
    imported = "imported"
    ignored = "ignored"


class ScanState(StrEnum):
    queued = "queued"        # asked for; the service has not tried the tier's folder yet
    running = "running"
    waiting = "waiting"      # no agent works on the tier's host; waits for one
    done = "done"
    failed = "failed"
    cancelled = "cancelled"


OPEN_SCAN_STATES = (ScanState.queued.value, ScanState.running.value, ScanState.waiting.value)


class Scan(Base):
    """One request to list the model files on a tier. The service runs it when it can read
    the tier's folder itself, an agent on the tier's host otherwise; it changes no file."""

    __tablename__ = "scan"

    id: Mapped[int] = mapped_column(primary_key=True)
    tier_id: Mapped[int] = mapped_column(ForeignKey("tier.id"))
    state: Mapped[str] = mapped_column(String(20), default=ScanState.queued.value)
    detail: Mapped[str | None] = mapped_column(String(500))
    found: Mapped[int] = mapped_column(default=0)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    tier: Mapped[Tier] = relationship()


class FoundModel(Base):
    """One variant's files on a tier that no copy record covers, as a scan reported them."""

    __tablename__ = "found_model"
    __table_args__ = (UniqueConstraint("tier_id", "path", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tier_id: Mapped[int] = mapped_column(ForeignKey("tier.id"))
    path: Mapped[str] = mapped_column(String(500))  # folder, relative to the tier root
    key: Mapped[str] = mapped_column(String(40))    # quantization token or "default"
    layout: Mapped[str] = mapped_column(String(20))
    format: Mapped[str] = mapped_column(String(20))
    quantization: Mapped[str | None] = mapped_column(String(40))
    repo: Mapped[str | None] = mapped_column(String(200))      # hint from the location
    revision: Mapped[str | None] = mapped_column(String(64))   # hint from the location
    files: Mapped[list[dict]] = mapped_column(JSON, default=list)   # weights, projectors
    extras: Mapped[list[dict]] = mapped_column(JSON, default=list)  # small files beside them
    total_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    state: Mapped[str] = mapped_column(String(20), default=FoundState.new.value)
    # Candidates, best first; None until matching has run.
    candidates: Mapped[list[dict] | None] = mapped_column(JSON)
    artifact_id: Mapped[int | None] = mapped_column(ForeignKey("artifact.id"))
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    tier: Mapped[Tier] = relationship()
    artifact: Mapped[Artifact | None] = relationship()
