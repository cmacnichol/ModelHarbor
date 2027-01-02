"""Catalog schema.

Artifact metadata is kept apart from physical copies (research handoff, Catalog
requirements). One artifact = one exact repo + commit + variant.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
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
from modelharbor.tiers.paths import copy_folder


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
    codec = "codec"   # turns a speech model's output into sound (a vocoder too)
    voice = "voice"   # a ready-made voice file; optional, so a model is served without it
    other = "other"


class TierRole(StrEnum):
    serving = "serving"  # inference reads here and only here
    ready = "ready"      # holds ready copies; a source for promotion
    archive = "archive"  # retention; never served from


TIER_LEVELS = range(1, 11)  # Tier 1 (hottest) .. Tier 10 (coldest)
NOTE_MAX = 4000  # characters in the user's note on an artifact
TAG_MAX = 40     # characters in one of the user's tags
TAGS_MAX = 20    # tags on one artifact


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
    # Before tier folders: the absolute model folder typed in the web UI. Read only by the
    # upgrade (tiers/upgrade.tier_folders), which splits it into `local_root` and `folder`
    # and clears it; nothing else reads or writes it.
    root: Mapped[str] = mapped_column(String(500), default="")
    # The folder that holds the tier's models, relative to each machine's root for the
    # tier, `/` separators, the same on every host (default `models`; empty: the root
    # itself). Each agent names the root (docs/host-agent.md, "Tier paths"). None only
    # until the upgrade has run.
    folder: Mapped[str | None] = mapped_column(String(200))
    # The local agent's root for the tier, kept from the old absolute root at the upgrade.
    # Read-only in the API; `local_roots` in harbor.yml overrides it (tiers/roots.py).
    local_root: Mapped[str | None] = mapped_column(String(500))
    # The service's built-in local agent does this tier's file work, opening its local root
    # joined with `folder` on the service's own machine. Unset: the work waits for an agent.
    local_agent: Mapped[bool] = mapped_column(Boolean, default=False)
    # A host agent configured on the Agents page does this tier's file work. With
    # `local_agent` also set, the local agent is the fallback while that agent is not
    # connected (docs/host-agent.md, "Each tier chooses its agent").
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent.id"))
    # The id written in <root>/.modelharbor-tier: a random UUID, never the database id.
    marker_id: Mapped[str | None] = mapped_column(String(36), default=lambda: str(uuid.uuid4()))
    # A successful serving transfer invalidates each oMLX engine’s last refresh.
    serving_change: Mapped[str | None] = mapped_column(String(32))
    # An agent is making views on this (the serving) tier until then: no job starts there.
    views_claim: Mapped[str | None] = mapped_column(String(32))
    views_until: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    marker_written: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    # The local agent's last read and write checks of `root`: {read, read_why, write,
    # write_why, checked}. None until it first checks (docs/host-agent.md, "Read and write
    # checks"); cleared when the root or the Local agent checkbox changes.
    local_access: Mapped[dict | None] = mapped_column(JSON)
    # The user set this tier read-only for the local agent (Tiers page; issue 32): it scans
    # the tier and copies out of it, and writes nothing there. Host agents: TierReadOnly.
    local_read_only: Mapped[bool] = mapped_column(Boolean, default=False)
    budget_gb: Mapped[float | None] = mapped_column(Float)
    high_water: Mapped[float] = mapped_column(Float, default=0.90)
    low_water: Mapped[float] = mapped_column(Float, default=0.80)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    copies: Mapped[list[Copy]] = relationship(back_populates="tier", order_by="Copy.id")
    agent: Mapped[Agent | None] = relationship(foreign_keys=[agent_id])
    # Host agents the user set this tier read-only for. Written through tiers.store only.
    read_only_rows: Mapped[list[TierReadOnly]] = relationship(
        viewonly=True, order_by="TierReadOnly.agent_id")


class Agent(Base):
    """A host agent configured on the Agents page. It calls the service with its own
    token; the service keeps only the token's sha256 (docs/host-agent.md, "Connection")."""

    __tablename__ = "agent"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    token_sha256: Mapped[str] = mapped_column(String(64), index=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    last_hello: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    last_ping: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    ping_state: Mapped[str | None] = mapped_column(String(20))   # idle | running | stopping
    ping_job_id: Mapped[int | None] = mapped_column()
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    changed: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)  # last active/inactive
    version: Mapped[str | None] = mapped_column(String(40))
    # The commit its build was made from, and why that is not known or not all there is to
    # say (buildinfo.py). Both None: an agent that does not report it.
    commit: Mapped[str | None] = mapped_column(String(40))
    commit_note: Mapped[str | None] = mapped_column(String(100))
    protocol: Mapped[int | None] = mapped_column()
    # Its last hello was refused for its protocol (issue 153): its stored engine reports and
    # the profiles they made are kept but count for nothing until a hello is accepted.
    refused: Mapped[bool | None] = mapped_column(Boolean)
    ops: Mapped[list[str] | None] = mapped_column(JSON)
    os: Mapped[str | None] = mapped_column(String(100))
    # {tier name: {path, present, reached, why, free, total}} as the agent last reported
    tiers: Mapped[dict | None] = mapped_column(JSON)
    engines: Mapped[list[dict] | None] = mapped_column(JSON)  # engines it watches (step 10)
    # The roles the front door behind it knew when it last asked (catalog/serving.py). Only for
    # the Library's reasons. None: it has not asked.
    front_door_roles: Mapped[list[str] | None] = mapped_column(JSON)


