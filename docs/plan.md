# ModelHarbor plan

Source of truth for decisions, status and open questions. Update it in the same change that finishes a task or confirms a fact. Environment-specific facts (hosts, paths, accounts) are kept out of this file; see `CONTEXT.local.md` (gitignored) and [AGENTS.md](../AGENTS.md), "Local context".

Inputs: the [research handoff (2026-12-10)](research/2026-12-10-model-library-handoff.md) and the provisioning repo (its registry, lock, download and staging scripts, and storage budgets). Nothing in this repo has run against the inference host yet.

## Goal

One interface to:

1. **Discover** models on Hugging Face (and later other sources) with an LM Studio–style browser: search, model card, variant list with sizes and a fits-in-memory hint. See [model-browser.md](model-browser.md).
2. **Catalog** every artifact and every copy across the inference host's SSD and the NAS flash and archive shares, with exact revisions and checksums.
3. **Tier** artifacts: promote and demote by storage policy, triggers and guards, with proposals reviewed before execution. See [tiering.md](tiering.md).
4. **Assist** with LLM calls through the LLM gateway: card summaries, variant advice, natural-language search, proposal explanations.

## Decisions

| Topic | Decision | Why |
|---|---|---|
| Build vs adopt | Build a narrow service; reuse `huggingface_hub` for acquisition and engines for loading | The handoff found no tool covering cross-host inventory, three-tier policy and safe eviction together. lmm/mdl/modelmap stay candidates to evaluate before duplicating their features. |
| Backend | Python 3.12+, FastAPI, SQLAlchemy 2 | Matches the provisioning repo's tooling (`huggingface_hub`) |
| Database | SQLite by default (standalone image, tests); the homelab deployment uses the existing PostgreSQL server; tests also run once against a throwaway Postgres container. [ADR 0002](adr/0002-sqlite-default-postgres-in-the-homelab.md) | Standalone needs nothing extra; no SQLite on a network filesystem |
| Frontend | React + TypeScript + Vite, served by the backend in production | Familiar, fast to iterate; no SSR needed |
| Package managers | `uv` (backend), `npm` (frontend) | |
| Registry ownership | ModelHarbor owns the registry and resolves locks; it exports `models.yml` and the lock into the provisioning repo as a commit for review. [ADR 0001](adr/0001-modelharbor-owns-the-registry.md) | A browser that can't add a model is half a tool; the Git export keeps the reviewable record the provisioning scripts use |
| Tier assignment | Each artifact is assigned to a tier or left automatic; this replaces a separately stored storage policy. Assigning approves that artifact's transfers, which run in the background when it is not in use. Assigned hotter keeps colder copies; assigned colder removes hotter copies after verification | One setting instead of two that can disagree; the user's explicit choice is the approval |
| Approval | Five things approve an action: a tier assignment (that artifact's transfers), a click on Download (that download), a click on Import (that import of a found model), an automation rule the user has set to run automatically (that rule's actions), and the user approving a proposed action or a move request. Everything else waits as a proposal | The user's explicit choices are the approvals; nothing else moves a file |
| Automation | Each automation rule (idle, pressure, demand, protected) has a mode the user sets: off, propose or automatic. The default is propose. Rules are evaluated on every worker pass; housekeeping rules can be limited to a time window. [tiering.md](tiering.md), "Automation" | Automation is opt-in per rule, so each can be trusted separately |
| Move requests | Anything may ask for an artifact to be moved to a tier: the UI, an API client, an agent or an MCP client. Each kind of requester has a mode (automatic, propose, off). MCP clients default to propose, because a model must not approve a transfer | One entry point for every caller; the assistant-authority rule still holds |
| In-use guard | An artifact is in use if an engine reports it loaded or an active engine profile or workload points to it, plus its dependencies | Splash cannot report load state and frees memory when idle, so "not in memory" is not "safe to remove" |
| Inference hosts | One inference host in v1; tiers and agents carry a host so a second host is configuration, not a redesign | A second host's runtime (for example LM Studio) is a separate integration |
| Archive tier | Reached only by retirement, which the user chooses; no trigger retires an artifact | Flash has headroom; snapshots on the archive share make automatic shuffling costly |
| Deployment | Homelab: a service on the container cluster behind the reverse proxy with SSO. The Docker image must also run standalone with no external services (database included) | Same image for the homelab and for anyone trying it out |
| Registry export path | The download-host agent writes the exported registry and lock into the provisioning repo checkout as uncommitted changes; the user reviews and commits | The provisioning repo has no remote yet; needs no new credentials |
| Downloads | Download in the browser adds the variant to the registry, resolves the lock and starts the download at once. No check of which internet link is active | User decision; the provisioning repo's own script keeps its primary-link rule |
| Workloads and engine profiles | Initially records only: the inference-host agent reports each engine's active profile, and ModelHarbor shows which workload points where. Applying a change (write the profile, restart the engine) ships later with approval rules | The in-use guard needs active-profile data from day one; writing to the inference host can wait |
| Usage and loaded state | Agents watch their host's engine endpoints over localhost and push loaded state, active profiles and usage events to ModelHarbor (outbound only). For a host without an agent, ModelHarbor can poll an engine endpoint directly | Works wherever ModelHarbor runs; Splash and llama-server activity is only readable locally |
| Standalone file work | The service has a built-in local agent for its own machine (same agent code, mounted volumes), enabled per tier on the Tiers page; a tier without it is left to its host's agent | One container for a standalone install; one code path for file work |
| Access control | No built-in user accounts. Standalone listens on localhost unless an admin token is set, which the UI then asks for. Behind the reverse proxy the UI trusts the proxy's SSO. Each agent has its own revocable token issued by ModelHarbor | Single-user tool; per-host revocation |
| Agent packaging | One Python package with two commands, `modelharbor` and `modelharbor-agent`, installed with `uv tool install`; a LaunchDaemon under the service account on macOS (plist kept in the provisioning repo), a scheduled task or service on Windows | Shared copy/verify/report code; native service managers; containers can't reach the inference host's SSD or localhost engines |
| Assistant route | A local-only gateway route; nothing the assistant sends leaves the LAN. Per-task cloud routes for public-only tasks (card summaries) may come later | Alias names and proposals are private |
| Sources | Hugging Face only in v1. ModelScope is next, added when a wanted model is not on Hugging Face. Ollama's format needs extraction and LM Studio's catalog is mostly Hugging Face repos, so neither is planned | Every registry model comes from Hugging Face; the source interface makes another an addition |
| Protected artifacts | Always keep a verified `nas-archive` copy; a rule proposes it when missing and a guard stops its removal. Scheduled checksum re-checks of that copy come later | Only artifacts that cannot be downloaded again need it |
| New upstream revisions | The alias moves to the new artifact; the old one is superseded and is replaced in place on each tier after the new files verify, never while in use. Library folders keep `<owner>/<repo>` without a revision | Keeps the provisioning repo's layout; the swap is visible, not silent |
| Triggers | Rules are evaluated on every worker pass (`jobs.interval_s`), not by a cron schedule. A rule in propose mode leaves proposed jobs for review; a job no longer wanted is withdrawn. A dismissed proposal is not raised again for `dismiss_days` | One loop for assignments, automation and requests; no scheduler dependency |
| Playground | Low priority: a chat screen to try a model on the inference host before a workload points to it. ModelHarbor does not route client traffic | One front door for clients: the LLM gateway |
| Tier names | `mac-ssd`, `nas-flash`, `nas-archive` | Names say where, not how hot |
| Execution model | Policy engine is pure and only proposes; agents on each host execute approved actions | Transfers run where the bytes are; a web request never copies 50 GB; dry-run first |
| Atomicity | Copy or download to download staging on the destination filesystem, verify sha256, then rename: a new model folder appears in one rename, files joining an existing folder are renamed one at a time ([tiering.md](tiering.md), "Execution") | Cross-filesystem moves are not atomic (handoff, Safe lifecycle) |
| LLM calls | OpenAI-compatible client to the LLM gateway; key from env, never args | Single gateway for all clients |
| Assistant authority | Read and suggest only | A model must not approve deletions or transfers |
| Public repo | Real environment values only in gitignored `CONTEXT.local.md` and `config/harbor.yml`; tracked files use `example.lan` placeholders | The repo is public |

