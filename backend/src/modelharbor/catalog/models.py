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
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    String,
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

    # Policy
    storage_policy: Mapped[StoragePolicy] = mapped_column(
        Enum(StoragePolicy, values_callable=lambda e: [m.value for m in e]),
        default=StoragePolicy.nas_only,
    )
    protected: Mapped[bool] = mapped_column(default=False)
    preferred_tier_id: Mapped[int | None] = mapped_column(
        ForeignKey("tier.id", ondelete="SET NULL")
    )

    # Compatibility / validation notes (free-form until benchmarks exist)
    validation: Mapped[dict | None] = mapped_column(JSON)
    notes: Mapped[str | None] = mapped_column(String(2000))

    last_used: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    superseded_by: Mapped[Artifact | None] = relationship(
        remote_side="Artifact.id", foreign_keys=[superseded_by_id]
    )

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


class UsageEvent(Base):
    """Last successful inference use (not filesystem access time)."""

    __tablename__ = "usage_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"), index=True)
    engine: Mapped[str] = mapped_column(String(40))
    at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
