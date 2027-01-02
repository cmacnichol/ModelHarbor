"""Import a provisioning repo's registry (storage/models.yml) and lock (models.lock.json).

Read-only toward the provisioning repo. Upserts artifacts, files and draft dependencies.
Copies are not created here: phase 1 adds them from the flash share's model manifests and
agent reports.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog import artifact_type, limits
from modelharbor.catalog.folders import folder_clash
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Dependency,
    DependencyKind,
    RevisionEvent,
    Tier,
    TierRole,
    utcnow,
)
from modelharbor.sources import splash
from modelharbor.sources.variants import gguf_quant, is_projector, mlx_quant
from modelharbor.tiers.paths import copy_folder


@dataclass
class ImportReport:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    restored_held: list[str] = field(default_factory=list)  # "alias: restored commit"
    unlocked: list[str] = field(default_factory=list)
    superseded: list[str] = field(default_factory=list)  # "alias: old -> new"
    skipped: list[str] = field(default_factory=list)  # held at another commit, with why
    warnings: list[str] = field(default_factory=list)


_POLICY_ROLE: dict[str, str | None] = {
    "pinned": TierRole.serving, "cached": None,
    "nas-only": TierRole.ready, "archived": TierRole.archive,
}


def _quant(entry: dict) -> str | None:
    if entry.get("format") == "gguf":
        for pattern in entry.get("include") or []:
            q = gguf_quant(pattern)
            if q:
                return q
        return None
    return mlx_quant(entry["repo"])


def _included(art: Artifact, include: list[str] | None) -> list[str]:
    """An include list without the projector files the artifact's lock does not have: one it
    was locked with once may have been given up (tiers/projectors.py)."""
    has = {f.path for f in art.files}
    return [p for p in include or [] if p in has or not (
        p.lower().endswith(".gguf") and is_projector(p) and not set("*?[") & set(p))]


def _kept_projector(before: list[str], files: list[dict]) -> list[dict]:
    """A lock's files without the projectors the user gave up: when the alias was locked with
    exactly one (`before`) that this lock still has among several, that one alone. A lock
    never undoes the user's choice; one without the chosen projector is taken as it is, and
    the Library offers the choice again."""
    several = [f["path"] for f in files if is_projector(f["path"])
               and f["path"].lower().endswith(".gguf")]
    if len(before) != 1 or len(several) < 2 or before[0] not in several:
        return files
    return [f for f in files if f["path"] not in several or f["path"] == before[0]]


def _identity_conflict(art: Artifact, entry: dict, lock: dict | None) -> str | None:
    """A reused lock must still describe the same repository and variant."""
    for name, stored, incoming in (
        ("repository", art.repo, entry["repo"]),
        ("lock repository", art.repo, lock.get("repo", art.repo) if lock else art.repo),
        ("format", art.format, entry.get("format", "unknown")),
        ("quantization", art.quantization, _quant(entry)),
        ("include filters", _included(art, art.include), _included(art, entry.get("include"))),
    ):
        if stored != incoming:
            return f"{art.alias}: {name} differs from revision {(art.revision or '?')[:8]}"
    return None


def _blob_id(value: object) -> str | None:
    """A lock's git blob id, when it records one that fits its column; else None (the
    update check fills it from the source)."""
    if isinstance(value, str) and value and len(value) <= limits.size(ArtifactFile.blob_id):
        return value
    return None


def _too_long(alias: str, entry: dict, lk: dict | None) -> limits.TooLong | None:
    """Why an alias cannot be stored: the first name or identifier its registry entry or
    lock gives that is longer than the column that stores it (issue 112). These name and find
    the artifact and its files, so they are refused, never cut (catalog/limits.py); the
    licence and the registry's notes, display text, are cut instead."""
    checks: list[tuple[str, str | None, object]] = [
        ("the alias", alias, Artifact.alias),
        ("the repository name", entry.get("repo"), Artifact.repo),
        ("the format", entry.get("format"), Artifact.format),
        ("the role", entry.get("role"), Artifact.role),
        ("the quantization", _quant(entry), Artifact.quantization),
    ]
    if lk:
        checks.append(("the commit", lk.get("revision"), Artifact.revision))
        for f in lk.get("files", []):
            checks += [("a file name", f.get("path"), ArtifactFile.path),
                       (f"the sha256 of {f.get('path')}", f.get("sha256"), ArtifactFile.sha256)]
    for what, value, column in checks:
        err = limits.problem(what, value if value is None else str(value), column)
        if err is not None:
            return err
    return None