## Phases

| Phase | Scope | Status |
|---|---|---|
| 0. Scaffold | Docs, backend skeleton, HF browser API, catalog schema, policy engine with tests, LLM client, frontend Discover screen | **Done (2026-12-10)** |
| 1. Read-only inventory | Import the registry + lock; scan the flash share's `manifests/` and the archive share; Library screen with the copy matrix; inference-host agent (read-only) reporting loaded state, active engine profiles and usage from its engine endpoints; workload and engine-profile records | Partly built: registry import, Library screen, workload and engine-profile tables, usage reports over the API. Built (2026-12-10): scan, match and import of models already on a tier, run by the local agent ([tiering.md](tiering.md), "Importing models already on a tier"). Not started: model-manifest hints, the inference-host agent, any way to create workloads or engine profiles |
| 2. Downloads | Download in the browser adds to the registry, locks and starts a download job; registry export to the provisioning repo checkout | Download built (2026-12-10), run by the local agent; the download-host agent and the registry export are not started |
| 3. Agents and tiering | `harbor-agent` on the inference host (promote/demote with verify, replaces the staging script) and on the download host (NAS-side retirement); approval of proposals; job progress | Partly built: transfer jobs with progress, the local agent (copy, remove, download), proposed jobs with approve and dismiss. Not started: agents on other hosts |
| 4. Triggers | Automation rules: idle, pressure, demand and protected, each off, proposing or automatic; move requests from the UI, API, agents and MCP; benchmark records | Built (2026-12-10) except benchmark records and watermark reports from measured free space |
| Later | Applying workload and engine-profile changes; playground | Not started |