class TierReadOnly(Base):
    """The user set one tier read-only for one host agent, in the tier's settings on the
    Tiers page (issue 32). It only narrows: that agent is given scans of the tier and copies
    out of it, never a job that writes there, whatever its agent.yml says; the row never
    makes it a writer (tiers/access.py). Deleting the tier or the agent deletes the row
    (tiers.store.delete_tier, api/agents.py)."""

    __tablename__ = "tier_read_only"

    tier_id: Mapped[int] = mapped_column(ForeignKey("tier.id"), primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agent.id"), primary_key=True)


class StagingCleanup(Base):
    """A staging folder that will not be resumed and that an agent reaching its tier
    deletes. Agents delete only folders on this list (docs/host-agent.md, "Staging")."""

    __tablename__ = "staging_cleanup"
    __table_args__ = (UniqueConstraint("tier_id", "folder"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tier_id: Mapped[int] = mapped_column(ForeignKey("tier.id"))
    folder: Mapped[str] = mapped_column(String(200))  # relative to the tier root
    since: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    tier: Mapped[Tier] = relationship()


class RevisionEvent(Base):
    """One turn as the current revision. A rollback adds another event for the same row."""

    __tablename__ = "revision_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifact.id", ondelete="CASCADE"), index=True
    )
    became_current: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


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
    # The model type its source gives (catalog/artifact_type.py says when it is recorded).
    # Empty: no source read has settled it (a local artifact, not checked yet, or the base
    # model could not be read); "unknown": one did, and found no type.
    model_type: Mapped[str | None] = mapped_column(String(20))
    # The most tokens the model was made for, prompt and answer together, as its own files
    # at the source state it (catalog/context_length.py). 0: they were read and state none.
    # Empty: not read yet, or a local artifact, which has no source to read.
    context_length: Mapped[int | None] = mapped_column()
    # The bytes one more token of one request takes in the KV cache, worked out from the same
    # read (catalog/context_bytes.py). 0: read, and no number is known for such a model.
    context_bytes_per_token: Mapped[int | None] = mapped_column()
    # What a speech model needs beside its own files (catalog/artifact_type.py): "codec",
    # "codec-earlier" or "more". Empty: nothing, or not known.
    sound_needs: Mapped[str | None] = mapped_column(String(20))
    include: Mapped[list[str] | None] = mapped_column(JSON)
    engines: Mapped[list[str]] = mapped_column(JSON, default=list)
    purpose: Mapped[list[str]] = mapped_column(JSON, default=list)

    # Storage policy: the tier the user assigned, or unset for automatic placement.
    assigned_tier_id: Mapped[int | None] = mapped_column(ForeignKey("tier.id"))
    protected: Mapped[bool] = mapped_column(default=False)
    # The user's Download click approved a copy to the archive tier once the download
    # verifies (docs/tiering.md, rule 9). Cleared when the user cancels that copy.
    archive_approved: Mapped[bool | None] = mapped_column(Boolean)
    # Held (the Hold revision checkbox): a download, import or registry import of another
    # commit of this variant is refused. A registry rollback sets the hold too.
    # A new revision never inherits it.
    held: Mapped[bool] = mapped_column(Boolean, default=False)
    # The artifact's folder on every tier, relative to the tier root, when it is not the
    # default hf/<owner>/<repo>: an artifact added as a new alias beside a held one lives in
    # hf/<owner>/<repo>@<short commit>. Stored when the artifact is made, never recomputed,
    # so no copy moves when the layout rule or the hold changes. Unset: the default.
    folder: Mapped[str | None] = mapped_column(String(300))
    # Removed from the library (Remove model, issue 30): when the user confirmed it. Set only
    # by that action (tiers/removal.py); cleared only by a download or import that restores
    # the artifact. While set, the artifact's copies, the archive copy included, are removed
    # by transfer jobs and nothing copies it anywhere. Unset: in the library.
    removed_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    # Compatibility / validation notes (free-form until benchmarks exist)
    validation: Mapped[dict | None] = mapped_column(JSON)
    notes: Mapped[str | None] = mapped_column(String(2000))
    # The note: the user's own text about this model. Nothing but the user writes it.
    user_note: Mapped[str | None] = mapped_column(Text)
    # The user's tags, sorted (catalog/tags.py). Nothing but the user writes them.
    tags: Mapped[list[str] | None] = mapped_column(JSON)
    # The engine types the user marked as not working with it (catalog/engine_support.py).
    # Nothing but the user sets one; a newer revision of the variant starts with them.
    incompatible_engines: Mapped[list[str] | None] = mapped_column(JSON)
    # The engine types the user set as working with it, under the same rules.
    compatible_engines: Mapped[list[str] | None] = mapped_column(JSON)

    last_used: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    # The update check (docs/tiering.md, "Updates"; catalog/updates.py). Unset until the
    # first check. State: current | available | held | retired | error.
    update_state: Mapped[str | None] = mapped_column(String(20))
    update_revision: Mapped[str | None] = mapped_column(String(64))   # the latest commit seen
    update_files: Mapped[list[str] | None] = mapped_column(JSON)       # the paths that changed
    # Separate model files the source has in this variant and the entry does not: each
    # {path, size, parts} (issue 473). They are no update.
    update_others: Mapped[list[dict] | None] = mapped_column(JSON)
    update_error: Mapped[str | None] = mapped_column(String(500))      # the source's reason
    update_checked_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    # The user approved the update this revision came from (a click on Update, Download of
    # another commit, an approved update proposal, or the update rule set to automatic):
    # read by the policy engine's update copies (rule 12). Left set: rule 12 has nothing to
    # do once no tier holds a verified copy of an older revision. Cleared when the user
    # cancels one of those copies.
    update_approved: Mapped[bool | None] = mapped_column(Boolean)
    # Actions the user started, for which the front door may be asked to unload the model
    # (issue 267, tiers/release.py). True only when the user did it: applied the update this
    # revision came from (never the update rule set to automatic), or assigned the model to
    # the archive tier. Empty: not the user, or not known.
    updated_by_user: Mapped[bool | None] = mapped_column(Boolean)
    retired_by_user: Mapped[bool | None] = mapped_column(Boolean)

    superseded_by: Mapped[Artifact | None] = relationship(
        remote_side="Artifact.id", foreign_keys=[superseded_by_id]
    )

    assigned_tier: Mapped[Tier | None] = relationship(foreign_keys=[assigned_tier_id])

    def assign(self, tier: Tier | None, by_user: bool) -> None:
        """Assign to a tier, or None for automatic. `by_user`: the user did it, not a move
        request someone else made, whose copies are then not the user's update either."""
        self.assigned_tier = tier
        if not by_user:
            self.updated_by_user = None
        self.retired_by_user = (by_user and tier is not None
                                and tier.role == TierRole.archive) or None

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
    def library_folder(self) -> str:
        """Where this artifact lives on any tier, relative to the tier root."""
        return self.folder or copy_folder(self.repo)

    @property
    def superseded(self) -> bool:
        return self.superseded_by_id is not None

    @property
    def removed(self) -> bool:
        """Removed from the library by the user (some copies may still be going)."""
        return self.removed_at is not None

    @property
    def label(self) -> str:
        """Unique display name: the alias, or alias@revision for a superseded artifact."""
        return f"{self.alias}@{(self.revision or '?')[:8]}" if self.superseded else self.alias

    @property
    def exact_revision(self) -> str:
        """The name of this exact artifact in the front door's hooks: it never changes and
        no other artifact has it. An artifact without a commit is named by its lock."""
        if self.revision:
            return f"{self.alias}@{self.revision}"
        lock = "\n".join(sorted(f"{f.sha256} {f.path}" for f in self.files))
        return f"{self.alias}@lock-{hashlib.sha256(lock.encode()).hexdigest()}"

    # Ordered by id, the order they were written: PostgreSQL returns rows without ORDER BY
    # in no fixed order (an updated row moves), and downloads fetch files in this order.
    files: Mapped[list[ArtifactFile]] = relationship(
        back_populates="artifact", cascade="all, delete-orphan", order_by="ArtifactFile.id"
    )
    copies: Mapped[list[Copy]] = relationship(
        back_populates="artifact", cascade="all, delete-orphan", order_by="Copy.id"
    )
    dependencies: Mapped[list[Dependency]] = relationship(
        back_populates="artifact",
        cascade="all, delete-orphan",
        foreign_keys="Dependency.artifact_id",
        order_by="Dependency.id",
    )
    # Written by engine reports only (catalog/engine_support.record).
    engine_evidence: Mapped[list[EngineEvidence]] = relationship(
        viewonly=True, order_by="EngineEvidence.engine_type")


class EngineEvidence(Base):
    """An engine of this type reported this exact artifact loaded. Kept without expiry;
    `lock` says which files it was seen for (catalog/engine_support.py)."""

    __tablename__ = "engine_evidence"

    artifact_id: Mapped[int] = mapped_column(
        ForeignKey("artifact.id", ondelete="CASCADE"), primary_key=True)
    engine_type: Mapped[str] = mapped_column(String(40), primary_key=True)
    lock: Mapped[str] = mapped_column(String(64))
    seen: Mapped[dt.datetime] = mapped_column(UTCDateTime)


class ArtifactFile(Base):
    __tablename__ = "artifact_file"
    __table_args__ = (UniqueConstraint("artifact_id", "path"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"))
    path: Mapped[str] = mapped_column(String(500))
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64))
    # The source's git blob id (40 hex characters): the content of a file the source does
    # not hash, for the update check. Unset in a lock written before it was recorded; the
    # update check fills it once from the source at the lock's own commit.
    blob_id: Mapped[str | None] = mapped_column(String(40))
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
    # Unique to this placement, even when a later transfer reuses the same folder.
    discovery_id: Mapped[str | None] = mapped_column(String(32))
    # Set when the stored path is an absolute path that does not match the tier root and
    # the artifact's folder: no job runs on the copy until the user fixes it.
    path_mismatch: Mapped[bool | None] = mapped_column(Boolean)
    # Files this copy still has that its artifact's lock no longer lists, as {path, size}: the
    # projectors the user gave up when choosing one (tiers/projectors.py). Their removal is
    # approved; the list is emptied once an agent has deleted them.
    extra_files: Mapped[list[dict] | None] = mapped_column(JSON)
    # Files of its artifact's lock this copy does not have yet, as {path, size}: those the
    # update check found missing from the entry at its own commit, until a transfer job has
    # added them (tiers/missing_files.py). The copy stays verified. Read through `lacking`.
    missing_files: Mapped[list[dict] | None] = mapped_column(JSON)
    # The views an agent made of this copy's builds (tiers/views.py): None before the first.
    views: Mapped[dict | None] = mapped_column(JSON)

    artifact: Mapped[Artifact] = relationship(back_populates="copies")
    tier: Mapped[Tier] = relationship(back_populates="copies")

    @property
    def lacking(self) -> dict[str, int]:
        """Path -> size of the files in the lock that this copy still lacks. A registry
        import may have taken one out of the lock again: that one is not missing."""
        if not self.missing_files:
            return {}
        lock = {f.path for f in self.artifact.files}
        return {f["path"]: f["size"] for f in self.missing_files if f["path"] in lock}


class EngineProfile(Base):
    """What one engine on a host serves. Agents report which profile is active."""

    __tablename__ = "engine_profile"
    __table_args__ = (UniqueConstraint("host", "engine", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    host: Mapped[str] = mapped_column(String(100))  # the name shown
    # The agent whose engine reports create and update this profile; unset for a profile
    # written by hand, which reports never change.
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent.id"))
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
    cancelling = "cancelling"  # the user cancelled; the agent running it has not stopped yet
    done = "done"
    failed = "failed"        # needs a retry from the user
    cancelled = "cancelled"


OPEN_JOB_STATES = (JobState.queued, JobState.running, JobState.cancelling)
CLAIMED_JOB_STATES = (JobState.running, JobState.cancelling)


class TransferJob(Base):
    """One approved file action for an agent: copy an artifact to a tier, remove a copy, or
    download an artifact from its source to a tier (no source tier)."""

    __tablename__ = "transfer_job"

    id: Mapped[int] = mapped_column(primary_key=True)
    op: Mapped[str] = mapped_column(String(10))  # copy | remove | download | import | trim | repair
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
    # Bytes of unchanged files an update's copy or download left where they were, as the
    # agent's last result said (JobResult.bytes_kept). Empty: none.
    bytes_kept: Mapped[int | None] = mapped_column(BigInteger)
    attempts: Mapped[int] = mapped_column(default=0)
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    started: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    finished: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    # Who runs it and under which claim (docs/host-agent.md, "Claims and leases"). A claim
    # by the local agent has no agent_id.
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent.id"))
    claim_id: Mapped[str | None] = mapped_column(String(16))
    lease_until: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    not_before: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)  # release back-off
    releases: Mapped[int | None] = mapped_column()
    # Automatic retries of this job after temporary failures (tiers/retries.py).
    retries: Mapped[int | None] = mapped_column()
    wait_reason: Mapped[str | None] = mapped_column(String(300))
    staging: Mapped[str | None] = mapped_column(String(200))  # this claim's staging folder
    # Whether this claim can have changed files it guards on the serving tier (issue 276).
    # True: not yet, since the agent asks first and was not told to go ahead; False: it was.
    # Empty: not known (no guard, or an agent that does not say it asks).
    untouched: Mapped[bool | None] = mapped_column(Boolean)
    # An update proposed by the update rule (rule `update`, docs/tiering.md "Updates"): the
    # commit it downloads. It stays on the current artifact, moving no alias, until the user
    # approves it; a dismissed one keeps the commit so that commit is not proposed again.
    revision: Mapped[str | None] = mapped_column(String(64))
    # The lock paths this claim was given, but for a removal: what the copy lacks once it is
    # done follows from them. Empty: not recorded, which counts as every file of the lock.
    files: Mapped[list[str] | None] = mapped_column(JSON)
    # An import that wrote its artifact's registry entry: when the import ends with no copy,
    # the entry goes with the job unless something else uses it (tiers/jobs.drop_import_entry).
    wrote_entry: Mapped[bool | None] = mapped_column(Boolean)
    # Who asked for a requested download (rule `download-request`): api | mcp. An MCP client
    # may withdraw only its own (docs/tiering.md, "Move requests"). Empty: every other job.
    requester: Mapped[str | None] = mapped_column(String(20))

    artifact: Mapped[Artifact] = relationship()
    tier: Mapped[Tier] = relationship(foreign_keys=[tier_id])
    agent: Mapped[Agent | None] = relationship(foreign_keys=[agent_id])
    source_tier: Mapped[Tier | None] = relationship(foreign_keys=[source_tier_id])


class MoveState(StrEnum):
    pending = "pending"      # waits for the user's approval
    approved = "approved"    # being carried out by transfer jobs
    done = "done"
    cancelled = "cancelled"


class MoveRequest(Base):
    """A request to move one artifact to a tier, from the UI, an API client, an agent or an
    MCP client. `assign` makes it a tier assignment; otherwise it is a one-time move. With
    no tier it asks for the artifact to be set back to automatic placement."""

    __tablename__ = "move_request"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"), index=True)
    # None: not a move to a tier but back to automatic placement (`assign` is then True).
    tier_id: Mapped[int | None] = mapped_column(ForeignKey("tier.id"))
    source: Mapped[str] = mapped_column(String(20))  # ui | api | agent | mcp | front_door
    # Exactly which dependencies a front door's prepare needs; other moves bring them all.
    members: Mapped[list[int] | None] = mapped_column(JSON)
    assign: Mapped[bool] = mapped_column(default=False)
    remove_hotter: Mapped[bool] = mapped_column(default=False)
    # An approved one-time move that takes the artifact off the serving tier (issue 329):
    # False while its copy there is to go, True once it has gone and only its dependencies
    # are left. Empty: every other request.
    off_serving: Mapped[bool | None] = mapped_column(Boolean)
    state: Mapped[str] = mapped_column(String(20), default=MoveState.pending.value)
    note: Mapped[str | None] = mapped_column(String(300))    # the requester's reason
    detail: Mapped[str | None] = mapped_column(String(300))  # how it ended
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    # The host agent that asked, for a request made through `POST /api/agent/ready`: only
    # that agent reads it back there. Unset for every other requester.
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent.id"))

    artifact: Mapped[Artifact] = relationship()
    tier: Mapped[Tier | None] = relationship()


class UsageEvent(Base):
    """Last successful inference use (not filesystem access time)."""

    __tablename__ = "usage_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"), index=True)
    engine: Mapped[str] = mapped_column(String(40))
    at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class EngineState(Base):
    """What one engine an agent watches reported last: one row per model it holds.
    A model that matched no copy keeps artifact_id unset and guards the serving tier."""

    __tablename__ = "engine_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent.id"), index=True)  # unset: local
    engine: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(500))      # as the engine named it
    artifact_id: Mapped[int | None] = mapped_column(ForeignKey("artifact.id"))
    loaded: Mapped[bool] = mapped_column(Boolean, default=True)
    busy: Mapped[bool] = mapped_column(Boolean, default=False)
    # The engine names every artifact it uses (Berth): linked drafts it does not name are free.
    # False on a front door's row: a model it did not load, in the engine named by `backend`.
    scoped: Mapped[bool] = mapped_column(Boolean, default=False)
    # The front door this engine is behind, by its name on the same agent (`front_door` in
    # agent.yml): a model both report is one load (tiers/engines.py, reported_twice).
    front_door: Mapped[str | None] = mapped_column(String(60))
    # The engine that really runs the model, where the report shows it; unset: not reported.
    backend: Mapped[str | None] = mapped_column(String(120))
    # A front door keeps this load until the user clears its resident mark there (issue 267).
    resident: Mapped[bool | None] = mapped_column(Boolean)
    seen: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    artifact: Mapped[Artifact | None] = relationship()


