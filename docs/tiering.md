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
- Changing a role moves nothing by itself, but it changes the storage policy of every artifact assigned to that tier, and the next worker pass acts on it like a new assignment: the assignment rules' transfers are queued at once (for example, artifacts assigned to a tier that becomes the archive tier are retired: copied there if needed, then their other copies removed), and the automation rules propose or queue by their mode.
- A tier's path is written in the style of the system its storage is on (`tiers/paths.py`): a path that starts with a drive letter or two slashes (a network share) is a Windows path and is saved and shown with backslashes; any other path is a POSIX path and is kept as typed.

The rules and guards below name the default tiers: read `mac-ssd` as the serving tier and `nas-archive` as the archive tier.

Budgets are soft limits for weights only; the values below are the template defaults. Engine caches (for example Splash's persistent KV cache) are budgeted separately and are never a tier.

| Tier | Budget | High / low water |
|---|---:|---|
| `mac-ssd` | 300 GB | 90% / 75% |
| `nas-flash` | 800 GB | 90% / 80% |
| `nas-archive` | unset until measured | — |

## Assignment and transfer jobs

Each artifact is assigned to a tier or left on automatic; the storage policy follows from that (serving tier → `pinned`, a ready tier → `nas-only`, archive tier → `archived`, automatic → `cached`). The registry's `storage_policy` places an artifact once, when it is first imported; after that only the user changes the assignment.

A **dependency** has no assignment of its own while a current artifact uses it: it takes the hottest assignment among the artifacts that depend on it, ranked serving tier, automatic, ready tiers by level, archive tier (`catalog/follow.py`). A draft shared by a pinned model and a ready one stays on the serving tier; one used by an automatic model stays automatic, since a demand promotion takes it along. The rule runs after every write to an artifact or a dependency, so every way of assigning ends the same, and a dependency of a dependency follows too. Assigning a dependency directly, or asking to move it, is refused with the models it follows; the Library shows "follows …" in place of its tier choice. A dependency that no current artifact uses is assigned like any other artifact.

Assigning is the approval for moving that artifact. Every worker pass evaluates the assignment rules (1, 5, 7 and 8 below) and queues their actions as transfer jobs at once (`tiers/jobs.py`); they push another artifact off the serving tier to make room only as "Automation" allows. The same pass adds approved move requests and the automation rules that are not off; see "Automation".

- **Assigned hotter**: the artifact is copied to the assigned tier; colder copies stay.
- **Assigned colder**: it is copied, the copy is verified, and only then are hotter copies removed. Until the copy on the assigned tier is verified, every hotter copy stays, the serving copy included, and a copy never reads from a copy the same proposal removes.
- **Waiting**: an action a guard blocks (for example the serving copy is in use, or the tier has no room) is not queued. It is re-checked every `jobs.interval_s` seconds (default 30) and queued when the guard clears.
- **Agents run jobs**: a job waits as `queued` until an agent that works on its tiers takes it. The agent checks the guards again before it starts. Each tier says who does its file work, on the Tiers page: a host agent configured on the Agents page, the built-in **Local agent** (`local_agent` on the tier), which opens the tier's path on the service's own machine, or both, with the local agent as the fallback while the host agent is not connected. The tier's `host` does not decide it. A copy runs on an agent chosen by either tier that reaches both, or on the local agent when both tiers allow it; the local agent takes a job only when every tier it touches allows it. Which agent runs a job, and the fallback: [host-agent.md](host-agent.md). Scans and imports run only on the local agent, on the tiers that have it ticked, so that one checkbox decides everything the service's machine does to a tier's files. A change needs no restart: enabled, the tier's waiting scans and queued jobs start on the next pass; cleared, a running job finishes and nothing else starts there. `local_agent: true` on a tier in the config file sets it when the tiers are first seeded. The local agent runs the same read and write checks on its tiers' roots as a host agent ([host-agent.md](host-agent.md), "Read and write checks"): on its first pass after a tier gets it (or its root changes), then every 30 minutes, skipping a tier while one of its jobs runs there. A failed check is shown on the Agents and Tiers pages, and the jobs that need that access wait with the error as their reason.
- **Copy**: files go to download staging on the destination tier, each is checked against its sha256 and size, and then they are placed in `<tier root>/hf/<owner>/<repo>` (see "Execution"). A failed copy leaves nothing in place; a failed job is retried by the user, not in a loop.
- **Remove**: only the artifact's own files are deleted, and a file that another artifact's copy on the same tier also lists (a projector shared by two quantizations) is kept; emptied folders are pruned up to the tier root.
- A job that is no longer wanted (the assignment changed) is cancelled while queued. A job left running by a stopped service is marked failed at the next start, and its unfinished copy record is cleared so a retry starts clean.

## Rules

Each action carries the name of the rule that made it (in brackets). A worker pass evaluates them in this order: 1, 8, 7, 5, approved move requests ("Move requests"), then 2, 3 and 6 when they are not off, and 4 last when it is not off. Evaluate on the Tiers page runs one trigger: `schedule` runs 1, 8, 7, 3, 5, 6 and 4; `demand` and `idle` run that rule and then 4; `watermark` runs 4; `manual` promotes or demotes the artifacts it names and then runs 4 (with none named, it runs like `schedule`).

1. **Pinned present** (`pinned`): a `pinned` artifact without a verified `mac-ssd` copy → promote it (and its dependencies).
2. **Demand** (`demand`): a `demand` trigger names artifacts (from a workload request or the UI) → promote each, with dependencies, unless `nas-only`. `archived` artifacts need an explicit `manual` trigger.
3. **Idle** (`idle`): a `cached` or superseded artifact on `mac-ssd` unused for `idle_days` (default 14) → demote from `mac-ssd`. Idleness counts from the later of the last use and the time the `mac-ssd` copy was verified, so a fresh promotion gets the full period before it can be demoted; pressure eviction uses the same time for its least-recently-used order.
4. **Pressure** (`pressure`): if `mac-ssd`, after planned promotions, is above high water → demote `cached` artifacts least-recently-used first until below low water. A colder tier above high water only raises a warning.
5. **Retire** (`archive`; `nas-flash` → `nas-archive`): an artifact the user set to `archived` but with no verified archive copy → copy to archive; once that copy is verified, remove its copies on every other tier, the serving copy included. Only the user sets `archived`; no trigger does.
6. **Protected** (`protected`): a `protected` artifact without a verified `nas-archive` copy → copy it to archive, whatever its policy.
7. **Assigned to a ready tier** (`assigned`): an artifact assigned to a ready tier without a verified copy there → copy it from the nearest verified copy, hotter or colder; once that copy is verified → remove its copies on hotter tiers, the serving copy included.
8. **Assigned colder** (`policy`): an artifact assigned to a ready tier or the archive tier that still has a `mac-ssd` copy → remove that copy once the copy on its assigned tier is verified. Rules 5 and 7 make that copy.

A **superseded** artifact is replaced in place on each tier by its newer revision: the new files are verified in download staging, then renamed over the old ones one file at a time (see "Execution"). The in-use guard applies to the swap, so nothing is replaced while an engine profile or workload points to the old artifact.

"Last used" is the last successful inference, not file access time.

### Decided, not built: the archive keeps every artifact

[ADR 0004](adr/0004-archive-keeps-every-artifact.md) changes the rules above. Until it is built, the rules above are what runs. With no archive tier, nothing below applies.

| Part | Changes to |
|---|---|
| Rule 3, idle, and rule 4, pressure | Pressure acts when the serving tier would cross its high-water mark, counting the promotions planned in the same evaluation, and moves least recently used `cached` artifacts off it until it is below low water. Idle moves an artifact unused for `idle_days` the same way. Moving off is: copy to the hottest ready tier with room, unless a ready tier already holds a verified copy, then remove the serving copy once that copy is verified. With no room on a ready tier, the move waits and the tier stays over its mark |
| Rule 5, retire | The archive copy already exists, so retiring removes the working copies. When it does not exist yet, it is made first, as now |
| Rule 6, protected | Replaced by an `archive` rule: any current artifact (dependencies and local artifacts included) without a verified archive copy is copied there from its nearest verified copy. It is an automation rule, `propose` by default, and runs inside the housekeeping window. It orders its copies: protected and local artifacts, then artifacts whose only copy is on the serving tier, then the rest, smallest first |
| Downloads | Any tier is a destination, the archive included (a download there starts the artifact assigned to the archive tier). When a download to another tier verifies, its copy to the archive is queued, approved by the same Download click. The artifact is usable before that copy verifies |
| Superseded | The archive copy is replaced in place like the others. A held artifact refuses another commit (see `CONTEXT.md`, **Held**) |
| Guards | The archive copy is never removed except by Remove model. Protected blocks Remove model only |
| Archive budget | Nothing is removed from the archive to make room; a copy that does not fit waits, and the user is warned past a high-water mark they set |
| Remove model | A user action that deletes every copy and marks the artifact removed (see `CONTEXT.md`, **Remove model**) |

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

## Automation

Rules are evaluated on every worker pass (`jobs.interval_s`). The assignment rules always run. Four rules are the user's to switch, each **off**, **propose** (the default) or **automatic**, in Settings:

| Rule | Does | Reads |
|---|---|---|
| `demand` | Promotes an automatic artifact used at least `demand_uses` times in `demand_days` | Usage reports (`POST /api/usage`; from MCP clients only when the user turned that on, see "Move requests") |
| `idle` | Removes the serving copy of an automatic artifact unused for `idle_days` | `last_used`, or when the serving copy was verified |
| `pressure` | Removes least-recently-used serving copies while the serving tier is above high water | Copy sizes against the tier budget |
| `protected` | Copies a protected artifact to the archive tier | The `protected` flag |

- A rule in **propose** mode leaves a transfer job in state `proposed`. The user approves it (it becomes `queued`) or dismisses it; a dismissed proposal is not raised again for `dismiss_days`. A proposed job nobody wants any more is withdrawn.
- A rule in **automatic** mode queues its jobs: setting the mode is the approval. `idle`, `pressure` and `protected` are housekeeping and start jobs only inside the housekeeping window when one is set; `demand` runs at any time.
- A promotion pushes other artifacts off the serving tier only when `pressure` is automatic and the window is open. Otherwise it waits for room. Those removals follow the promotion they make room for: proposed while it is proposed, queued once it is approved, withdrawn if it is dismissed. The copy then waits until they have run.
- Guards apply to every rule in every mode, and are checked again when the job runs.

The settings are stored in the database (`setting` key `automation`), not the config file; `policy.idle_days` in the config is only the default.

## Move requests

A move request asks for one artifact to be moved to one tier. Every caller uses the same entry point:

| Caller | How | Source |
|---|---|---|
| The user | Library, "Move once" | `ui` |
| A script or service | `POST /api/moves {artifact, tier, assign?, note?}` | `api` |
| An agent | `LocalAgent.request_move(...)`; a host agent posts to `/api/moves` | `agent` |
| An MCP client | `modelharbor-mcp`, tool `request_move` | `mcp` |

- A **one-time move** (`assign: false`) copies the artifact to the tier. If the tier is colder than a tier that holds it, those hotter copies are removed after the new copy verifies. It applies only to automatic artifacts, and never targets the archive tier. Rules may move the artifact again later.
- With `assign: true` the request assigns the artifact to the tier, which lasts.
- Each source has a mode: **automatic** (approved at once), **propose** (waits as `pending` for the user) or **off** (refused). `mcp` defaults to propose because the client is usually a model, and a model does not approve a transfer. The others default to automatic.
- States: `pending`, `approved` (its transfer jobs are running or waiting on a guard), `done`, `cancelled`. An approved request replaces every other open request for the artifact; a request that is still pending replaces only other pending ones, so it cannot undo a move the user approved.

The MCP server is a client of the HTTP API. Tools: `list_tiers`, `list_models`, `request_move`, `list_moves`, `report_usage`. It runs over stdio by default (`modelharbor-mcp`), or `--transport streamable-http`; `MODELHARBOR_URL` says where the service is.

Two switches in Settings, section "MCP clients and the assistant" (`setting` key `mcp_assistant`, `PUT /api/settings/mcp-assistant`), decide what the MCP server may do beyond moves:

- **Notes in the MCP model list** (on by default): `list_models` includes a model's note when it has one. The MCP server reads the switch on every call. No tool takes a note or reaches the artifact update call, so an MCP client reads a note and never writes or clears it.
- **Usage reports from MCP clients** (off by default; user decision 2026-12-11, issue 16): `report_usage` posts `POST /api/usage` with `source: "mcp"` (the other sources are `api`, the default, `agent` and `gateway`). While the switch is off the service refuses such a report (`403`) and records nothing, and the tool, still listed, answers that MCP usage reports are turned off. On, the report counts like any other use, the `demand` rule included, so with `demand` automatic an MCP client can cause a promotion. A database from before the switch behaves as off. The API has no authentication, so `source` is whatever the caller says ([plan](plan.md), "Requester identity"): the switch stops an honest MCP server and is not a security boundary.

## Execution

Each action is a transfer job run by an agent that can reach every tier the job touches (the local agent: the tiers that have it enabled), and whose last checks let it read the tiers the job reads and write the tiers it writes. A copy reads its source and writes its destination; a download, a removal and an import write their tier. A copy runs on the destination tier's agent when that agent also reads the source, otherwise on the source tier's agent when it also writes the destination, otherwise on the local agent; a waiting copy names the tiers, says what each candidate agent lacks, and, when the destination's agent works but does not map the source, says to map the source there (`read_only: true` is enough; [host-agent.md](host-agent.md), "Copying out of the serving tier"):

1. Copy or download into `<tier root>/<downloads.staging_dir>/job<id>` on the destination tier, verify every file's size and sha256 against the lock, place the files in `<tier root>/hf/<owner>/<repo>`, and record the copy as `verified`. Placing is renames only, never a second copy:
   - **The model folder does not exist yet**: the verified files are gathered in a folder inside staging and that folder is renamed to the model folder in one step. An engine sees no folder or the whole artifact.
   - **The model folder exists** (another variant of the repository lives there, or an older revision is being replaced): the folder cannot be swapped whole without touching the other variant's files, so the files are renamed into it one at a time. During those renames an engine reading the folder can see some of the new files beside the old ones. The copy is not `verified` until all are in, and the swap of an older revision waits while that revision is in use.
2. Remove: re-check that the action is still wanted and unblocked, then remove the files and the copy record.
3. A failed or interrupted job leaves only its staging folder (a download's is kept so a retry resumes; a copy's is cleared), and the user retries a failed job. Nothing reaches a model folder before every file is verified. The one exception is a job stopped during the renames into a folder that already exists: the files already renamed stay there under no verified copy record, and a retry of the job renames them all again.
4. A running job says what it is doing (which file it is downloading or copying, verifying, moving the files into place), and its byte count never runs ahead of the files delivered.
5. A job waits, with the reason shown, while the destination lacks room or an older revision in the same folder is in use.

## Importing models already on a tier

Files that reached a tier outside ModelHarbor (another tool's download, a hand copy, a conversion) are brought in in three steps, each with one owner:

1. **Scan** (agent). `POST /api/scans` queues a scan of one tier or all of them. The local agent runs it on a tier that has Local agent ticked; host agents do not scan yet, and no request handler opens a tier's folder. On any other tier the scan is `waiting`, and the local agent takes it up once the tier has it ticked. A scan fails when the tier's folder is not there on the agent's machine. `GET /api/tiers` says for each tier whether an agent works on it (`has_agent`), and the Library offers Scan and Import only where one does. `POST /api/scans/<id>/cancel` cancels a scan that is queued, waiting or running; a running one stops at the next folder and records nothing. The scan lists file names and sizes under the tier root and records each group no copy record covers as a found model. It reads no file content and changes nothing. Skipped: dot-folders (download staging, job temp folders), `manifests/`, `staging/`, files with a partial-download suffix, and a cache's `blobs/` and `refs/`. Recognised layouts: `hf/<owner>/<repo>`, a Hugging Face cache snapshot (`models--<owner>--<repo>/snapshots/<commit>`), `<owner>/<repo>`, a single folder, and loose files in the tier root. A GGUF folder gives one found model per quantization, with shards together and projectors attached. A rescan refreshes the list and drops what is gone.
2. **Match** (service; metadata calls only). A current registry entry for the repository comes first: when every weight file of its lock is on disk under the same name and size, the found model is that entry at its own commit, whatever format label the entry carries and whatever the source's newest commit holds (a provisioning repo downloads with include filters). A repository the user named by hand at another commit wins over the entry. Otherwise the repository the folder names is checked first, at the commit a cache snapshot names, then at its newest commit, then at up to 20 older ones. With no repository in the path, the source is searched by file name, and a hit counts only when its files agree. The user can name the repository and variant by hand, which also accepts a renamed file of the right size. In the Library, Set match finds the repository with Discover's source search (or its `owner/repository` typed in full) and lists its variants in the model page's variant picker, each marked by whether the sizes of its weight files agree with the files found (all, some or none); a variant whose sizes all agree is selected, and a repository with none says so before the user confirms. The revision is optional: left empty, the list is the newest commit's and the match checks the newest commit and then older ones; given, the list is reloaded at that commit, branch or tag (a variant only an older commit has is chosen this way), and the match is checked at it alone. The comparison is the browser's, from the variant list and the found files; `POST /api/found/<id>/match` is unchanged.
3. **Import** (agent). `POST /api/found/<id>/import` attaches to the registry entry the match names, or writes one by Download's rules (the same variant and commit reuses the entry; a newer commit moves the alias; an older one is recorded as superseded) and queues an `import` job. The job hashes every file where it is. A lock file the scan does not list (text and image files: a model card, `merges.txt`) is looked for at its own path. If every hash agrees with the lock, the files are moved into `<tier root>/hf/<owner>/<repo>`, folders left empty are removed, and the copy is `verified`. If one differs, or the job is cancelled, nothing has moved, no copy exists and the found model returns to the list. A failed import is started again from the list, not retried.

A found model with no match is imported as a local artifact (`local/<name>`): the hashes computed during the import become its lock. An import is not held back by the tier budget, since the files are already there; the response warns when the tier ends over its high-water mark. An existing artifact keeps its assignment; a new one starts automatic, or assigned to the archive tier when that is where it was found. The import options let the user choose the assignment, personal use and protected for the artifact an import adds, and the import of several found models applies one set of choices to the artifacts it adds and leaves those already in the registry alone. A match carries the licence the source states, which is shown beside the choices and not interpreted: the user ticks personal use.

Limits: moving the files breaks any other tool that reads them at the old path, so point an engine at the library folder after importing on the serving tier. A cache snapshot's links are replaced by the files they point to, which leaves the rest of that cache (refs, other snapshots sharing a blob) incomplete. Not built: hints from model manifests and GGUF headers, scans and imports by host agents (a `waiting` scan stays so until the tier has Local agent ticked), and trying other commits after a hash mismatch.

Not built: refusing to write under an empty mount point when a share is not mounted.

Acceptance checks (from the handoff): interrupted transfer recovery, missing NAS mount, insufficient space, duplicate revisions, broken snapshot links, dependency completeness, no eviction of loaded or pinned models, verified archive recovery, stable workload after promotion. Phase 0 tests cover the ones the pure engine can.
