"""Where a tier is on the service's own machine, for the local agent (docs/host-agent.md,
"Tier paths: the tier names a folder, each agent names its root").

A tier stores only its folder. The local agent's root for it comes from the service's
machine configuration: `local_roots` in harbor.yml, else the root kept in the database when
an older absolute root was split at the upgrade. The model folder it opens is that root
joined with the tier's folder. No I/O.
"""

from __future__ import annotations

from pathlib import Path

from modelharbor.catalog.models import Tier
from modelharbor.config import Settings
from modelharbor.tiers.paths import is_absolute, join_root, split_root, tier_path

HARBOR_YML = "harbor.yml"
DATABASE = "database"


def folder(tier: Tier) -> str:
    """The tier's folder; for a row the upgrade has not reached yet, the last part of its
    old root (what the upgrade will store)."""
    if tier.folder is not None:
        return tier.folder
    return split_root(tier.root or "")[1]


def local_root(tier: Tier, settings: Settings | None) -> str | None:
    """The local agent's root for the tier on this machine, or None."""
    given = (settings.local_roots.get(tier.name) if settings is not None else None) or None
    if given and given.strip():
        return given.strip()
    if tier.local_root:
        return tier.local_root
    if tier.folder is None and tier.root:
        return split_root(tier.root)[0]   # not upgraded yet
    return None


def local_root_from(tier: Tier, settings: Settings | None) -> str | None:
    """Where the local root comes from: HARBOR_YML, DATABASE, or None when there is none."""
    if settings is not None and (settings.local_roots.get(tier.name) or "").strip():
        return HARBOR_YML
    return DATABASE if local_root(tier, settings) is not None else None


def local_path(tier: Tier, settings: Settings | None) -> str | None:
    """The model folder the local agent opens, as text in the root's own style."""
    root = local_root(tier, settings)
    return None if root is None else join_root(root, folder(tier))


def local_folder(tier: Tier, settings: Settings | None) -> Path | None:
    """The model folder the local agent opens: its root joined with the tier's folder."""
    root = local_root(tier, settings)
    if root is None:
        return None
    return Path(root).joinpath(*[p for p in folder(tier).split("/") if p])


def no_root_text(tier: Tier) -> str:
    """Why the local agent does no file work on a tier it has ticked: no root here."""
    return (f"has no root for {tier.name} on this machine: add {tier.name} to `local_roots` "
            "in harbor.yml")


def shown(tier: Tier, relative: str) -> str:
    """A copy's folder as the Library shows it: under the tier's folder, `/` separators,
    the same on every host (each host's root differs). A record from before step 1 that
    still holds an absolute path is shown as it is."""
    if is_absolute(relative):
        return relative
    return tier_path(folder(tier), relative)