## Phase 0 checklist

- [x] Repo initialized; research handoff filed under `docs/research/`
- [x] `CONTEXT.md`, `AGENTS.md`, this plan, architecture, browser and tiering specs
- [x] Backend: config, database, catalog models, HF source, quant parser, policy engine, LLM client, API
- [x] Frontend: Discover screen (search, results, card, variants), Library and Tiers screens
- [x] Backend tests and lint pass (`uv run pytest`, `uv run ruff check`) — 2026-12-10
- [x] Frontend builds (`npm run build`) — 2026-12-10
- [x] Smoke test in a browser: live Hugging Face search and detail, registry import (14 artifacts, drafts linked as dependencies), schedule evaluation (pinned promotions blocked: no verified source copy yet) — 2026-12-10
- [x] Published as a public GitHub repo — 2026-12-10
- [x] Environment details moved to gitignored local files; public files use placeholders — 2026-12-10
- [x] Tiers are user-managed: add, remove, rename, Tier 1–10 levels with swapping; config seeds an empty database — 2026-12-10
- [x] Download from the model page: registry entry, lock, download job to a chosen tier, verify in download staging, cancel and retry with resume (issue 1 in the issue tracker) — 2026-12-10 (100 tests)
- [x] Model families (sibling repos that differ only in quantization shown as one model) and a Settings page for the memory budget — 2026-12-10
- [x] Model detail page (`#model/<owner>/<repo>`): capabilities, parameters, context, download options with best fit, library state — 2026-12-10
- [x] Tier assignment with background transfers: assigned tier replaces stored policy, transfer job queue, local agent (copy to temp, sha256, rename; remove), Library tier selector and transfer list — 2026-12-10 (66 tests)
- [x] Review fixes: timestamps are always UTC (idle evaluation crashed on SQLite), idle grace period for fresh promotions, explicit tier roles (serving, ready, archive) — 2026-12-10 (54 tests)
- [x] Code follows the grilling decisions: in-use guard (workloads, active engine profiles, dependencies), protected rule and guard, superseded artifacts with one current artifact per alias — 2026-12-10 (40 tests)

## Open questions