class FrontDoorWorkload(Base):
    """One workload a front door reported last (ADR 0007). It names aliases, so it follows
    an alias to a newer revision; the in-use guard resolves them when it reads."""

    __tablename__ = "front_door_workload"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent.id"), index=True)  # unset: local
    engine: Mapped[str] = mapped_column(String(60))  # the front door's name in agent.yml
    name: Mapped[str] = mapped_column(String(100))
    alias: Mapped[str] = mapped_column(String(100))
    draft: Mapped[str | None] = mapped_column(String(100))


class EngineStatus(Base):
    """One engine endpoint an agent watches, as its last report described it: how it is
    reached and whether it answered, plus oMLX refresh state (issues 139 and 203). What is
    loaded is in EngineState; the guard before a serving change reads here only whether the
    engine answered. One row per agent and engine; the local agent's have no agent_id."""

    __tablename__ = "engine_status"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent.id"), index=True)  # unset: local
    engine: Mapped[str] = mapped_column(String(60))
    type: Mapped[str] = mapped_column(String(40))
    url: Mapped[str | None] = mapped_column(String(500))       # where the agent reads it
    ui_url: Mapped[str | None] = mapped_column(String(500))    # its web UI, as configured
    activity: Mapped[str | None] = mapped_column(String(20))   # api | log
    loads: Mapped[str | None] = mapped_column(String(20))      # itself | at-start
    # Its last answer's capability report (tiers/engines.py, capabilities); unset: not known.
    capabilities: Mapped[dict | None] = mapped_column(JSON)
    # A front door's engines by its last answer (tiers/engines.py, _behind); unset: not said.
    behind: Mapped[list[dict] | None] = mapped_column(JSON)
    reachable: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(String(200))     # why it did not answer
    seen: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)  # last report
    # The front door it is behind, by its last report or its agent's list then: set, it is
    # never refreshed from here (tiers/refresh.py).
    front_door: Mapped[str | None] = mapped_column(String(60))
    refresh_approval: Mapped[str | None] = mapped_column(String(32))
    approval_until: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    refresh_claim: Mapped[str | None] = mapped_column(String(32))
    refresh_until: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    discovery_polls: Mapped[int | None] = mapped_column()
    discovered: Mapped[list[str] | None] = mapped_column(JSON)
    refreshed_change: Mapped[str | None] = mapped_column(String(32))
    answered: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)       # last reachable