def _current_of(session: Session, art: Artifact) -> Artifact:
    """The alias's current artifact: `art`, or the end of its chain of newer revisions."""
    seen: set[int] = set()
    while art.superseded_by_id is not None and art.id not in seen:
        seen.add(art.id)
        art = session.get(Artifact, art.superseded_by_id) or art
    return art


def _follow_dependencies(session: Session, art: Artifact) -> None:
    """Re-point the links of `art`, current again after being superseded, to the current
    revision of each dependency, as a dependency's supersede re-points the links of the
    artifacts current then (`supersede`, below). One link per dependency, the first by id
    kept; none to `art` itself. A dependency whose current revision is removed stays linked:
    the caller's restore brings it back."""
    keep: dict[int, Dependency] = {}   # current dependency id -> the link that goes there
    for d in sorted(art.dependencies, key=lambda x: x.id):
        target = _current_of(session, d.requires)
        if target.id == art.id or target.id in keep:
            art.dependencies.remove(d)
        else:
            keep[target.id] = d
    session.flush()   # the dropped links go first: one link per artifact and dependency
    for target_id, d in keep.items():
        if d.requires_id != target_id:
            d.requires = session.get(Artifact, target_id)
    session.flush()


def supersede(session: Session, old: Artifact, revived: Artifact | None = None) -> Artifact:
    """Create the alias's new current artifact and mark ``old`` superseded by it. With
    ``revived``, a superseded revision of the same alias (the commit the alias moves to is
    already in the library), that row is current again instead: the UniqueConstraint allows
    one row per alias and commit, and it keeps its own lock, folder and copies.

    The new artifact starts with what the old one had beyond its revision and files: role,
    engines, purpose, personal use, protected, the assigned tier, its folder, its
    dependencies, its model type (a revived row keeps a type of its own) and the user's note,
    tags and engine types (copies: ``old`` keeps its own, read-only from here
    on). Not the hold: a held artifact is never superseded,
    and a hold the user cleared to update stays cleared. Nor what engines loaded: that was
    seen for ``old``. The current
    artifacts that depended on ``old`` depend on the new one from here on, because
    dependencies move with their artifact and a superseded artifact is never promoted. The
    caller then sets the fields it knows better (a registry import sets all of them)."""
    # Preserve undated occurrences from before tracking started, including the
    # previous occurrence of a revision being restored by this very first update.
    for prior in (revived, old):
        if prior is not None and session.scalar(select(RevisionEvent.id).where(
                RevisionEvent.artifact_id == prior.id).limit(1)) is None:
            session.add(RevisionEvent(artifact_id=prior.id, became_current=None))
    # The partial unique index allows one current artifact per alias, so take the old one
    # out of "current" (a temporary self-reference) before the new row is inserted.
    old.superseded_by_id = old.id
    session.flush()
    if revived is None:
        new = Artifact(alias=old.alias, repo=old.repo, format=old.format, folder=old.folder)
        session.add(new)
    else:
        new = revived
        session.add(RevisionEvent(artifact_id=new.id, became_current=utcnow()))
        # Starts as a new row would: an archive copy a Download click approved for it back
        # when it was current is not approved now (the caller approves its own).
        new.superseded_by_id, new.archive_approved = None, None
    # Not the update state either: the new artifact starts unchecked at its own commit, and
    # its update copies (rule 12) are approved by whoever moved the alias (the caller).
    new.update_state = new.update_revision = new.update_error = None
    new.update_others = None
    new.update_files = new.update_checked_at = new.update_approved = None
    new.updated_by_user = None
    new.role, new.protected, new.assigned_tier = old.role, old.protected, old.assigned_tier
    new.retired_by_user = old.retired_by_user
    new.personal_use, new.user_note = old.personal_use, old.user_note
    new.tags = list(old.tags or []) or None
    new.incompatible_engines = list(old.incompatible_engines or []) or None
    new.compatible_engines = list(old.compatible_engines or []) or None
    if new.repo == old.repo:
        artifact_type.inherit(new, old)
        new.sound_needs = old.sound_needs
    new.engines, new.purpose = list(old.engines or []), list(old.purpose or [])
    session.flush()
    old.superseded_by_id = new.id
    session.flush()
    if revived is not None:
        _follow_dependencies(session, new)
    have = {d.requires_id for d in new.dependencies}
    for d in old.dependencies:
        if d.requires_id not in have and d.requires_id != new.id:
            new.dependencies.append(Dependency(requires_id=d.requires_id, kind=d.kind))
    dependents = session.scalars(
        select(Dependency).join(Artifact, Dependency.artifact_id == Artifact.id).where(
            Dependency.requires_id == old.id, Artifact.superseded_by_id.is_(None))
    ).all()
    for d in dependents:
        d.requires = new
    session.flush()
    return new


