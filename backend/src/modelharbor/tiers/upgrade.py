"""One-time changes to a database written by an older version. No file is touched.

Run at every start; each change finds nothing to do once it has been made.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Artifact, Copy, Setting, Tier, TransferJob
from modelharbor.sources.variants import mlx_quant
from modelharbor.tiers import automation as auto_settings
from modelharbor.tiers import roots
from modelharbor.tiers.paths import is_absolute, relative_under, split_root

log = logging.getLogger("modelharbor.upgrade")


def add_enum_values(engine: Engine) -> None:
    """PostgreSQL keeps an enum's values in its type: add the ones a newer version
    declares (the job state `cancelling`). SQLite stores enums as text and needs nothing."""
    if engine.dialect.name != "postgresql":
        return
    from sqlalchemy import Enum as SAEnum
    from sqlalchemy import text

    from modelharbor.db import Base

    seen: set[str] = set()
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            kind = column.type
            if not isinstance(kind, SAEnum) or not kind.name or kind.name in seen:
                continue
            seen.add(kind.name)
            with engine.begin() as conn:
                for value in kind.enums:
                    conn.execute(text(
                        f"ALTER TYPE {kind.name} ADD VALUE IF NOT EXISTS '{value}'"))


def marker_ids(session: Session) -> int:
    """Give every tier without one a random marker id (docs/host-agent.md, "Tier marker")."""
    n = 0
    for tier in session.scalars(select(Tier).where(Tier.marker_id.is_(None))):
        tier.marker_id = str(uuid.uuid4())
        n += 1
    return n


def copy_paths(session: Session) -> int:
    """Store each copy's folder relative to its tier root (step 1). The new value is computed
    from the artifact, as every writer did; the old one is kept only when it does not match,
    and the copy is then marked so no job runs on it. Returns the rows rewritten."""
    n = 0
    for row in session.scalars(select(Copy).where(Copy.path_mismatch.is_not(True))):
        path = row.path or ""
        if path and not is_absolute(path):
            continue  # already relative
        expected = row.artifact.library_folder
        if not path:
            row.path = expected
            n += 1
            continue
        rel = relative_under(row.tier.root or roots.local_path(row.tier, None) or "", path)
        if rel is not None and rel.lower() == expected.lower():
            row.path = expected if rel == expected else rel
            n += 1
        else:
            row.path_mismatch = True
            log.warning("the copy of %s on %s is recorded at %s, which is not %s under the "
                        "tier root: no job runs on it until the tier root is fixed or the "
                        "record removed", row.artifact.label, row.tier.name, path, expected)
    return n


def tier_folders(session: Session) -> int:
    """Tier folders (docs/host-agent.md, "Tier paths"): split each tier's old absolute root
    into its folder (the last part) and the local agent's root (the rest, kept in
    `Tier.local_root`; `local_roots` in harbor.yml overrides it), and clear the old root.
    The model folder, and so the tier marker, staging and every copy's folder, stay where
    they are on disk. A tier with a folder already is left alone, so this runs once per
    tier. Returns the tiers changed."""
    n = 0
    for tier in session.scalars(select(Tier).where(Tier.folder.is_(None))).all():
        local, folder = split_root(tier.root or "")
        tier.folder = folder
        if tier.agent_id is not None and not tier.local_agent and local is not None:
            # The old root was a path on the chosen agent's host, not on this machine: the
            # local agent never opened it, so it is not kept as its root here.
            log.info("tier %s: its host agent works it and Local agent is not ticked, so "
                     "the root %s is not kept as a local root; the agent names its root in "
                     "its agent.yml", tier.name, local)
            local = None
        if tier.local_root is None:
            tier.local_root = local
        if tier.root:
            log.info("tier %s: root %s is now the folder %r under the local root %s",
                     tier.name, tier.root, folder, local)
        tier.root = ""
        n += 1
    return n


def quantization_labels(session: Session) -> int:
    """Bring the stored quantization of MLX and other whole-repo artifacts in line with the
    label the source reports now (issue 19): a repo named ``Model-4bit-DWQ`` was stored as
    ``dwq`` and is now ``4bit-dwq``, and the registry matches variants by that label. Only a
    label that the new one extends is changed; the alias never is. GGUF and local artifacts
    are left alone. Returns the rows rewritten."""
    n = 0
    rows = session.scalars(select(Artifact).where(
        Artifact.format != "gguf", Artifact.source != "local", Artifact.quantization.is_not(None)))
    for art in rows:
        label = mlx_quant(art.repo or "")
        if label and label != art.quantization and label.endswith(f"-{art.quantization}"):
            log.info("%s (%s): quantization label %s is now %s",
                     art.alias, art.repo, art.quantization, label)
            art.quantization = label
            n += 1
    return n


RULE_NAMES = "upgrade.rule_names"  # setting key: the job rules below have been renamed


def rule_names(session: Session) -> int:
    """ADR 0004 renamed two rules (issue 34): the retire rule's jobs, once named `archive`,
    are `retire`, and the `protected` automation rule became the `archive` rule. Carry the
    user's mode for `protected` over to `archive`, and rename the rule on every job written
    before, so open proposals keep matching their rule and a dismissed one stays quiet.
    Jobs are renamed once (a marker setting records it): after that, `archive` is the new
    rule's name. Returns the jobs renamed."""
    row = session.get(Setting, auto_settings.KEY)
    if row is not None and "protected" in row.value:
        value = dict(row.value)
        mode = value.pop("protected")
        if "archive" not in value:
            value["archive"] = mode
            log.info("automation: the protected rule's mode (%s) now applies to the archive "
                     "rule", mode)
        row.value = value
    if session.get(Setting, RULE_NAMES) is not None:
        return 0
    retire = session.execute(update(TransferJob).where(TransferJob.rule == "archive")
                             .values(rule="retire")).rowcount
    archive = session.execute(update(TransferJob).where(TransferJob.rule == "protected")
                              .values(rule="archive")).rowcount
    session.add(Setting(key=RULE_NAMES, value={"done": True}))
    if retire or archive:
        log.info("jobs renamed: %d archive -> retire, %d protected -> archive", retire, archive)
    return (retire or 0) + (archive or 0)


def run(session: Session) -> None:
    marker_ids(session)
    copy_paths(session)      # reads the old root: before tier_folders clears it
    tier_folders(session)
    quantization_labels(session)
    rule_names(session)
    session.commit()
