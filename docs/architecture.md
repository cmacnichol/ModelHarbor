# Architecture

```mermaid
flowchart LR
  UI[Web UI<br/>Discover · Library · Tiers] --> API
  subgraph Harbor[ModelHarbor service]
    API[FastAPI /api] --> SRC[Sources<br/>Hugging Face]
    API --> CAT[(Catalog<br/>SQLite or PostgreSQL)]
    API --> POL[Policy engine<br/>pure, proposes only]
    API --> AST[Assistant<br/>LLM tasks]
    WRK[Worker pass<br/>assignments · move requests · automation rules] --> POL
    POL --> JOBS[Transfer jobs]
    POL --> CAT
  end
  SRC --> HF[(huggingface.co)]
  AST --> GW[LLM gateway<br/>OpenAI-compatible]
  PR[Provisioning repo<br/>models.yml · lock] -- registry import --> CAT
  AgInf[modelharbor-agent on inference host] -- claim approved jobs, report copies and engines --> API
  AgDl[modelharbor-agent on download host] -- claim approved jobs, report copies --> API
  AgInf --> SSD[(mac-ssd)]
  AgInf -. read .-> FLASH[(nas-flash)]
  AgDl --> FLASH
  AgDl --> ARCH[(nas-archive)]
  AgInf -. watch loaded models and usage .-> ENG[Engines]
```

## Modules (`backend/src/modelharbor/`)