class UsageHour(Base):
    """Use of one artifact on one engine in one hour (UTC): counts only, never what was
    asked (docs/host-agent.md, step 11)."""

    __tablename__ = "usage_hour"
    __table_args__ = (UniqueConstraint("artifact_id", "engine", "agent", "hour"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifact.id"), index=True)
    engine: Mapped[str] = mapped_column(String(60))
    agent: Mapped[str] = mapped_column(String(60))       # agent name; "local" or "client"
    hour: Mapped[dt.datetime] = mapped_column(UTCDateTime, index=True)
    requests: Mapped[int] = mapped_column(default=0)
    # Those of `requests` that ModelKnots sent to measure the model: no use (modelknots.py).
    tests: Mapped[int] = mapped_column(default=0)
    tokens_in: Mapped[int] = mapped_column(BigInteger, default=0)
    tokens_out: Mapped[int] = mapped_column(BigInteger, default=0)
    seconds_loaded: Mapped[int] = mapped_column(default=0)
    estimated: Mapped[bool] = mapped_column(Boolean, default=False)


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
    # A scan a host agent runs: who claimed it, under which claim and lease, and the pages
    # of found models it has reported so far, in page order (recorded only when the final
    # page arrives).
    # A scan the local agent runs has no agent_id.
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agent.id"))
    claim_id: Mapped[str | None] = mapped_column(String(16))
    lease_until: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    report: Mapped[list[list[dict]] | None] = mapped_column(JSON)  # pages, by number

    tier: Mapped[Tier] = relationship()
    agent: Mapped[Agent | None] = relationship(foreign_keys=[agent_id])


class GgufHeader(Base):
    """What the header of one GGUF file says, kept for good by the file's own hash, so that no
    file is read twice, whatever repository or artifact has it (catalog/gguf_header.py)."""

    __tablename__ = "gguf_header"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    # `general.architecture`. Empty: the file names none, as the later parts of a numbered set.
    architecture: Mapped[str | None] = mapped_column(String(100))
    # The size of its per-layer embedding table. 0: it has none, or its tensor list makes no
    # sense. Empty: that list was not read.
    table_bytes: Mapped[int | None] = mapped_column(BigInteger)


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
    # What the GGUF header says (name, basename, file_type, quantized_by, repos): untrusted
    # text, a match hint only. None for other formats, unreadable headers, and rows a scan
    # recorded before headers were read (a rescan fills it in).
    hint: Mapped[dict | None] = mapped_column(JSON)
    total_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    state: Mapped[str] = mapped_column(String(20), default=FoundState.new.value)
    # Candidates, best first; None until matching has run.
    candidates: Mapped[list[dict] | None] = mapped_column(JSON)
    artifact_id: Mapped[int | None] = mapped_column(ForeignKey("artifact.id"))
    created: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    # After an import failed on a hash mismatch (issue 25): the sha256 of the files as the
    # agent read them, by path under the folder (checked, catalog/found.keep_hashes), and
    # the search for the commit they came from: state (searching, found, none, error), repo,
    # failed (the commit the import was checked against), revision and variant when found,
    # reason. None until such a failure; a rescan that finds other files clears both.
    hashes: Mapped[dict | None] = mapped_column(JSON)
    hash_check: Mapped[dict | None] = mapped_column(JSON)
    # Why the last import of these files failed or was refused, kept here because that
    # import's job goes with the registry entry it wrote. Cleared by the next import.
    import_error: Mapped[str | None] = mapped_column(String(500))

    tier: Mapped[Tier] = relationship()
    artifact: Mapped[Artifact | None] = relationship()
