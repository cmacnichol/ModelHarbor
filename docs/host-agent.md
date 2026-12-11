# Host agent: implementation plan

Status: planned (2026-12-11). Nothing in this document is built. It says how the built-in local agent becomes a host agent: the same file code run as its own process, as a native service on Windows, Linux or macOS, and how the app manages those agents. [plan.md](plan.md) owns the decisions and the status; [tiering.md](tiering.md) owns what a transfer job does to the files.

## Scope

A host agent runs three kinds of transfer job: **copy** an artifact from one tier to another, **remove** a copy, and **download** an artifact from its source to a tier. It works only in folders its own machine can open: a local folder, a mapped drive or a mounted volume. The operating system decides what the service's account may read and write; the agent holds no storage credentials and never mounts anything.

An agent also **watches the engines** on its machine and reports which models they have loaded and how much they are used (steps 10 and 11). That is separate from file work: an agent may do either or both.

Not in the steps below:

| Work | Where it stands |
|---|---|
| Scan, import | Follow the same rule (the tier's agent runs them) but are built after these steps; until then they run only where the local agent works the tier |
| Answering a request for a model: moving it to the serving tier and starting its engine | A long-term goal, sketched at the end; not scheduled |
| Registry export, move requests from an agent | Not built; unchanged in the plan |

## Where the code stands

| Part | Today | Becomes |
|---|---|---|
| `agent/transfer.py`, `agent/fetch.py` | File operations with no database access: copy or download to download staging, check sha256 and size, place by rename, remove | Used as they are, plus the checks in step 3 |
| `agent/local.py`, `LocalAgent` | Picks jobs, re-checks guards, builds paths, works out shared and stale files, and writes copy and job rows, all through one database session | Split into a service half (plan a job, apply its result) and an agent half (run it); step 2 |
| Who works a tier | `Tier.local_agent`: the Local agent checkbox on the Tiers page. A tier without it waits | Each tier chooses an agent; the checkbox becomes the fallback; step 4 |
| Agent to service | Nothing: no routes, no tokens, no job ownership | Step 4 |
| Command, service, Agents page | None | Steps 5, 7 and 8 |
| In use and usage | `in_use_ids` counts workloads and active engine profiles, both written by hand; `last_used` and usage events are written only by `POST /api/usage`, which nothing calls | Steps 10 and 11 |

Three facts in the current code block a second machine and are fixed first:

- A copy record stores an absolute path written by whichever machine made it (`Copy.path`). The same share is `M:\models` on one host and `/Volumes/models-flash/models` on another.
- `LocalAgent.next_job` takes a queued job without claiming it, and `jobs.fail_interrupted` fails every running job when the service starts.
- `remove_files` deletes under whatever folder the copy record names; nothing confines it to a tier root.

## Design

### Each tier chooses its agent

On the Tiers page every tier has a **File work by** choice: nobody, the local agent, or one of the agents configured on the Agents page. A tier that names a configured agent also has a **Fall back to the local agent** checkbox.

| Stored | Meaning |
|---|---|
| `Tier.agent_id` set | That host agent does the tier's file work |
| `Tier.local_agent` ticked, no `agent_id` | The local agent does it (as today) |
| Both | The host agent does it; while that agent is not connected, the local agent does |
| Neither | The tier's jobs wait |

An agent is **connected** when it has called in within three poll intervals and its token is not revoked. `Tier.host` no longer decides who does file work; it stays as the name shown for the tier and for engine profiles.

Which agent runs a job:

| Job | Runs on |
|---|---|
| Download, remove | The tier's agent; the local agent when the tier allows the fallback and its agent is not connected |
| Copy | The destination tier's agent, when it also reaches the source tier. Otherwise the source tier's agent, when it reaches the destination. Otherwise the local agent, when both tiers have it ticked. Otherwise the job waits and says which tier no agent reaches |

A job that has started stays with the agent that claimed it; the fallback applies only to jobs not yet claimed.

### Tier paths belong to the agent

Each host agent has a config file that names the service's address and maps tier names to the path of that tier on its own machine:

```yaml
# agent.yml on the inference host (macOS)
service: https://modelharbor.example.lan
name: ai-01
tiers:
  mac-ssd: /Users/<service-user>/AI/models        # local path
  nas-flash: /Volumes/models-flash/models         # mounted volume
```

```yaml
# agent.yml on the download host (Windows)
service: https://modelharbor.example.lan
name: workstation
tiers:
  nas-flash: 'M:\models'                                        # mapped drive
  nas-archive: '\\nas.example.lan\models-archive\models\retired' # or a network path
```

- An agent **reaches** a tier when the tier is in its map and the path passes the marker check below. Choosing an agent for a tier it does not reach is allowed and shown as a warning; the tier's jobs wait.
- The service sends tier names and paths relative to the tier root, never an absolute path. The agent joins them to its own roots and refuses any path that resolves outside them.
- The local agent has no map: it opens `Tier.root` on the service's machine, as today. A tier that falls back to the local agent therefore needs a root that is valid there.

### Tier marker

A share that is not mounted leaves an empty folder at its mount point, and a wrong map entry points one tier's name at another tier's folder. Both are caught by one file: `<tier root>/.modelharbor-tier`, holding the tier's id as the service issued it.

- `modelharbor-agent init-tier <name>` writes it, once per tier, from any agent that reaches the tier.
- Before every job the agent reads the marker of each tier the job touches. Missing or different: the job is released back to the queue with the reason shown, and the tier is reported as not reached.
- Scans already skip names that start with a dot.

### One job, self-contained

The service turns a transfer job into a job description that needs no catalog access to run:

```json
{
  "job": 412, "op": "copy",
  "source": {"tier": "nas-flash", "dir": "hf/owner/repo"},
  "dest":   {"tier": "mac-ssd",   "dir": "hf/owner/repo"},
  "staging": ".modelharbor-staging/job412",
  "files": [{"path": "model-Q4_K_M.gguf", "size": 4920000000, "sha256": "…"}],
  "delete_after": ["model-Q4_K_M-old-shard.gguf"]
}
```

- A download has `"fetch": {"repo": …, "revision": …, "endpoint": …}` in place of `source`.
- `delete_after` lists the files only an older revision had (today's `_replace_superseded`). For a remove job, `files` is already the artifact's own files with the ones another copy shares left out (today's `_shared_paths`).
- The service works these lists out when the job is claimed and applies the result when the job finishes: copy record state, the superseded copies' records, byte counts, and for a download the sha256 of files the lock had no hash for.
- Because the lists are fixed at claim time, the service gives out at most one running job per tier and model folder.

### Connection

An agent is added on the Agents page first. That creates its **token**: generated by the service, or typed in by the user, and shown once. The token is set in the agent's environment as `MODELHARBOR_AGENT_TOKEN` before the agent starts; it is never in the config file or on the command line. The service keeps only its sha256.

The agent calls the service's address from its config file; nothing connects in to the agent. Every call carries the token as a bearer token, and the token says which agent is calling.

| Call | Agent sends | Service does |
|---|---|---|
| `POST /api/agent/hello` | version, OS, and for each tier in its map: the path, reached or not, free and total bytes | Records the agent as seen and what it reaches; answers with the poll interval and the ids of this agent's running jobs |
| `POST /api/agent/jobs/claim` | (nothing) | Takes the oldest queued job this agent is to run (rules above), checks the guards again (`jobs.wanted`, `jobs.blocked`), marks it running under this agent with a lease, and returns its description; `204` when there is none |
| `POST /api/agent/jobs/<id>/progress` | bytes done, the current step | Saves both, extends the lease, answers `{"cancel": true}` when the user cancelled |
| `POST /api/agent/jobs/<id>/finish` | `done`, `failed` with the reason, or `released` with the reason | Applies the result; a released job is queued again and shows the reason as its wait |

- A job whose lease runs out is marked failed ("the agent stopped reporting"). Its unfinished copy record is cleared, or left `partial` for a download so a retry resumes, as `fail_interrupted` does today. `fail_interrupted` itself is limited to jobs the local agent was running.
- `has_agent` (tiers and jobs in the API) is true when an agent that would run the work is connected, or the local agent would.
- New records: an `agent` table (name, sha256 of the token, last seen, version, OS, reported tiers with path and free space, revoked); `agent_id` on `Tier`; `agent_id` and `lease_until` on `TransferJob`. All new columns are nullable, so `db.add_missing_columns` adds them.
- The agent routes always require a token, whatever the rest of the API does about access control (plan, "Access control"). Behind a reverse proxy with single sign-on, `/api/agent/` must reach the service without the sign-on step, since an agent cannot sign in.

### Agents page

A new section of the app beside Tiers and Settings. It lists the local agent and every configured agent.

| For each configured agent | |
|---|---|
| Shown | Name, connected or when last seen, version, OS, each tier it reports with its path there, reached or not and why, free space, the tiers that chose it, the job it is running |
| Add | A name, and a token to generate or type in. The page then shows the token once, with the config file and environment variable to put on the host |
| Replace the token | The old one stops working at once |
| Revoke | The agent's calls are refused; its running job runs out its lease and fails; tiers that chose it fall back or wait |
| Remove | Only when no tier chooses it |

The local agent has one row: built in, no token, the tiers it works on or is the fallback for. Which agent a tier uses is set on the Tiers page, not here.

## Steps

Each step ends with `uv run pytest` and `uv run ruff check` passing (and `npm run build` where the UI changes), and can be merged on its own. Steps 1 to 3 change nothing a user sees.

### 1. Copy paths relative to the tier root

- `Copy.path` holds the folder relative to its tier's root with `/` separators (`hf/owner/repo`), as `FoundModel.path` already does.
- `copy_dir` returns the relative folder; callers join it to a root.
- At startup, a copy path that is absolute and under its tier's root is rewritten once; one that is absolute and elsewhere is logged and left.
- The API shows a copy's path in the tier's own style through `tiers/paths.py`.

### 2. Split the local agent

- `agent/spec.py`: the job description and result as plain dataclasses, with JSON in and out. No imports from the catalog.
- `agent/executor.py`: `run(spec, roots, report, fetch)` for copy, remove and download, calling `transfer.py`. `report` carries progress and status and raises `Cancelled`. No database, no FastAPI.
- `tiers/dispatch.py` (service side): `claim(session, agent)` picks and guards a job and builds its description; `apply(session, job, result)` writes the outcome. The guard re-check, `_shared_paths`, `_replace_superseded` and the copy-record transitions move here from `LocalAgent`.
- `LocalAgent` becomes `dispatch.claim` → `executor.run` → `dispatch.apply` in one process for the three job kinds, with roots taken from `Tier.root`. Scan and import keep their current code.
- A test imports `modelharbor.agent.executor` in a fresh interpreter and fails if `sqlalchemy` or `fastapi` was loaded.

### 3. Checks the executor needs on any host

| Check | Behaviour |
|---|---|
| Confinement | Every path is resolved and must lie under one of the agent's tier roots; otherwise the job fails before any file is touched |
| Tier marker | As above; the local agent honours it once a marker exists on the tier |
| Free space | Before a copy or download, `shutil.disk_usage` on the destination root must show the job's bytes plus a margin (default 5%); otherwise the job is released with the reason |
| Cancel a running copy | The progress callback raises `Cancelled` between chunks; staging is cleared; `jobs.cancel` allows a running copy |
| Stop | A stop signal (SIGTERM, SIGINT, a Windows service stop) ends the job between chunks and releases it. A copy's staging is cleared; a download's is kept so it resumes |
| Leftover staging | At start, staging folders of jobs the service lists as neither running for this agent nor a download that can resume are deleted |
| Files in the way | When pruning empty folders, `.DS_Store` and `._*` files are removed first (macOS writes them on network shares) |
| A file in use | On Windows a file an engine has open cannot be replaced or deleted; the job fails with that reason and the rest of the artifact is left as it was |
| Long paths | Paths over 260 characters on Windows are passed with the extended-length prefix |

The destination is not read back after a copy: the sha256 is taken from the bytes read from the source as they are written (decided, plan "Atomicity").

### 4. Agent records, tokens, routes and the tier's agent

- The `agent` table, `Tier.agent_id` and the two job columns; `api/agents.py` for managing agents (list, add, replace token, revoke, remove) and `api/agent.py` for the four calls an agent makes.
- `dispatch.claim` applies the "which agent runs a job" rules for host agents and for the local agent; `LocalAgent.handles` is replaced by them. Leases and their expiry run in the worker pass.
- `PATCH /api/tiers/<id>` takes `agent` beside `local_agent`; `has_agent` follows the new rule.
- Tests drive the routes with the agent's own client against the app in process, on temporary folders: claim, progress, cancel, finish, release, lease expiry, a revoked token, an agent that does not reach the source tier, the fallback taking a job while the tier's agent is not connected and leaving it alone while it is.

### 5. The `modelharbor-agent` command

Second entry point of the same package (plan, "Agent packaging"); it imports only `agent/spec.py`, `agent/executor.py`, `agent/transfer.py`, `agent/fetch.py` and an HTTP client.

| Command | Does |
|---|---|
| `modelharbor-agent check` | Reads the config, checks each tier path, its marker and free space, and calls `hello`. Changes nothing |
| `modelharbor-agent init-tier <name>` | Writes the tier marker. Dry-run unless `--execute` |
| `modelharbor-agent run` | The loop: `hello`, claim, run, report, wait. Dry-run unless `--execute`: without it, it logs the job it would claim and claims nothing |

- Config file: `MODELHARBOR_AGENT_CONFIG`, else `/etc/modelharbor/agent.yml` (Linux), `/Library/Application Support/ModelHarbor/agent.yml` (macOS), `%ProgramData%\ModelHarbor\agent.yml` (Windows).
- One job at a time. Logs go to standard output and error; the service manager keeps them.
- The service is unreachable: the running job continues, progress is retried, and the result is sent when the service answers. If the lease ran out meanwhile, the service refuses the result, the agent clears its staging, and the user retries the job.

### 6. Downloads on a host agent

- The executor's download path is the local agent's (`download_verified` with `hf_fetcher`): resume from staging, cancel between progress reports, the sha256 of unhashed files returned in the result.
- The agent reads `HF_TOKEN` from its own environment for gated repositories; the service never sends it. The job description carries the source's endpoint.
- `POST /api/downloads` and the download options report a tier as usable when an agent would run the download there (the tier's agent, or the fallback).
- Tests: a download claimed by a host agent with a fake fetcher, a resumed one after a lease ran out, and one that falls back to the local agent.

### 7. Agents page and the tier's agent choice

- `frontend/src/pages/Agents.tsx` as described under "Agents page", with a link in the navigation.
- Tiers page: the Local agent checkbox becomes the **File work by** choice and the fallback checkbox; a warning where the chosen agent does not reach the tier or is not connected.
- Jobs list: the agent running each job, and for a waiting job which agent it waits for.

### 8. Service definitions

Templates in `deploy/agent/`, with placeholders; each runs `modelharbor-agent run --execute` as a named account and restarts it on failure. The account must be able to open every path in `tiers`; ModelHarbor sets no permissions.

| OS | Service | How the tier paths become visible to the service |
|---|---|---|
| Linux | systemd unit: `User=`, `EnvironmentFile=` for the tokens (mode 600), `RequiresMountsFor=` each network tier path | Mounts in `/etc/fstab` or systemd mount units |
| macOS | LaunchDaemon with `UserName` (the real plist lives in the provisioning repo, as decided) | A volume mounted in a desktop login belongs to that login. The share must be mounted for the service account, for example by an automount entry |
| Windows | A scheduled task at startup, run as the named account whether or not it is logged on; installed by `deploy/agent/install-agent.ps1` | A drive letter mapped in a desktop session does not exist in the task's session. Either use the network path in `tiers`, or have the task map the drive under the same account before the agent starts |

`modelharbor-agent check`, run as the service account, is the test that the paths are visible and the service answers.

### 9. Checks on real hosts

- CI runs the executor and command tests on Windows, Linux and macOS (the project has no CI yet; plan, "Project hygiene").
- By hand on each host, from the handoff's acceptance list: a copy interrupted by a service stop, a share that is not mounted, a destination without room, a cancelled copy, a download resumed after a stop, a removal of a variant that shares a projector, the service restarted during a job, and a tier falling back to the local agent while its agent is stopped.
- The inference-host run replaces the provisioning repo's staging script (phase 3).

### 10. Engine monitoring: which models are in use

Can be built straight after step 5; it needs the agent records, routes and command, not the download or service steps. It closes the plan's "In-use data" gap, which is the one that lets an automatic idle or pressure rule remove a copy an engine is using.

An agent watches the engine endpoints listed in its config file, over localhost, and reports what each engine has loaded and which profile is active:

```yaml
# agent.yml, added
engines:
  - name: llama
    type: llama-server
    url: http://127.0.0.1:8002
    loads: at-start        # started with one model; another model means a restart
  - name: lmstudio
    type: lm-studio
    url: http://127.0.0.1:1234
    loads: itself          # loads any model it holds when a request names it
  - name: splash
    type: splash
    url: http://127.0.0.1:8000
    loads: at-start
    profile: /Users/<service-user>/AI/profiles/splash.yml   # what the process was started with
```

An agent may have engines and no tiers, tiers and no engines, or both. An engine's admin key, where it has one, comes from the agent's environment.

Engines differ in how a model gets loaded, so each engine says which kind it is with `loads`:

| `loads` | Meaning | Default for |
|---|---|---|
| `itself` | The engine loads any model it holds when a request names it, and reports which are loaded now | `lm-studio`, `llama-server` in router mode, `omlx` (to confirm) |
| `at-start` | The engine serves the one model it was started with; another model means starting it again | `llama-server` with one model, `splash` |

Monitoring reads the setting to know what a report means: for `itself`, the loaded list is the truth; for `at-start`, the model the process was started with is in use for as long as the process runs. Starting an engine is not part of this step (see "Long-term goal").

| Engine type | Loaded state | Read from | Checked |
|---|---|---|---|
| `lm-studio` | Yes | `GET /api/v1/models`: a model with a non-empty `loaded_instances` is loaded (older builds: `GET /api/v0/models`, `state`) | From the [LM Studio docs](https://lmstudio.ai/docs/developer/rest/list), 2026-12-11; not run |
| `llama-server`, router mode | Yes | `GET /models`: a status per model | From third-party write-ups only; the JSON differs by build. Confirm on the live engine |
| `llama-server`, one model | The model it was started with | `GET /props` (model path) and `GET /slots` (a slot is busy) | Confirm on the live engine |
| `omlx` | Yes | `GET /admin/api/activity` (loaded models and what is running) and `GET /admin/api/models` (load state), with the main key | From the oMLX repository's `docs/admin-api.md`, 2026-12-11; not run |
| `splash` | None: one model per process, memory freed when idle | The profile file the process was started with, reported as the active engine profile | Plan, open question 5 |

- `agent/engines/`: one small adapter per engine type with one method, `read() -> EngineState` (models loaded, the active profile, and counters where the engine has them). No database. An engine that does not answer is reported as not reachable, never as "nothing loaded".
- **Which artifact is it?** An engine names a model by file path or by its own id. The agent turns a path under one of its tier roots into the tier and relative path, and the service finds the copy that owns it. A model named only by id is matched through the engine profile that names it. What matches nothing is kept and shown as an unknown loaded model; it guards nothing.
- `POST /api/agent/engines`: the agent sends every engine's state on each poll. The service keeps it in a new `engine_state` table (agent, engine, model as reported, artifact when matched, loaded, seen at) and updates `EngineProfile.active` for that agent's host.
- `tiers/state.py`, `in_use_ids`: adds the artifacts reported loaded. `artifact_views` already takes `loaded_ids`; nothing passes it today.
- **Fail safe**: when an agent that watches engines stops reporting, its last report stays in force. A loaded model stays in use until an agent says otherwise.
- The local agent reads the same `engines` list from the service's config, for a standalone install with an engine on the same machine. This replaces the plan's idea of the service polling an engine directly.
- UI: the Agents page lists each engine with what it has loaded; the Library marks an artifact as loaded and names the engine.
- Tests: each adapter against recorded responses, the path-to-artifact match, the guard blocking a removal while loaded and while the agent is silent.

### 11. Usage records

Investigated 2026-12-11. Decided: record usage once step 10 exists, as counts per hour, and nothing about what was asked.

Why it is needed and not only nice to have: two automation rules already read usage and nothing writes it. `idle` and the least-recently-used order of `pressure` read `Artifact.last_used`; `demand` counts `UsageEvent` rows. Both are fed only by `POST /api/usage`, which nothing calls, so every artifact looks unused.

What each source can give:

| Source | Gives | Limit |
|---|---|---|
| Loaded state (step 10) | Time loaded in each hour; a busy slot or instance says "in use now" | Loaded is not used: an engine may hold a model nobody calls |
| Engine counters (`llama-server --metrics`, per model in router mode; oMLX `GET /admin/api/stats`) | Requests and tokens since the engine started; the agent reports the difference between polls | Not every engine has them (LM Studio's list call and Splash do not); a restart resets them |
| Engine log (Splash) | One line per request | A parser per engine and log format |
| The LLM gateway | Every request with the workload asked for | Only traffic that goes through the gateway; needs a hook or a log read on the gateway host, which is shared infrastructure |

Plan:

- A `usage_hour` table: artifact, engine, agent, hour (UTC), requests, tokens in, tokens out, seconds loaded. The agent sends differences with its engine report; the service adds them to the row of the hour they arrive in and sets `last_used`. One row per artifact, engine and hour in which something happened: at most about 8,800 rows a year for a model in use around the clock, so nothing is thinned out for now.
- `demand` counts requests from `usage_hour` instead of `UsageEvent` rows; `POST /api/usage` and the MCP `report_usage` tool add to the same table, so a client can still report.
- Where an engine has no counters, a poll that finds the model busy counts as one use for that poll. This is enough for `idle` and `demand`, and is labelled as an estimate in the UI.
- Never recorded: prompts, responses, client addresses or user names.
- UI: the Library shows last used and requests over 30 days, and can sort by them; a model's page shows its use by hour of day and by day. That is also the evidence for what to retire, and for when the housekeeping window should be.
- Later, and a separate decision: reading the LLM gateway's records to attribute use to workloads.

## Long-term goal: answer model requests

Not scheduled. Decided 2026-12-11: the agent may listen for requests on its own machine. It answers a request for a model, moves the model to the serving tier if it is not there, and starts the engine if the engine cannot load the model itself.

How it would work with what the steps above build:

1. **Ask.** The agent listens on the network (decided 2026-12-11: the LLM gateway is on another host), and answers two things: which models can be served (`GET /v1/models`: every artifact with a verified copy on a tier this agent reaches, marked ready or not), and a request that names a model. `modelharbor-agent load <alias or workload> [--engine <name>] [--wait]` asks the same from a script.
2. **Decide.** The agent passes the request to the service as a move request with source `agent` (the entry point exists: `POST /api/moves`). The service decides, by the mode the user set for agent requests, whether it runs at once or waits for approval. A request for an artifact assigned to the archive tier is refused: a retired artifact comes back only when the user reassigns it (decided 2026-12-11).
3. **Copy.** If the serving tier has no verified copy, its agent claims the copy from the nearest verified one, dependencies included, under the usual guards (budget, in use, transferring).
4. **Start, only where needed.** By the engine's `loads` setting (step 10):
   - `itself`: nothing more. The engine loads the model on the request that follows.
   - `at-start`: the service gives the agent an **engine job**: write the engine profile and restart the engine's own service through the service manager, which the agent's account must be allowed to do.
5. **Answer.** Step 10 reports the model loaded or the engine serving it; the request is done. A caller never waits on an open connection for a 50 GB copy: it is told the model is being made ready, with a request id, and asks again.

What must exist first: steps 1 to 5 and 10, and the plan's "Applying workload and engine-profile changes".

Decided:

- **The agent may listen, on the network as well as on its own machine,** for these requests. The service still never connects in to an agent, and file jobs still arrive only by the agent asking for them.
- **Starting an engine is a setting per engine** on the Agents page: off, propose or automatic. It is separate from the approval of the copy. An engine that loads models itself needs no start and so no approval of one. A start is refused while the engine reports a busy slot, since it stops what the engine was serving. A request that came from a model (an MCP client) still waits for the user.
- **A retired artifact is refused**, as above.
- **llama-swap is adopted** for engines started by a command (`llama-server`, and others that start the same way). The check passed on Windows; macOS and Linux are checked on the hosts.
- **LM Studio on Windows is out of scope** until our own small proxy is built: llama-swap cannot hold a request in front of it, and nothing else is planned for it there. Monitoring it (step 10) is not affected.

### How a request reaches the agent (investigated 2026-12-11)

Nothing here was run; the sources are each tool's documentation. Decided 2026-12-11: llama-swap goes in the path for engines started by a command and calls ModelHarbor through its start command. A small proxy of our own is built later, only for what llama-swap cannot do.

| Way | What it is | Can it hold the request and pass it on? | Verdict |
|---|---|---|---|
| Listen beside the traffic | The agent watches the engine's log or the network without being in the path | No. It sees a request only after the engine has refused it; the first caller always gets an error | Not for this. It is already the usage signal of step 11 |
| **Agent in the path** | The agent listens on the network in front of an engine and forwards to it (a reverse proxy, the "man in the middle") | Yes | The fallback if an existing product will not do; design at the end |
| An existing swap proxy | [llama-swap](https://github.com/mostlygeek/llama-swap/wiki/Configuration) sits in front of `llama-server` processes, starts the one a request names from a per-model `cmd`, and makes requests wait until its health check passes | Yes, for engines started by a command | Recommended first choice; see the next section |
| A hook in the LLM gateway | The gateway asks ModelHarbor to make the model ready before it routes. [LiteLLM](https://docs.litellm.ai/docs/proxy/call_hooks) has a pre-call hook for this kind of thing | Yes, at the gateway | Depends on the gateway in use having such a hook, and is a change to shared infrastructure. Useful as a complement, see "Fallback" below |
| The engine does it | LM Studio loads a model when a request names it ([JIT loading](https://lmstudio.ai/docs/app/api/ttl-and-auto-evict)); `llama-server` in router mode does the same | Yes, for loading | Use it wherever it exists (`loads: itself`). It does not cover a model that is not on the serving tier |

No engine and no swap proxy moves a model between tiers, so something of ours has to be asked before the engine is.

### Existing products as the man in the middle (investigated 2026-12-11)

Read from each product's documentation, then llama-swap was run (results below); LiteLLM was not run. "Not documented" means the pages read do not say.

**llama-swap** ([README](https://github.com/mostlygeek/llama-swap), [configuration](https://github.com/mostlygeek/llama-swap/wiki/Configuration))

| Question | Finding |
|---|---|
| Is it in the path? | Yes. An OpenAI-compatible proxy that routes by the `model` field over chat, completions, responses, embeddings, rerank, audio and image paths, and streams answers through |
| Does it hold a request while a model starts? | The docs say all requests wait until the model's `checkEndpoint` is ready or fails. `healthCheckTimeout` defaults to 120 s, minimum 15, no maximum given. On a timeout the caller gets a `500` (check below) |
| Can it call our service? | Not by a hook: the only hook is `on_startup` preload. The way in is the per-model `cmd`, the command line it runs to start a model. A wrapper there can ask ModelHarbor for the model first and start the engine after. A wrapper is neither documented as supported nor forbidden |
| Can it front an engine it did not start (LM Studio)? | Not documented. Each model has a `proxy` address beside its `cmd`, so a `cmd` that only makes the model ready and then stays running, with `proxy` set to the engine's fixed port, was tried: requests pass, but it does not wait for the `cmd` (check below) |
| What it adds | Caller API keys, TLS, a listen address, `ttl` idle unload, groups that decide which models may run together, `/running` (what is loaded now), unload calls, logs. Binaries for Windows, Linux and macOS |
| What it takes over | It starts and stops the engine processes itself, so an engine it fronts is no longer its own service. Its model list is a config file, which would be written from the catalog; `-watch-config` reloads it, and whether a reload restarts running models is not documented |

**LiteLLM proxy** ([call hooks](https://docs.litellm.ai/docs/proxy/call_hooks), [reliability](https://docs.litellm.ai/docs/proxy/reliability))

| Question | Finding |
|---|---|
| Is it in the path? | Yes, as an LLM gateway: it sits where the LLM gateway sits, not on the inference host |
| Can it call our service? | Yes. `async_pre_call_hook` in a custom callback is async Python that runs before the call, sees the requested model in `data["model"]`, and may await an HTTP call, change the request, or raise an `HTTPException` to refuse it. Installed with `litellm_settings: callbacks:` in the open-source proxy |
| Can it hold a request? | The hook can wait. A time limit on a hook, and whether `request_timeout` covers it, are not documented |
| Does it start an engine? | No |
| Fallback while a model is made ready | `fallbacks` send a failed call to another model group after `num_retries`. Whether a refusal raised by the hook, or a `503` with `Retry-After` from the engine side, triggers them is not documented |

The LLM gateway in the homelab is not LiteLLM, and no hook was found in its documentation, so the LiteLLM way means adding or changing a gateway.

**Conclusion.** Neither has a ready-made "call a service first" setting, but llama-swap can do the whole job for engines started by a command, with one small piece of ours: the command it runs.

```yaml
# llama-swap config, written by the agent from the catalog
healthCheckTimeout: 1800          # long enough for a copy to the serving tier
models:
  coder-large:
    cmd: modelharbor-agent ready coder-large -- llama-server --port ${PORT} -m <serving tier>/hf/owner/repo/model.gguf
    ttl: 600
```

`modelharbor-agent ready <alias> -- <command>` sends the move request to the service (source `agent`, so the user's mode for agent requests applies), waits until the serving tier has a verified copy, then runs the command in its place. A model already there starts at once. A request for a retired artifact, or one the service refuses, makes the command exit and llama-swap reports the start failed.

What ModelHarbor then builds instead of a proxy:

- The `ready` command.
- Writing llama-swap's config from the catalog: one entry per artifact that has a verified copy on any tier the agent reaches and an engine that can serve it.
- An engine type `llama-swap` for step 10, reading `/running`.

What it gives up against our own proxy: the `503` with `Retry-After` while a copy runs (the caller waits up to `healthCheckTimeout`, or times out first and the copy carries on for the next request), exact per-request counts unless llama-swap's token metrics can be read (not documented), and the per-engine "may start" setting, since llama-swap starts whatever is asked for.

**Check run 2026-12-11** on Windows with llama-swap v280, in front of a stand-in engine (a small script that answers the health and chat calls) and a stand-in `ready` command that waits and then starts the engine. Not run: macOS and Linux, a real `llama-server`, a real LM Studio, caller API keys.

| Checked | Result |
|---|---|
| A wrapper as the start command | Works. A `ready` step of 5 s: the first request was held and answered after 5.5 s, the next in 3 ms, and a streamed answer came through in pieces. Stopping the model also stopped the engine the wrapper had started; nothing was left running |
| A start that takes minutes | Works. With `healthCheckTimeout: 200`, a 150 s start was held and answered `200` after 150.6 s |
| The start outlasts the timeout | The caller gets `500` with `health check timed out after 15s`, and the wrapper is stopped. A copy asked of the service would carry on, since the wrapper only waits for it |
| The wrapper refuses (exits) | The caller gets `500` with `upstream command exited prematurely` after 2 s |
| Config reload while a model runs | **The running model is stopped.** `-watch-config` checks the file every 2 s and a change of any kind unloaded what was running. `-config-dir` (extra config files) was not tried |
| An engine it did not start (the LM Studio case) | **Does not wait.** With `proxy` set to a fixed port, the request was passed on in 0.5 s, as soon as the engine's own health call answered, while the `ready` step still had 3 s to go. It cannot hold a request for a copy in front of an engine that is already running |
| Token counts | Readable. `GET /api/metrics/activity` lists each request with model, path, status, input and output tokens and duration, streamed answers included; `GET /api/metrics/stats` gives totals. Kept in memory, so the agent would read them on each poll |
| What is loaded | `GET /running` lists running models with their state; `GET /v1/models` gives a status for each model |

What this means:

- For engines started by a command, llama-swap does the job and the recommendation stands.
- Both failures reach the caller as a plain `500`, with no `Retry-After`. A gateway cannot tell "being made ready" from "broken" except by the message text.
- The config must not be rewritten on every catalog change, since a reload unloads what is running. Write it only when the set of servable models changes, and prefer a time when nothing is in flight (`/api/inflight` exists; not tried).
- For LM Studio and other engines that run on their own, llama-swap cannot make a request wait for a copy. There a request for a model that is not on the serving tier fails until the model is moved, unless our own proxy is built for that case.

### LM Studio on macOS (researched 2026-12-11)

From the [LM Studio docs](https://lmstudio.ai/docs/developer/core/headless) and its command help, plus two read-only calls to an LM Studio server on Windows. Nothing was run on a Mac.

| Topic | Finding |
|---|---|
| Running without the app window | `llmster`, a daemon without a window, installed on macOS by LM Studio's install script and run with `lms daemon up`, `status`, `down`. The desktop app can also start its server at login. Whether the daemon runs at boot under a service account with nobody logged in: not documented for macOS (there is a guide for Linux) |
| The server | `lms server start --port <n> --bind <address>` (default `127.0.0.1`; `0.0.0.0` for the network), `lms server stop`, `lms server status`. Whether `start` returns at once: not documented |
| Loading | `lms load <model key> --ttl <seconds> --identifier <name> -y`, `lms unload`, `lms ps --json`; over HTTP, `POST /api/v1/models/load` and `/unload`. Whether `lms load` waits until the model is loaded and fails with an exit code: not documented |
| Loading by itself | On by default: a request that names a model not loaded loads it, and it is unloaded after 60 idle minutes. Auto-evict, also on by default, keeps one such model in memory at a time |
| What is loaded | `GET /api/v1/models`: every model with `key`, `publisher`, `format` (`gguf` or `mlx`), `quantization`, `size_bytes` and `loaded_instances` (checked against a running server). There is no call for one model; filter the list |
| A model it does not have | A chat request for an unknown model, with nothing loaded, got `400` and "No models loaded" (checked). So a model that is not in its models folder fails; it is not fetched |
| Models folder | `<models folder>/<publisher>/<repository>/<files>`; the folder is the `downloadsFolder` setting. This is the layout of a tier's library folder below `hf/` |
| Adding a file | `lms import <file>` moves by default; `--copy`, `--hard-link`, `--symbolic-link`, `--user-repo <publisher/repository>`, `--dry-run`. Whether a file placed in the models folder is seen without a restart: not documented |
| MLX | Served on macOS and listed as `format: mlx`. The folder an MLX model needs: not documented |
| Callers | "Require authentication" in the server settings, tokens sent as a bearer token |

Plan for the Mac, to check when the inference host is commissioned:

1. **The serving tier is LM Studio's models folder.** Set LM Studio's models folder to `<serving tier root>/hf`. Every artifact with a verified copy on the serving tier is then a model LM Studio has, with no import step and no second copy. LM Studio must not download into it; downloads stay ModelHarbor's.
2. **llama-swap starts LM Studio's server.** The check on Windows showed llama-swap cannot hold a request in front of a server that is already up. So the server is not left up: each LM Studio model in llama-swap's config has a start command that makes the model ready, then starts the server and loads the model, and a stop command that stops the server.

   ```yaml
   models:
     writer-large:
       cmd: modelharbor-agent ready writer-large --hold -- lms-serve owner/repo ${PORT}
       cmdStop: lms server stop
       useModelName: owner/repo        # the name LM Studio knows the model by
   ```

   `lms-serve` stands for `lms server start --port`, then `lms load -y`; `--hold` keeps the command running after them, since llama-swap treats the command's exit as the model stopping. The LM Studio models share one group, so one is served at a time and a change of model restarts LM Studio's server.
3. **Monitoring** (step 10) reads `GET /api/v1/models` as planned, and llama-swap's `/running`.

What this costs: LM Studio's own loading by itself and its keeping of several models are not used; llama-swap decides what runs. If that is not wanted, the simpler arrangement is item 1 alone, with LM Studio left running: everything on the serving tier is served, and a request for a model that is not there fails with the `400` above until it is moved.

To check on the Mac: the daemon under the service account with nobody logged in; whether `lms server start` and `lms load` return or wait, and their exit codes; whether a model copied into the models folder is listed without a restart; the folder an MLX model needs; how long a server restart takes between models; the name LM Studio gives a model against the library folder name.

### oMLX on macOS (researched 2026-12-11)

From the [oMLX repository](https://github.com/jundot/omlx): its README, `docs/admin-api.md` and `docs/usage-analytics.md`. Nothing was run.

| Topic | Finding |
|---|---|
| Running as a service | `omlx serve --model-dir <folder>` stays in the foreground, which is what a LaunchDaemon wants. `--headless` turns off only the web pages. Also a menu bar app and a Homebrew service. Settings in `~/.omlx/settings.json`; command-line flags win over it |
| Models folder | One `--model-dir`. It accepts model folders directly below it or two levels down as `<organisation>/<model>`, which is the layout of a tier's library folder below `hf/`. Its site says it also reads the Hugging Face cache and LM Studio's folders. Whether links are followed: not documented |
| Seeing a new model | `POST /admin/api/reload` rescans the folder. Whether it notices by itself: not documented |
| Several models at once | Yes: a pool of loaded models (chat, vision, embedding, reranker) with least-recently-used eviction under a memory limit (`--memory-guard`, `--memory-guard-gb`). Idle timeout and pinning per model in its admin page |
| Loading by itself | Not stated outright; the pool loads and evicts. To check |
| Load and unload by call | `POST /admin/api/models/<id>/load` and `/unload`, and `POST /v1/models/<id>/load` and `/unload`; no body |
| What is loaded | `GET /admin/api/models` (load state, size, settings) and `GET /admin/api/activity` (loaded models and what is running now; meant for polling) |
| Usage | `GET /admin/api/stats?scope=session|alltime&model=` and `GET /admin/api/usage?range=today|7d|…&model=`; it keeps its own usage database |
| A model it does not have | Status and message not documented. To check |
| Its own downloads | It can download from Hugging Face (`POST /admin/api/hf/download`). No documented way to turn that off |
| Callers and admin | `--api-key`; listening on the network requires a main key. The admin calls take the main key as a bearer token |
| Disk cache | A paged cache on the SSD (`--paged-ssd-cache-dir`, default size half the free disk). It is not a tier and is budgeted apart from weights |

Plan for the Mac, to check when the inference host is commissioned:

1. **The serving tier is oMLX's models folder**: `--model-dir <serving tier root>/hf`, the same folder LM Studio would read. Every artifact with a verified copy on the serving tier is then a model oMLX has.
2. **The agent tells oMLX when the folder changes.** After a copy to the serving tier is verified, the agent calls `POST /admin/api/reload`. Before a copy is removed from the serving tier, the agent calls the model's `unload` and then `reload`. These are small engine jobs given with the transfer job; the main key comes from the agent's environment.
3. **oMLX is left running on its own**; llama-swap does not start it. Unlike LM Studio, its value is the pool of several loaded models and its cache, and one process per model under llama-swap would give both up.
4. **Monitoring and usage** (steps 10 and 11) read `/admin/api/activity` and `/admin/api/stats`; the agent sends the differences between polls.

What this leaves: a request for a model that is not on the serving tier fails at oMLX until the model is moved there. Holding such a request needs the small proxy of our own, the same one LM Studio on Windows waits for. With the proxy, oMLX is the simplest case: make ready, `reload`, pass the request on.

To check on the Mac: whether a request for a model not loaded loads it; the answer for a model it does not have; whether `reload` disturbs loaded models; whether it serves models from the Hugging Face cache or LM Studio's folders that ModelHarbor does not know about; the name it gives a model against the library folder name; whether its own downloader can be kept from writing into the serving tier.

### Fallback: the agent in the path

Not needed for engines started by a command. It is the small proxy of our own that LM Studio on Windows and oMLX wait for, and is not scheduled. The design:

- **One listening address per engine**, set on the engine in the agent's config (`listen: 0.0.0.0:9002`), off unless set. The LLM gateway's route for that engine points at it. The engine itself can then listen on localhost only, and the firewall rule that today admits callers to the engine's port moves to the agent's.
- **Callers** are checked by a token the gateway sends, or by an address list; the caller's own headers for the engine are passed on untouched.
- **What it reads**: the `model` field of a JSON request body (`/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/responses`). Every other request passes through unread. `GET /v1/models` answers with the engine's list plus the artifacts that can be made ready.
- **Ready**: the request is passed on and the answer streamed back as it comes, with nothing buffered. This is the path almost every request takes, so it must add no delay worth measuring.
- **Engine start needed** (`at-start` engine, model on the serving tier): the request is held while the engine starts, up to `hold_s` (default 120), then passed on.
- **Copy needed** (not on the serving tier): the agent asks for the move and answers at once with `503`, a `Retry-After` header and an OpenAI-style error saying the model is being made ready. Minutes are too long to hold a connection.
- **Fallback**: a gateway that retries or falls back on `503` (LiteLLM [honours `Retry-After`](https://docs.litellm.ai/docs/proxy/reliability) and can fall back to another model group) can answer the client from another model while the copy runs.
- **What it gives besides**: an exact request count and the token counts from each answer for step 11, also for engines with no counters, and an exact "a request is running" signal for the in-use guard and for refusing an engine start.
- **What it costs**: the agent is on the path of every request to that engine. If the agent stops, so does that route, until the service manager restarts it; a gateway can keep a direct route to the engine as its fallback. It runs apart from the file-job loop (its own command, `modelharbor-agent front`), so a 50 GB copy does not slow requests.
- **The plan's rule** that ModelHarbor does not route client traffic is narrowed, not dropped: clients still have one front door, the LLM gateway; the agent sits between the gateway and the engine on the inference host.

Still to decide when this is built:

- **LM Studio on the Mac**: llama-swap starting its server, or LM Studio left running with the serving tier as its models folder. After the checks on the Mac.
- **oMLX on the Mac**: planned as left running with the serving tier as its models folder and the agent calling its `reload`. After the checks on the Mac.
- **Memory.** Whether the model fits beside what is loaded is the engine's to refuse today; the memory budget in Settings could refuse it earlier.

## What this leaves open

- Scans and imports on a tier whose agent is a host agent wait until they are built for host agents.
- Until step 10 is built the in-use guard has no data from the inference host, so the warning in the plan's "In-use data" gap stands for automatic idle and pressure rules.
- Tier budgets still use catalog arithmetic. The free space an agent reports is stored and shown; using it for watermarks is the plan's "Measured free space" gap.
