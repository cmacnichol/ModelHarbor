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

from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Dependency,
    DependencyKind,
    StoragePolicy,
)
from modelharbor.sources.variants import gguf_quant, mlx_quant


@dataclass
class ImportReport:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unlocked: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _quant(entry: dict) -> str | None:
    if entry.get("format") == "gguf":
        for pattern in entry.get("include") or []:
            q = gguf_quant(pattern)
            if q:
                return q
        return None
    return mlx_quant(entry["repo"])


def import_registry(session: Session, repo_root: Path) -> ImportReport:
    reg_path = repo_root / "storage" / "models.yml"
    lock_path = repo_root / "storage" / "models.lock.json"
    registry = yaml.safe_load(reg_path.read_text(encoding="utf-8"))
    lock = json.loads(lock_path.read_text(encoding="utf-8")) if lock_path.exists() else {}
    locked = lock.get("models", {})
    report = ImportReport()

    existing = {a.alias: a for a in session.scalars(select(Artifact)).all()}
    for alias, entry in registry.get("models", {}).items():
        art = existing.get(alias)
        if art is None:
            art = Artifact(alias=alias)
            session.add(art)
            existing[alias] = art
            report.created.append(alias)
        else:
            report.updated.append(alias)

        lk = locked.get(alias)
        if lk and lk.get("repo") != entry["repo"]:
            report.warnings.append(
                f"{alias}: lock repo {lk.get('repo')} != registry {entry['repo']}"
            )
        art.repo = entry["repo"]
        art.format = entry.get("format", "unknown")
        art.role = entry.get("role", "target")
        art.quantization = _quant(entry)
        art.license = str(entry.get("license")) if entry.get("license") else None
        art.personal_use = bool(entry.get("personal_use", False))
        art.include = entry.get("include")
        art.engines = list(entry.get("engines") or [])
        art.purpose = list(entry.get("purpose") or [])
        art.notes = entry.get("notes")
        art.validation = entry.get("validation")
        try:
            art.storage_policy = StoragePolicy(entry.get("storage_policy", "nas-only"))
        except ValueError:
            report.warnings.append(f"{alias}: unknown storage_policy {entry.get('storage_policy')}")

        if lk:
            art.revision = lk.get("revision")
            art.total_bytes = lk.get("total_bytes")
            art.files.clear()
            session.flush()
            for f in lk.get("files", []):
                art.files.append(ArtifactFile(path=f["path"], size=f.get("size") or 0,
                                              sha256=f.get("sha256")))
        else:
            report.unlocked.append(alias)
            art.total_bytes = int(entry["expected_gb"] * 1e9) if entry.get("expected_gb") else None

    session.flush()
    # Drafts are dependencies of their targets.
    for alias, entry in registry.get("models", {}).items():
        draft = entry.get("draft")
        if not draft:
            continue
        if draft not in existing:
            report.warnings.append(f"{alias}: draft {draft} is not in the registry")
            continue
        art, dep = existing[alias], existing[draft]
        if not any(d.requires_id == dep.id for d in art.dependencies):
            art.dependencies.append(Dependency(requires_id=dep.id, kind=DependencyKind.draft))

    session.commit()
    return report
