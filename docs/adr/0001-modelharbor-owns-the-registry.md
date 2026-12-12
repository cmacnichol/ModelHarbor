# ModelHarbor owns the registry; the provisioning repo receives an export

Status: the export is superseded by [ADR 0003](0003-no-registry-export.md) (2026-12-11); ModelHarbor still owns the registry.

The provisioning repo originally held the registry (`storage/models.yml`) and lock (`storage/models.lock.json`) as hand-edited, Git-reviewed files, and ModelHarbor only read them. We decided ModelHarbor's catalog is the registry of record: the model browser adds entries, ModelHarbor resolves locks, and it exports both files into the provisioning repo as a commit for review. A browser that cannot add a model without a hand edit is half a tool, while the Git export keeps the reproducible, reviewable record the provisioning scripts (`hfsync.py`, `stage-model.sh`) depend on until ModelHarbor's agents replace them.

## Considered options

- **Provisioning repo stays the owner; ModelHarbor proposes Git changes.** Rejected: every add, policy change and lock refresh becomes a hand-merged edit, and the catalog can drift from the files between merges.
- **ModelHarbor owns it outright; the provisioning repo stops tracking models.** Rejected for now: the provisioning scripts still read those files, and the Git history is the only offline record of what was locked.

## Consequences

- The registry is authoritative data, so ModelHarbor's database must live somewhere that is backed up, not on the inference host (which holds no authoritative data).
- Hand edits to the exported files in the provisioning repo are overwritten by the next export; change the registry in ModelHarbor.