3. **Does an existing tool cover inventory?** Decided: one time-boxed check of mdl and lmm before phase 1 against a fixed list (scans a NAS path, reads model manifests or the HF cache, reports across hosts); build our own scanner if neither passes. The check was not run: our own scanner was built on the user's request (issue 21, 2026-12-10). The check still decides whether cross-host reporting is built or adopted.
5. **Loaded-state source.** Checked from docs (2026-12-10): oMLX reports load state and can unload (`/admin/api/models`, `/admin/api/activity`; field names undocumented). Splash reports none: one model per process, loaded at start, memory freed after `--idle-release` and restored on the next request. llama.cpp router mode is unconfirmed. Hence the in-use guard decision.
6. **Fit threshold.** The GPU wired-memory limit set on the inference host (`iogpu.wired_limit_mb`) decides the browser's "fits" hint (`hardware.memory_budget_gb`).

## Still unverified

- `sources/huggingface.py` was checked live against `huggingface_hub` 2.6.0 only (search with `expand`, `model_info(files_metadata=True)`, README fetch). `mlx-community/Qwen3-8B-4bit` resolved to 4.62 GB, matching the provisioning repo's lock. Gated repos are untested.
- GGUF repos with several projectors (for example F16 and Q8_0 `mmproj`) attach all of them to every variant, which overstates size; pick one projector per variant later.
- Transfer speeds between tiers (handoff numbers are calculations, not measurements).
- Assistant tasks are tested against a mocked gateway only.
- Schema changes: startup adds a newly declared column to an existing database when the column is nullable or has a default (`db.add_missing_columns`; checked once by hand against PostgreSQL 18, 2026-12-11). Any other change (a dropped, renamed or retyped column, a new constraint or index on an existing table) still needs a manual step or a fresh database. Add Alembic before the first such change to data that can't be re-imported; a user's notes are already such data.
- The partial unique index (one current artifact per alias) is tested on SQLite only; the Postgres test run from ADR 0002 does not exist yet.

## Known gaps (review, 2026-12-10)

Not yet built or decided; each needs doing before the phase named.

- **In-use data** (phase 1): no API or agent creates workloads or engine profiles, and nothing reports loaded models, so the in-use guard only sees rows written by hand. Until then an automatic idle or pressure rule can remove the serving copy of a model an engine is using; the colder copy always survives.
- **Usage data**: `last_used` is set only by `POST /api/usage`. Nothing calls it yet (the inference-host agent or the LLM gateway should), so every artifact looks unused and the demand rule never fires on its own.
- **Requester identity**: the API has no authentication, so the `source` of a move request (api, agent, mcp) is whatever the caller says it is.
- **PostgreSQL** (phase 1): no driver dependency, no migrations beyond added columns, no Postgres test run in the suite; SQLite runs with foreign keys off.
- **Packaging** (phase 2): no Dockerfile; config and the built UI are found relative to the source tree, so an installed package finds neither.
- **Access control** (before any non-localhost deployment): the admin token and per-agent tokens are not built.
- **Host agents** (phase 3): only the local agent runs jobs and scans; a job or scan for a tier on another host waits. That includes downloads, so a deployment with the local agent off cannot scan, import or download yet.
- **Registry export and model manifests** (phase 2): a download writes neither; the registry entry text on the model page is the bridge to the provisioning repo's scripts.
- **Registry entries cannot be removed** in the UI; a cancelled download leaves its entry without copies. Jobs are run one at a time, and only a finished job marks a copy verified; copies made outside ModelHarbor come in through scan and import.
- **Measured free space** (phase 3): budgets use catalog arithmetic; agents should report real free space on shared volumes.
- **Policy**: when a dependency sorts before its dependent and both are idle, the dependency is blocked for one run; colder tiers above high water only warn; idle and pressure rules act on the serving tier only, so nothing demotes automatically between ready tiers.
- **Config**: `policy.schedule` is read but unused (rules run on every worker pass).
- **Project hygiene**: no licence file, no CI (tests, lint, leak scan), no frontend tests or lint; Hugging Face calls are uncached and the repo name in the card URL is not validated.

