# Tiering: policies, triggers, guards

The policy engine (`tiers/policy.py`) is a pure function. It reads catalog state and returns a **proposal**; it never touches a file. Agents execute approved proposals.

```text
evaluate(state, trigger, now) -> Proposal(actions=[...], blocked=[...])
```

## Tiers and budgets

Tiers are managed on the Tiers page (`/api/tiers`): add, rename, remove, and set each to a level from Tier 1 (hottest) to Tier 10 (coldest). Two tiers can swap levels in one step. Levels give the order; each tier also has an explicit role: one **serving tier** (must be the hottest), any number of **ready tiers** (promotion sources), and at most one **archive tier** (must be the coldest). A change that breaks this is refused; to hand a role over, set the current holder to ready first. With no archive tier, nothing is retired and protected artifacts raise a warning; with no serving tier, evaluation is refused.

- `tiers` in `config/harbor.yml` only seeds an empty database; after that the database is the source of truth.
- Copies refer to tiers by id, so renaming a tier is safe.
- A tier can be removed only when it holds no copies, and at least one tier must remain.
- Changing a role moves nothing; the next evaluation proposes the moves.

The rules and guards below name the default tiers: read `mac-ssd` as the serving tier and `nas-archive` as the archive tier.

Budgets are soft limits for weights only; the values below are the template defaults. Engine caches (for example Splash's persistent KV cache) are budgeted separately and are never a tier.

| Tier | Budget | High / low water |
|---|---:|---|
| `mac-ssd` | 300 GB | 90% / 75% |
| `nas-flash` | 800 GB | 90% / 80% |
| `nas-archive` | unset until measured | — |

## Assignment and transfer jobs

Each artifact is assigned to a tier or left on automatic; the storage policy follows from that (serving tier → `pinned`, a ready tier → `nas-only`, archive tier → `archived`, automatic → `cached`). The registry's `storage_policy` places an artifact once, when it is first imported; after that only the user changes the assignment.

Assigning is the approval for moving that artifact. An `assignment` evaluation runs rules 1, 5 and 7 only and its actions are queued as transfer jobs at once (`tiers/jobs.py`); it never evicts another artifact to make room, and idle, pressure and protected actions still wait for manual approval.

- **Assigned hotter**: the artifact is copied to the assigned tier; colder copies stay.
- **Assigned colder**: it is copied, the copy is verified, and only then are hotter copies removed.
- **Waiting**: an action a guard blocks (for example the serving copy is in use, or the tier has no room) is not queued. It is re-checked every `jobs.interval_s` seconds (default 30) and queued when the guard clears.
- **Agents run jobs**: a job waits as `queued` until an agent on the right host takes it. The agent checks the guards again before it starts. The built-in local agent takes a job only when every tier it touches has `local_agent.host` as its host.
- **Copy**: files go to a temp folder on the destination, each is checked against its sha256 and size, then renamed into `<tier root>/hf/<owner>/<repo>`. A failed copy leaves nothing in place; a failed job is retried by the user, not in a loop.
- **Remove**: only the artifact's own files are deleted, so another variant in the same repo folder keeps its files; emptied folders are pruned up to the tier root.
- A job that is no longer wanted (the assignment changed) is cancelled while queued. A job left running by a stopped service is marked failed at the next start.

## Rules, in evaluation order

1. **Pinned present**: a `pinned` artifact without a verified `mac-ssd` copy → promote it (and its dependencies).
2. **Demand**: a `demand` trigger names artifacts (from a workload request or the UI) → promote each, with dependencies, unless `nas-only`. `archived` artifacts need an explicit `manual` trigger.
3. **Idle**: a `cached` artifact on `mac-ssd` unused for `idle_days` (default 14) → demote from `mac-ssd`. Idleness counts from the later of the last use and the time the `mac-ssd` copy was verified, so a fresh promotion gets the full period before it can be demoted; pressure eviction uses the same time for its least-recently-used order.
4. **Pressure**: if a tier, after planned promotions, is above high water → demote `cached` artifacts least-recently-used first until below low water.
5. **Retire** (`nas-flash` → `nas-archive`): an artifact the user set to `archived` but with no verified archive copy → copy to archive; once that copy is verified, remove the flash copy. Only the user sets `archived`; no trigger does.
6. **Protected**: a `protected` artifact without a verified `nas-archive` copy → copy it to archive, whatever its policy.
7. **Assigned to a ready tier**: an artifact assigned to a ready tier without a verified copy there → copy it from the nearest verified copy, hotter or colder; once that copy is verified → remove its copies on hotter tiers.

A **superseded** artifact is replaced in place on each tier by its newer revision: the new files are verified in a temp directory, then swapped in. The in-use guard applies to the swap, so nothing is replaced while an engine profile or workload points to the old artifact.

"Last used" is the last successful inference, not file access time.

## Guards

A guarded action is moved to `blocked` with a reason; it is never silently dropped.

| Guard | Blocks |
|---|---|
| In use | Removing the `mac-ssd` copy of an artifact that is in use (reported loaded, or pointed to by an active engine profile or workload, or a dependency of one). Colder copies of it may still be removed if the other guards allow |
| Transferring | Any action on an artifact with a copy in `transferring` |
| Pinned | Removing the `mac-ssd` copy of a pinned artifact |
| Last verified copy | Removing a copy unless another `verified` copy exists on a colder tier |
| Budget | Promoting when the destination would stay above high water even after allowed demotions |
| Dependency | Removing a dependency (draft, projector) while a dependent artifact stays on that tier |
| Protected | Removing the `nas-archive` copy of a protected artifact |

## Triggers

| Trigger | Fires when | Phase |
|---|---|---|
| `manual` | The user asks in the UI or CLI | 0 |
| `schedule` | Cron expression in config (default nightly 03:00) | 4 |
| `watermark` | An agent reports a tier above high water | 3 |
| `demand` | A workload resolves to an artifact without a `mac-ssd` copy | 4 |
| `idle` | Evaluated by `schedule` | 4 |

## Execution (phase 3)

Each action is a job owned by the agent on the destination host:

1. Lock the artifact (one owner for mutations).
2. Promote: copy to `<tier root>/.harbor-tmp/<job>/`, verify every sha256 against the model manifest, rename into place, report `verified`.
3. Demote: re-check guards at execution time, then remove; report `missing`.
4. A failed or interrupted job leaves only the temp dir, which the next run resumes or clears. A partial directory is never visible to an engine.
5. If the NAS mount is missing, the agent refuses rather than writing under the empty mount point.

Acceptance checks (from the handoff): interrupted transfer recovery, missing NAS mount, insufficient space, duplicate revisions, broken snapshot links, dependency completeness, no eviction of loaded or pinned models, verified archive recovery, stable workload after promotion. Phase 0 tests cover the ones the pure engine can.
