# The archive tier keeps a copy of every artifact

Until now the archive tier was reached only by retirement: an artifact got an archive copy when the user retired it or when it was protected, and no trigger wrote to the archive, because the archive share's snapshots made automatic writes costly. We decided instead that, while an archive tier exists, every current artifact keeps a verified copy on it, and the other tiers hold working copies that move as needed. The archive share's snapshots are turned off; keeping the storage safe is the NAS's job, not ModelHarbor's. Decided in a grilling session on 2026-12-11. See [the plan](../plan.md#decisions) for implementation status.

- **Every current artifact**, dependencies and local artifacts included, has a verified archive copy. With no archive tier, nothing changes from the behaviour before this decision.
- **Downloads.** A download goes to any tier, the archive included. Once it verifies, a copy to the archive is queued; clicking Download approves that copy too. The model is usable as soon as its first copy verifies, and the Library shows "not archived yet" until the archive copy verifies. A download straight to the archive starts the artifact assigned to the archive tier.
- **Filling the archive.** An `archive` automation rule (off, propose or automatic; propose by default; housekeeping window) copies any artifact without a verified archive copy to the archive. It replaces the `protected` rule. It proposes the hardest to replace first: protected and local artifacts, then artifacts whose only copy is on the serving tier, then the rest, smallest first.
- **Retire.** Assigning an artifact to the archive tier removes its working copies; its archive copy already exists (when it does not yet, it is made first, as before).
- **Pressure.** When the serving tier would cross its high-water mark (counting the promotions planned in the same evaluation), the pressure rule moves the least recently used automatic artifacts off it: each is copied to a ready tier first (unless one already holds a verified copy), and its serving copy is removed after that copy verifies. The idle rule does the same. Only a retired artifact lives on the archive alone.
- **Protected** now means only that the artifact cannot be removed from the library while the box is ticked.
- **Remove model.** Only the user removes a model from the library: every copy is deleted, the archive copy included, and the artifact is kept, marked removed, with its lock and note, its alias reserved so a later download restores it. It is refused while the artifact is protected, in use or pointed to by a workload. A dependency is removed with the last artifact that uses it. No rule, agent or MCP client can ask for it. The archive copy is never deleted on its own. (Issue 280: projector files the user gave up are removed from its folder; the copy stays, with every file of its lock.)
- **New revisions** replace the archive copy in place, as on every other tier. A **held** artifact (the Hold revision checkbox) keeps its revision: a download, import or registry import of another commit is refused, with "Add as a new alias" offered instead.
- **Archive space.** Nothing is removed from the archive to make room. A copy that does not fit waits with the reason, and the user is warned when the archive passes a high-water mark they set, from the free space agents report.
- **Checksums.** No scheduled re-checks of archive copies; every copy out of the archive hashes what it reads, so a damaged archive copy fails that copy and changes nothing.

## Considered options

- **Keep archive by retirement only (the earlier decision).** Rejected: a model whose source disappears is lost unless it was protected, retiring needs a full copy first, and a model whose only copy is on the serving tier has nowhere safe to go.
- **Archive first: every download lands on the archive and is copied to its tier from there.** Not chosen: it adds an HDD write and read before a model reaches the serving tier. It stays possible per download by choosing the archive as the destination.
- **Delete the archive copy on its own (issue 30 as first written).** Rejected: the rule "every model in the library has an archive copy" would have exceptions the archive rule keeps refilling. Removing the whole model replaces it.
- **Keep old revisions on the archive.** Rejected: the lock pins exact commits, so an old revision can be downloaded again; holding a revision covers the case where an update is unwanted.

## Consequences

- The archive holds the whole library, plus room for downloads in flight; it needs a budget and a high-water warning.
- A copy to the archive is needed even when a download lands on the serving tier, so the inference host's model folder must be readable by an agent that writes the archive (issue 33).
- Moving an automatic artifact off the serving tier needs room on a ready tier; when there is none, the move waits and the serving tier stays above its high-water mark.
- `CONTEXT.md` (Archive tier, Retire, Demote, Storage policy, Protected, Held, Remove), [tiering.md](../tiering.md) and [plan.md](../plan.md) follow this decision.
