# No registry export to the provisioning repo

ADR 0001 made ModelHarbor's catalog the registry of record and had it export `models.yml` and the lock into the provisioning repo, for two reasons: the provisioning scripts read those files until ModelHarbor's agents replace them, and the Git history was the only offline record of what was locked. Neither reason holds any more, so we decided ModelHarbor does not export the registry. It still owns the registry (ADR 0001 stands on that), and the registry import stays as a one-way, read-only migration of the provisioning repo's entries.

**Clarification (2026-12-16, issue 192).** The user may repeat the registry import, including after a rollback in the provisioning repo. Each run is explicit. There is no background synchronization. See [registry import](../tiering.md#registry-import) for revision handling.

- Download writes the registry entry and lock and runs the download itself, which covers the provisioning repo's download script, the only script that reads the registry.
- The staging and verify scripts read model manifests, not the registry; the host agent replaces them (promotion with a sha256 check).
- Scan and import bring in files that reach a tier any other way (the provisioning repo's download script, a copy by hand, a conversion), so the two can run side by side during the changeover without ModelHarbor writing back.
- The database is authoritative and backed up (ADR 0002), so it is the record of what was locked.

## Considered options

- **Build the export as planned (download-host agent writes uncommitted changes).** Rejected: it keeps a second writable copy of the registry that drifts from the database, and the registry import would read it straight back, so a hand edit there could undo a change made in ModelHarbor. Its only consumer is a script Download replaces.
- **Offer a read-only download of the registry and lock as files.** Not built now; it can be added if an offline copy outside the database backups is wanted.

## Consequences

- The model page no longer shows registry entry text to paste into the provisioning repo.
- A download from ModelHarbor writes no model manifest, so the provisioning repo's staging script cannot stage it; the host agent stages it instead.
- The provisioning repo's download, staging and verify scripts are retired once the host agent has passed its checks on the inference host.