## What changed

| Date | Change |
|---|---|
| 2026-12-10 | Project initialized from the research handoff and the provisioning repo. Introduced Workload (vs Alias), Variant, Copy, Promote/Demote, Proposal and Guard. |
| 2026-12-10 | Grilling round 1: ModelHarbor owns the registry (ADR 0001); manual approval first, rule-based automation later; in-use guard; one inference host in v1; archive by retirement only; playground low priority; time-boxed mdl/lmm check. |
| 2026-12-10 | Grilling rounds 2–3: container-cluster deployment plus a standalone image; SQLite default, PostgreSQL in the homelab (ADR 0002); registry export through the download-host agent; Download starts at once with no link check; workloads and engine profiles as records first; agents watch engine endpoints; triggers queue proposals. |
| 2026-12-10 | Grilling round 4: built-in local agent for standalone installs; no user accounts (localhost or admin token; proxy SSO in the homelab; per-agent tokens); one package with service and agent commands; assistant uses a local-only route. |
| 2026-12-11 | A dependency follows its models (user decision): its assignment is the hottest of the current artifacts that use it (serving, automatic, ready by level, archive), set after every write to an artifact or a dependency; assigning or moving a dependency directly is refused, and the Library shows "follows …" in its place. Found from a nas-only draft of a pinned model, whose serving copy the assignment wanted removed while the dependency guard kept it. Checked against the homelab database after a restart (211 tests). |
| 2026-12-11 | Models the provisioning repo downloaded to the flash share waited with "no verified source": the registry had no copy records for them, and scan and import could not supply them. Fixed: a found model whose weight files agree with a current registry entry's lock is matched to that entry at its own commit (the source's format label and newest commit no longer decide), Import and bulk import attach to it, and lock files a scan never lists (model cards, `merges.txt`, images) no longer refuse the import; the job still hashes them. A waiting copy whose files a scan found says to import them. Checked against a copy of the homelab database: all 14 found folders on the flash share match their entry at the lock's commit; the imports themselves (hashing) not run (207 tests). |
| 2026-12-11 | Notes on Library models (issues 2, 3). Startup adds nullable or defaulted columns that an older database lacks, logs each, and reports a column it cannot add. An artifact has one note, the user's own plain text of up to 4,000 characters, written through the artifact update call (`note`) and from the Library row; writing one changes no assignment and queues nothing, and a superseded artifact's note is read-only. The registry's own `notes` field is a different thing and is untouched. Checked in a browser against a scratch database (205 tests). Not built yet: carrying the note to a newer revision, the model page, the Library filter, MCP and the assistant (issues 4 to 7). |
| 2026-12-11 | Fixed three more findings of the design review (issues 12, 13, 14). An artifact assigned colder keeps its hotter copies, the serving copy included, until the copy on the assigned tier is verified, and a copy never reads from a copy the same proposal removes. Superseding (through Download, Import or a registry import) carries over dependencies, engines, purpose and personal use, and repoints the current artifacts that depended on the old revision. Copy jobs stage in download staging like downloads; a new model folder appears in one rename (194 tests). Not covered: a superseded dependency's copy on the serving tier is no longer held there by its dependents once they point at the new revision. |
| 2026-12-11 | The local agent is enabled per tier, with a Local agent checkbox on the Tiers page (`Tier.local_agent`), with no restart; a tier without it waits for an agent on its host. This replaces the `local_agent` section of the config file (enabled, host, also_hosts) and the switch that was briefly in Settings ([tiering.md](tiering.md), "Agents run jobs"). An existing database starts with every tier unticked. |
| 2026-12-11 | One rule for local file work: scans run only through an agent that works on the tier's host, like transfer jobs. The service no longer scans a folder just because it can open the path (that let a scan succeed where the import after it could never run, and could list the wrong machine's folder under another host's tier). `GET /api/tiers` reports `has_agent`; the Library disables Scan and Import where no agent works. |
| 2026-12-10 | Fixed five findings of the design review (issues 8, 9, 10, 11, 15): a removal keeps files another variant shares; a copy waits while the older revision it replaces is in use; removals that make room for a promotion follow that promotion's approval; an interrupted copy job can be retried; a pending move request no longer cancels an approved one. The policy now reads current copy state on every pass of the worker's long-lived session. |
| 2026-12-10 | Import choices (issue 26): the Library's import options set the assignment, personal use and protected for the artifact an import adds; `POST /api/found/import` takes the same choices and applies them only to artifacts it adds; a match carries the source's licence. Not done from the issue: ticking personal use from the licence, because nothing in ModelHarbor classifies licences. Local import with the choices checked in a browser; the choices for several found models are covered by tests only. |
| 2026-12-10 | Import of models already on a tier (issue 21): `POST /api/scans` lists a tier, found models are matched to a repository, variant and commit, and `POST /api/found/<id>/import` queues an `import` transfer job that hashes the files in place and then moves them into the library layout. Unmatched models import as local artifacts. Changed from the issue as written: files are moved into `hf/<owner>/<repo>` instead of staying where they were (user decision). Registry entry rules moved to `catalog/registry.py`, shared with Download. Checked in a browser against a temporary tier (175 tests). |
| 2026-12-10 | Download progress fixed: large files arrive through the source library's Xet path, which reports written and transferred bytes, and both were counted, so a job showed 100% with files still to fetch. Progress is now capped per file, and a running job states its current step. |
| 2026-12-10 | Review of the code against this plan. Found: no way to approve a proposal, so only assignments and downloads could ever move a file; nothing recorded usage; `policy.schedule` unused; phase statuses and the tiering spec's execution section out of date. Then built: automation rules with modes, proposed jobs with approve and dismiss, usage reports, move requests (`/api/moves`, `LocalAgent.request_move`, the `modelharbor-mcp` server). The approval decision is rewritten: an automation rule set to automatic is an approval. |
| 2026-12-10 | Download built: `POST /api/downloads` writes the registry entry and lock and queues a `download` transfer job to the chosen tier (default: hottest ready tier); the agent fetches into download staging, verifies and renames. A variant already in the registry is reused, which differs from the spec's "conflict" so that imported entries can be downloaded. Checked end to end against the live source with a 12 MB test repo. |
| 2026-12-10 | Sibling repos that differ only in quantization are one search entry and one model page. The memory budget is a saved setting (new `setting` table, `/api/settings`, Settings page) that overrides the config default; automatic detection is still to build. |
| 2026-12-10 | Model detail page replaces Discover's right-hand pane; the source reports parameters, architecture, context length, capabilities and the best-fit variant; `GET /api/catalog/by-repo/<repo>`. |
| 2026-12-10 | Tier assignment: `Artifact.assigned_tier` replaces the stored storage policy (import places new artifacts only); assignment approves its own transfers; `TransferJob` queue; built-in local agent and background worker (`local_agent`, `jobs` in config). |
| 2026-12-10 | Project review. Fixed: naive SQLite timestamps crashed idle evaluation; never-used promotions were demoted at the next schedule run; tier roles were positional and are now explicit (`role` on each tier and in config). Remaining gaps are listed under "Known gaps". |
| 2026-12-10 | Tiers move from config to the database and the Tiers page: user-managed, levels Tier 1–10 replace rank 0–2; copies and preferred tier refer to tiers by id. `tiers` in config seeds an empty database only. |
| 2026-12-10 | Code brought in line: `ArtifactView.loaded` replaced by `in_use` (plus dependency closure); protected rule and guard; `Artifact.superseded_by`, alias is no longer unique; `EngineProfile` records. |
| 2026-12-10 | Grilling round 5: Hugging Face only in v1 (ModelScope next); protected means a guaranteed archive copy; new revisions supersede in place. Grilling complete. |
| 2026-12-10 | Public-repo hygiene: real environment values moved to `CONTEXT.local.md` and `config/harbor.yml` (gitignored). Registry import config is `registry.repo`; the endpoint is now `POST /api/catalog/import/registry`. |