| Module | Owns | Phase |
|---|---|---|
| `config.py` | Settings from `MODELHARBOR_*` env and `config/harbor.yml` (initial tiers, registry path, LLM endpoint); values saved in Settings override some of them ("Deployment") | 0 |
| `db.py`, `catalog/models.py` | Engine (SQLite by default with foreign keys enforced, or PostgreSQL through psycopg 3; a foreign-key check at start whose count `/api/health` reports), and the catalog schema: Tier, Agent, StagingCleanup, Artifact, ArtifactFile, Dependency, Copy, EngineProfile, EngineState, Setting, TransferJob, MoveRequest, UsageEvent, UsageHour, Scan, FoundModel | 0 |
| `schema.py`, `migrations/` | The schema's version and the migrations that bring a database to it ("Schema version") | 2 |
| `to_postgres.py` | `modelharbor-to-postgres`: copy an SQLite database into an empty PostgreSQL one ([guide](guides/backup.md#from-sqlite-to-postgresql)) | 2 |
| `catalog/importer.py` | Import the provisioning repo's registry + lock into the catalog | 0 (registry/lock), 1 (NAS manifests) |
| `catalog/registry.py` | Registry entry rules shared by Download and Import: one entry per variant, one current artifact per alias, superseding | 2 |
| `catalog/found.py`, `catalog/match.py` | Found models: record scan results, match them to a repository, variant and commit (metadata calls only) | 1 |
| `catalog/drafts.py`, `sources/splash.py` | A model's Splash draft: the family table, matching, linking and downloading | 2 |
| `catalog/context_length.py` | The context length of artifacts with a source and the memory each token of it takes, read from their own files there, for the inventory | Later |
| `catalog/context_bytes.py` | That memory worked out from a GGUF file's metadata or a `config.json`, for the architectures known to fit the formula (pure) | Later |
| `catalog/gguf_header.py`, `catalog/on_demand.py` | The part of a GGUF model that llama.cpp reads from its file as needed: the rule and the headers kept by file hash; the fit on a model page and the number in the inventory | Later |
| `catalog/codecs.py`, `sources/speech_parts.py` | A speech model's codec: the family table, linking and downloading it with the model, and the labels in Discover | 2 |
| `catalog/speech_files.py` | Linking a codec or voice file to the speech models that use it | Later |
| `catalog/serving.py` | What the front door may serve, by alias: files per role, required dependencies, matching drafts, exact revisions | Later |
| `sources/` | `Source` protocol; `huggingface.py` search, card, file listing; `variants.py` groups files into variants and parses quantization | 0 |
| `tiers/store.py` | User-managed tiers: seed from config, add, rename, re-level (Tier 1–10, swap), remove | 0 |
| `tiers/policy.py` | Pure `evaluate(tiers, artifacts, trigger) -> Proposal` with guards | 0 |
| `tiers/automation.py` | Automation settings: a mode per rule and per kind of move requester, the housekeeping window | 4 |
| `tiers/moves.py` | Move requests: accept, approve, cancel, settle | 4 |
| `mcp_server.py` | `modelharbor-mcp`: MCP tools over the HTTP API (read the library, tiers, agents, engines, workloads, jobs, transfer statistics, automation modes, the Evaluate proposal and the source; request a move, automatic placement or a download, and withdraw such a request; report usage; set engine types, notes, tags, Hold revision and Protected; link codecs and voice files; check for updates); over HTTP, its client token check | 4 |
| `modelknots.py` | What is read from ModelKnots: the latest results for a model's page, and which requests were its tests and so no use ([host-agent.md](host-agent.md), step 11) | 4 |
| `buildinfo.py` | The version and commit this build reports ("Version and commit") | 4 |
| `listen.py` | Which listen addresses are loopback, and the start-up refusal, shared by `modelharbor` and `modelharbor-mcp`; reading `Host` and `Origin` values | 2 |
| `llm/` | OpenAI-compatible client and assistant tasks with fixed prompts and JSON output | 0 |
| `api/` | HTTP routes | 0 |
| `tiers/jobs.py` | Transfer jobs: propose or queue the actions assignments, move requests and automation rules call for; approve, cancel, retry; queue downloads, and propose requested ones | 0, 2, 4 |
| `tiers/reuse.py` | Which files an update keeps from the older revision it replaces, read from the two locks ([tiering.md](tiering.md#applying-an-update)) | 4 |
| `tiers/dispatch.py` | Which agent runs a job, claims with leases, job descriptions, applying an agent's result | 3 |
| `tiers/retries.py` | When a job that failed for a temporary reason runs again ([tiering.md](tiering.md#automatic-retries)) | 4 |
| `tiers/transfer_stats.py` | Transfer statistics from the stored transfer jobs ([tiering.md](tiering.md#transfer-statistics)) | 4 |
| `agent/` | `transfer.py` copy to download staging, sha256, place by rename, remove, verify-and-move for imports; `scan.py` lists a tier and recognises folder layouts (pure); `executor.py` runs a job description for any agent; `local.py` the local agent and the background worker; `cli.py`, `client.py`, `runner.py` the `modelharbor-agent` host agent ([host-agent.md](host-agent.md)); `engines/` engine adapters | 0 (local), 3 (host agents) |

## Data flow for one model

1. **Discover**: the browser lists Hugging Face repos; the user opens one and picks a variant.
2. **Register**: clicking Download writes the variant's registry entry under an alias.
3. **Lock**: the same request resolves the exact commit and file list from the source.
4. **Download**: a download job is queued for the tier the user chose (default: the hottest ready tier). The agent on that tier's host fetches into download staging, verifies every file, and renames them into the tier. The catalog gains a verified copy there. See [model browser](model-browser.md), "Download".
5. **Promote**: a trigger or the user asks for the artifact on `mac-ssd`; the policy engine proposes promotions (with dependencies) and any demotions needed for budget; after approval the inference host's agent copies, verifies and reports.
6. **Serve**: a workload in the front door, or an engine's own configuration, is pointed at the artifact. Usage events update `last_used`.
7. **Demote**: idle or space pressure triggers a proposal; guards stop it if the copy is loaded, pinned, transferring or the last verified copy.

## Deployment

One Python package, `modelharbor`, with the service (`modelharbor`), the host agent (`modelharbor-agent`), the MCP server (`modelharbor-mcp`) and the one-time copy of an SQLite database to PostgreSQL (`modelharbor-to-postgres`). Its wheel carries the built UI (`modelharbor/ui`, added at build time by `backend/hatch_build.py` from `frontend/dist`); a checkout serves `frontend/dist` directly, and `npm run dev` proxies `/api` to the service.

The service reads `MODELHARBOR_CONFIG`, else `config/harbor.yml` under its home folder: `MODELHARBOR_HOME`, the repository root in a checkout, or `~/.modelharbor` when installed. A relative SQLite path resolves against the same folder.

A value saved on the Settings page is kept in the database and overrides the file's until the page resets it ([ADR 0005](adr/0005-ui-settings-override-harbor-yml.md)).

The `Dockerfile` builds one image with every command, the `postgres` extra and no build tools. It listens on all interfaces, keeps home (config and the SQLite database) on the volume `/var/lib/modelharbor`, takes each tier its local agent works as a further volume (the volume's mount path is the tier's root, named in `local_roots` in `harbor.yml`; the tier's folder is under it), and runs as a non-root user whose id `--user` or compose's `user:` can change. The same image runs standalone (SQLite) and behind the reverse proxy with an external PostgreSQL ([ADR 0002](adr/0002-sqlite-default-postgres-in-the-homelab.md)).

**Health check.** The image's `HEALTHCHECK` asks `GET /api/live`, which says that the service runs and answers, and nothing else. `GET /api/health` is for people and monitoring: it reads the database and fails while that is away. An orchestrator must not use it to decide on a restart, because a restart ends the running jobs and does not bring the database back. A service that starts while its database is away does stop with an error, and is then started again.

The service refuses to listen on a non-loopback address unless the admin token (`MODELHARBOR_ADMIN_TOKEN`), sign-in (`oidc`) or `MODELHARBOR_BEHIND_SSO_PROXY=true` is set ([plan.md](plan.md), "Access control"). Which host names it answers to, and what a proxy in front of it must pass on: [README](../README.md#security).

### Version and commit

The version has one source, `version` in `backend/pyproject.toml`; `modelharbor.__version__` reads it from the installed package. The UI's own package has none: the UI shows what the service answers.

A build also knows the commit it was made from. The wheel build hook asks Git, and writes the commit and whether `backend/` or `frontend/` had uncommitted changes into the wheel (`modelharbor/_build.json`, read by `buildinfo.py`). A build without Git, such as the image's, takes the commit from `MODELHARBOR_BUILD_COMMIT` (the Dockerfile's build argument `COMMIT`): all 40 characters, or the build fails. Otherwise the commit is reported as not known, with the reason:

| Says | When |
|---|---|
| run from a checkout, not a build | `uv run` and other editable installs: the files may differ from the commit Git names, so none is claimed |
| the build did not record it | A wheel or image built without Git and without the variable. `uv build` without `--wheel` is one: it builds the wheel from a source archive |
| with uncommitted changes (beside a commit) | The checkout had changes that are not in that commit |

It is shown by `--version` of `modelharbor`, `modelharbor-agent` and `modelharbor-mcp`, `GET /api/health` (`version`, `commit`, `commit_note`), the Agents page and `GET /api/agents` for the service and each host agent ([host-agent.md](host-agent.md), "Agents page"), and the MCP server's handshake (`<version>+<commit>`). The sidebar of the UI shows the version on every page, beside a link to the repository (`agents.repo_url`, so a fork can point to its own). ModelHarbor looks outside for a newer version only with the release check on.

### Release check

Off by default, and switched on the Settings page (`PUT /api/settings/release-check`, setting key `release_check`; with an admin token set or sign-in configured, a change needs one of them). While it is off, ModelHarbor does not contact the repository for it. It only tells you of a newer release and never installs one. It is not the update check, which looks for newer commits of a model ([tiering.md](tiering.md), "Update check").

- **What is read** (`release.py`): the version tags of `agents.repo_url`, over git's HTTP protocol (`GET <repo_url>.git/info/refs?service=git-upload-pack`), with no credentials. GitHub and other git hosts answer it alike. The repository publishes tags, not GitHub releases.
- **When**: at the first worker pass after it is switched on, then once a week, on the worker's thread and never in a request. A changed `repo_url` is checked at once.
- **What counts**: tags `vX.Y.Z` and `vX.Y.ZrcN` that are later than the running version. A release candidate is told of later candidates and final releases, a final release of final releases only.
- **Where it shows**: in the sidebar, the version with a link to `<repo_url>/releases/tag/<tag>`. `GET /api/health` carries it as `newer_release` (`version`, `url`), else `null`.
- **When the repository cannot be reached**: no notice and no error in the UI; the service's log says so at level info, and the next try is a week later. What an earlier check found stays.

### Schema version

The database keeps the version of its tables in the table `schema_version`. The versions are [Alembic](https://alembic.sqlalchemy.org) migrations in `migrations/versions/`, numbered in one line from `0001`. At every start `schema.py` compares the two before anything else uses the database:

| The database | What a start does |
|---|---|
| New | Runs every migration |
| At an older version | Runs the migrations it lacks |
| From a build before 2026-12-26, so without a version | The first migration takes it over: it adds the tables, columns, foreign keys and enum values that are missing, and keeps every row. What this version no longer uses stays. Only the first two builds of 2026-12-10, which stored no tiers, are refused |
| At a newer version | Does not start, and says so. A build from before 2026-12-26 cannot tell: it starts and may read the database wrong |

All of it is one transaction, on SQLite too. When a migration fails, or would leave rows that refer to missing rows, the service does not start, says why, and the database is as it was. Two services that start at the same moment take turns (a write lock on SQLite, an advisory lock on PostgreSQL), and the second finds nothing left to do; after 60 seconds of waiting it gives up.

Startup then corrects values that builds before versions wrote (`tiers/upgrade.py`). A new change of values belongs in a migration.

**To add a migration**, when a table in `catalog/models.py` changes:

1. Change the model. A new column that may not be empty needs a `server_default`, for the rows that are there. Give a new constraint a name, so a later migration can remove it.
2. In `backend/`: `uv run python scripts/new_migration.py "Add the column artifact.example"`. It compares the models with the migrations and writes the next one.
3. Read what it wrote, and finish by hand what Alembic does not see:
   - A renamed column comes out as one dropped and one added, which loses its values. Write `batch_op.alter_column("old", new_column_name="new")` instead.
   - A new value of an enum: `op.execute("ALTER TYPE jobstate ADD VALUE IF NOT EXISTS 'paused'")`, on PostgreSQL only (`op.get_bind().dialect.name`). No migration that runs in the same start can use the value.
   - A new or changed `CHECK` constraint: `batch_op.create_check_constraint("<name>", "<condition>")`.
   - Values to fill in or convert: write them as SQL. A migration never imports the models, which change after it.
4. Run `uv run pytest tests/test_schema.py`. It compares the tables the migrations make with the models, so CI fails on SQLite and on PostgreSQL when they disagree. Add a test when the migration changes values.

Never edit a migration that is on `main`: a database that has run it does not run it again.

### The old workload table

A database made before issue 269 has a table `workload`. The front door owns workloads ([ADR 0007](adr/0007-the-front-door-owns-workloads.md)) and nothing reads this table any more. No migration drops it, so it stays, and it may be left there: ModelHarbor never wrote a row to it, and empty it has no effect. A new database does not get it.

If it does hold rows, they put nothing in use, but the foreign key still protects the artifacts they point to. A failed or cancelled import or a dismissed download request then keeps its registry entry, and the job's detail says so. To drop the table, stop the service, [back up the database](guides/backup.md), then:

- SQLite, with the database file (`data/modelharbor.db` under the home folder by default): `python -c "import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute('DROP TABLE IF EXISTS workload')" <database file>`
- PostgreSQL, as the service's database user: `psql -h <host> -U <user> -d <database> -c "DROP TABLE IF EXISTS workload"`

Do not drop `front_door_workload`: it holds what the front door reports, which the in-use guard reads. An older version started on the database makes an empty `workload` table again.

### The assistant's provider

The assistant's LLM calls go to one OpenAI-compatible provider, normally the LLM gateway: `llm:` in `harbor.yml` (base URL, model or workload name, timeout, `enabled`). Settings, section "Assistant provider", overrides the base URL, the name and the timeout (`PUT /api/settings/llm`, setting key `llm_provider`) and resets them to the file's (`DELETE /api/settings/llm`); `enabled` stays in the file. Every assistant call reads the values in force (`llm/provider.py`, `api/deps.py`). The key is `MODELHARBOR_LLM_API_KEY` in the environment only: the page shows the variable's name and whether it is set, and the API accepts, stores and returns no key. **Test** (`POST /api/settings/llm/test`) calls `GET <base URL>/models` with the key and passes when the call succeeds and the configured name is listed; it requests no completion, so it costs nothing and sends no user data. Its failures are named: unreachable, unauthorized (401 or 403), model not listed (with the names listed), or another error (any other status, or an answer that is not a model list). Saving, resetting and Test are not reads, so with an admin token set each needs it. One provider only; several wait for a second real use (issue 138).

## Security

- The service has no secrets of its own except the gateway key (`MODELHARBOR_LLM_API_KEY`), the client secret of the sign-in provider (`MODELHARBOR_OIDC_CLIENT_SECRET`, optional), an optional `HF_TOKEN` for gated repos and an optional token for reading ModelKnots (`MODELHARBOR_MODELKNOTS_TOKEN`), which never reaches the browser. All come from the environment, populated from a secret manager.
- Each host agent authenticates to the service with its own revocable token, set on the Agents page (`api/auth.py`). An optional admin token (`MODELHARBOR_ADMIN_TOKEN`) guards every route that is not a read, by one rule in `api/auth.py`, which also takes a browser signed in with OIDC (`oidc.py`, [ADR 0008](adr/0008-the-service-signs-people-in.md)); [plan.md](plan.md), "Known gaps", "Access control", owns what it covers and its exceptions.
- Every request passes `api/origin.py` first, the built UI's and the agents' included. It refuses a `Host` the service does not know (against DNS rebinding), and any request that is not a read when a browser says another origin sent it: `Sec-Fetch-Site` when the browser sends it, else `Origin` compared by scheme, name and port with the request's own address, where `https` may stand for the `http` the service sees behind a proxy that ends TLS. `Origin: null` is another origin. No answer carries a CORS header, so a page of an allowed origin that is not the UI still cannot send JSON or read an answer. The settings: [README](../README.md#security).
- In production the UI sits behind a reverse proxy with SSO, or signs people in itself.
- The assistant receives public model cards and catalog names, and the user's notes and tags on Library models unless Settings turns either off; it never receives secrets.
- The repository is public: environment details stay in gitignored local files (AGENTS.md, "Local context").