def _lock(files: list[ArtifactFile]) -> set[tuple[str, int, str | None]]:
    return {(f.path, f.size, f.sha256) for f in files}


def import_registry(session: Session, repo_root: Path) -> ImportReport:
    reg_path = repo_root / "storage" / "models.yml"
    lock_path = repo_root / "storage" / "models.lock.json"
    from modelharbor.catalog.registry import ADDED, ASKED, FOUND  # it imports this module

    registry = yaml.safe_load(reg_path.read_text(encoding="utf-8"))
    lock = json.loads(lock_path.read_text(encoding="utf-8")) if lock_path.exists() else {}
    locked = lock.get("models", {})
    report = ImportReport()

    # Tier each registry storage_policy maps to: the serving tier, the hottest ready tier,
    # the archive tier. "cached" leaves the artifact on automatic placement.
    home: dict[str, Tier] = {}
    for t in session.scalars(select(Tier).order_by(Tier.level.desc())):
        home[t.role] = t
    # Current artifact per alias; superseded ones keep their rows and copies.
    existing = {
        a.alias: a
        for a in session.scalars(select(Artifact).where(Artifact.superseded_by_id.is_(None)))
    }
    too_long: set[str] = set()
    skipped: set[str] = set()   # entries skipped below: a skipped entry changes nothing
    for alias, entry in registry.get("models", {}).items():
        lk = locked.get(alias)
        err = _too_long(alias, entry, lk)
        if err is not None:
            # A name that does not fit its column is never cut: the alias is skipped and
            # reported, like a held or removed one, and the rest of the registry applies.
            report.skipped.append(f"{limits.shown(alias)}: {err}")
            too_long.add(alias)
            skipped.add(alias)
            continue
        art = existing.get(alias)
        had = [f.path for f in art.files if is_projector(f.path)] if art is not None else []
        new_rev = lk.get("revision") if lk else None
        is_new = art is None
        other_model = art is not None and (art.repo, art.format) != (
            entry["repo"], entry.get("format", "unknown"))
        if art is None:
            clash = folder_clash(session, copy_folder(entry["repo"]))
            if clash is not None:
                # Its folder is another artifact's but for case (issue 120): never written.
                report.skipped.append(f"{alias}: {clash}")
                skipped.add(alias)
                continue
            art = Artifact(alias=alias)
            session.add(art)
            existing[alias] = art
            report.created.append(alias)
        elif art.removed:
            # Removed from the library by the user: a registry import never brings it back.
            report.skipped.append(f"{alias}: removed from the library; download it again "
                                  "to restore it")
            skipped.add(alias)
            continue
        elif art.revision and new_rev and art.revision != new_rev and art.held:
            # Held: the alias keeps its revision and every field. Skipped and reported,
            # never added as a new alias on its own: that is the user's choice to make.
            report.skipped.append(
                f"{alias}: held at {art.revision[:8]}; the lock has {new_rev[:8]}. Untick "
                "Hold revision and import again to update it")
            skipped.add(alias)
            continue
        elif art.revision and new_rev and art.revision != new_rev:
            previous = session.scalar(select(Artifact).where(
                Artifact.alias == alias, Artifact.revision == new_rev))
            if previous is not None and previous.removed:
                report.skipped.append(f"{previous.label}: removed from the library; download "
                                      "it again to restore it")
                skipped.add(alias)
                continue
            if previous is not None and (conflict := _identity_conflict(previous, entry, lk)):
                report.skipped.append(conflict)
                skipped.add(alias)
                continue
            if previous is None:
                report.superseded.append(f"{alias}: {art.revision[:8]} -> {new_rev[:8]}")
                art = supersede(session, art)
            else:
                art = supersede(session, art, revived=previous)
                art.held = True  # Do not let automatic updates undo the rollback.
                report.restored_held.append(f"{alias}: {new_rev}")
                # Unlike Download again, registry import cannot restore dependencies
                # removed while this revision was superseded.
                for link in list(art.dependencies):
                    if link.requires.removed:
                        art.dependencies.remove(link)
                        report.warnings.append(
                            f"{alias}: skipped removed dependency {link.requires.label}")
            existing[alias] = art
        elif art.held and (conflict := _identity_conflict(art, entry, lk)):
            report.skipped.append(conflict)
            skipped.add(alias)
            continue
        else:
            report.updated.append(alias)

        if lk and lk.get("repo") != entry["repo"]:
            report.warnings.append(
                f"{alias}: lock repo {lk.get('repo')} != registry {entry['repo']}"
            )
        if other_model:   # the alias was given to another model: the marks were not about it
            art.incompatible_engines = art.compatible_engines = None
            art.context_length = art.context_bytes_per_token = None
        if art.repo != entry["repo"]:   # another repository: its type is not known yet
            art.model_type = art.sound_needs = None
        art.repo = entry["repo"]
        art.format = entry.get("format", "unknown")
        art.role = entry.get("role", "target")
        art.quantization = _quant(entry)
        # Display text: cut to its column, never refused.
        art.license = limits.cut(str(entry["license"]) if entry.get("license") else None,
                                 Artifact.license)
        art.personal_use = bool(entry.get("personal_use", False))
        art.include = entry.get("include")
        art.engines = list(entry.get("engines") or [])
        art.purpose = list(entry.get("purpose") or [])
        art.notes = limits.cut(str(entry["notes"]) if entry.get("notes") else None,
                               Artifact.notes)
        art.validation = entry.get("validation")
        if is_new:
            # The registry's storage_policy only places a new artifact. After that the
            # assigned tier is ModelHarbor's to keep (ADR 0001); an import never moves it.
            policy = entry.get("storage_policy", "nas-only")
            if policy not in _POLICY_ROLE:
                report.warnings.append(f"{alias}: unknown storage_policy {policy}")
            elif _POLICY_ROLE[policy] is not None:
                art.assigned_tier = home.get(_POLICY_ROLE[policy])
                if art.assigned_tier is None:
                    report.warnings.append(
                        f"{alias}: no {_POLICY_ROLE[policy]} tier for storage_policy {policy}"
                    )

        if art.held:
            # A rollback reuses the Library lock. Repeating the import while the
            # revision is held must leave its file list, hashes and sizes intact too.
            continue
        if lk:
            changed = new_rev != art.revision
            art.revision = new_rev
            files = _kept_projector(had, lk.get("files", []))
            dropped = {f["path"] for f in lk.get("files", [])} - {f["path"] for f in files}
            art.total_bytes = lk.get("total_bytes")
            if dropped:
                art.total_bytes = sum(f.get("size") or 0 for f in files)
                report.warnings.append(f"{alias}: kept the projector {had[0]} chosen for it; "
                                       f"not taken from the lock: {', '.join(sorted(dropped))}")
            if changed or _lock(art.files) != {
                    (f["path"], f.get("size") or 0, f.get("sha256")) for f in files}:
                # They were read from other files.
                art.context_length = art.context_bytes_per_token = None
            art.files.clear()
            session.flush()
            if changed:
                session.add(RevisionEvent(artifact_id=art.id, became_current=utcnow()))
            for f in files:
                art.files.append(ArtifactFile(path=f["path"], size=f.get("size") or 0,
                                              sha256=f.get("sha256"),
                                              blob_id=_blob_id(f.get("blob_id"))))
        else:
            report.unlocked.append(alias)
            art.total_bytes = int(entry["expected_gb"] * 1e9) if entry.get("expected_gb") else None

    session.flush()
    # Drafts are dependencies of their targets.
    for alias, entry in registry.get("models", {}).items():
        draft = entry.get("draft")
        if not draft or alias not in existing or alias in skipped:
            continue   # skipped above: its draft link stays as it was too
        if draft in too_long:
            report.warnings.append(f"{alias}: draft {limits.shown(draft)} was skipped "
                                   "(see skipped)")
            continue
        if draft not in existing:
            report.warnings.append(f"{alias}: draft {draft} is not in the registry")
            continue
        art, dep = existing[alias], existing[draft]
        if art.removed:
            continue
        if dep.removed:
            # A model never depends on a removed one: it could not serve, and the removed
            # draft's copies would be held wherever the model has one.
            report.warnings.append(f"{alias}: draft {draft} was removed from the library; "
                                   "download it again to link it")
            continue
        # The draft dependency follows the draft alias to its current artifact.
        for d in list(art.dependencies):
            if (d.kind == DependencyKind.draft and d.requires_id != dep.id
                    # Added by ModelHarbor or by the user, not by the registry: an
                    # entry it made itself says so in its remark (catalog/registry.py).
                    and not (d.requires.notes or "").startswith((ADDED, FOUND, ASKED))
                    and not splash.is_splash_draft(d.requires)):
                art.dependencies.remove(d)
        if not any(d.requires_id == dep.id for d in art.dependencies):
            art.dependencies.append(Dependency(requires_id=dep.id, kind=DependencyKind.draft))

    session.commit()
    return report
