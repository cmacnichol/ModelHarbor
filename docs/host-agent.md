# Host agent: implementation plan

The local agent and host agents share file operations. The host agent runs under a native service manager. Steps 1–8 and 10–13 have implementations. See [the plan](plan.md#phases) for host test coverage and [tiering](tiering.md#execution) for transfer behavior. Sections marked planned describe outstanding work.

## Scope

A host agent runs four kinds of transfer job: **copy** an artifact from one tier to another, **remove** a copy, **download** an artifact from its source to a tier, and **import** a found model on the tier it is on; it also **scans** a tier (see "Scans and imports"). It works only in folders its own machine can open: a local folder, a mapped drive or a mounted volume. The operating system decides what the service's account may read and write; the agent holds no storage credentials and never mounts anything.

An agent also **watches the engines** on its machine and reports which models they have loaded and how much they are used (steps 10 and 11). That is separate from file work: an agent may do either or both.

Not in the steps below:

| Work | Where it stands |
|---|---|
| Scan, import on a host agent | Built after these steps (issue 24); see "Scans and imports" |
| Answering a request for a model: moving it to the serving tier and starting its engine | A long-term goal, sketched at the end; not scheduled |
| Move requests from an agent | Built for one case (issue 75): `modelharbor-agent ready`, llama-swap's start command, asks for a one-time move to the serving tier through the agent daemon; see "Making a model ready for llama-swap" |

## Where the code stands

| Part | Today | Becomes |
|---|---|---|
| `agent/transfer.py`, `agent/fetch.py` | File operations with no database access: copy or download to download staging, check sha256 and size, place by rename, remove | Used as they are, plus the checks in step 3 |
| `agent/local.py`, `LocalAgent` | Picks jobs, re-checks guards, builds paths, works out shared and stale files, and writes copy and job rows, all through one database session | Split into a service half (plan a job, apply its result) and an agent half (run it); step 2 |
| Who works a tier | `Tier.local_agent`: the Local agent checkbox on the Tiers page. A tier without it waits | Each tier chooses an agent; the checkbox becomes the fallback; step 4 |
| Agent to service | Nothing: no routes, no tokens, no job ownership | Step 4 |
| Command, service, Agents page | None | Steps 5 and 7; the services in steps 8 (macOS), 12 (Windows) and 13 (Linux) |
| In use and usage | `in_use_ids` counts workloads and active engine profiles, both written by hand; `last_used` and usage events are written only by `POST /api/usage`, which only the MCP `report_usage` tool and API clients call, and nothing calls on its own | Steps 10 and 11 |

Three facts in the current code block a second machine and are fixed first:

- A copy record stores an absolute path written by whichever machine made it (`Copy.path`). The same share is `M:\models` on one host and `/Volumes/models-flash/models` on another.
- `LocalAgent.next_job` takes a queued job without claiming it, and `jobs.fail_interrupted` fails every running job when the service starts.
- `remove_files` deletes under whatever folder the copy record names; nothing confines it to a tier root.

## Design

### Configure the local agent

The service starts its own local agent. It uses the service account and the filesystem visible to the service process. It needs no separate registration, token, `agent.yml` or daemon.

1. Mount the storage before starting the service. In Docker, mount the root inside the container and use that container path. On Windows, check access under the account running ModelHarbor. A drive letter mapped by a different login may be unavailable.
2. In the active [service configuration](../config/harbor.example.yml), set the root for each local tier by name. The `tiers` list seeds an empty database. Edit existing tiers in the UI. A `local_roots` entry overrides the root retained from an older database. Restart the service after changing roots.

   ```yaml
   local_roots:
     flash: /mnt/flash
     archive: /mnt/archive
   ```

3. In **Tiers**, add or edit the tier. For example, `flash` with folder `models` resolves to `/mnt/flash/models`. An empty folder uses the root itself. Check the resolved path before enabling writes. A root entry alone grants no work.
4. Select **File work by → Local agent**, save and check access. Use **Read-only** for a source that should only be scanned or copied from. A writable agent must initialize its marker first. If the tier already has a host agent, select **Fall back to the local agent** only when both agents see the same storage.
5. Verify the marker and reported access on **Tiers**. If a share is missing, restore the mount before using **Write marker**. Never initialize the empty directory underneath a missing mount. A mismatched marker usually means the path points at a different tier.

For example, the service can handle both NAS tiers locally while an inference host handles its own SSD. The host agent also maps both NAS roots so it can copy between the NAS and SSD. Mapping a NAS tier on that host does not change who handles its downloads.

**Diagnosing access.** Check the tier’s per-agent **Read-only** setting and, for a host agent, `read_only: true` in its configuration. Either restricts writes. Restart a host agent after editing its configuration. A dry run skips the write probe. Run `modelharbor-agent check` as the service account to test creation, read-back and deletion. For the built-in agent, check the service account’s permissions and the local row on **Tiers** instead.

### Each tier chooses its agent

On the Tiers page every tier has a **File work by** choice: nobody, the local agent, or one of the agents configured on the Agents page. A tier that names a configured agent also has a **Fall back to the local agent** checkbox.

| Stored | Meaning |
|---|---|
| `Tier.agent_id` set | That host agent does the tier's file work |
| `Tier.local_agent` ticked, no `agent_id` | The local agent does it (as today) |
| Both | The host agent does it; while that agent is not connected, the local agent does |
| Neither | The tier's jobs wait |

An agent is **connected** when it is active by its health ping (see "Health ping") and its token is not revoked. `Tier.host` no longer decides who does file work; it stays as the name shown for the tier and for engine profiles.

**The tier's agent list** (built 2026-12-12, issue 32). The page reads the tiers again about once per agent ping interval, except while a tier's form is open (issue 305). Each tier card on the Tiers page lists one row per agent that has the tier: its chosen agent, the local agent while Local agent is ticked (as its agent or as the fallback), and every other agent whose `agent.yml` maps the tier, each with its access there ("reads and writes", "read-only (agent.yml)", "read-only (set on the Tiers page)", or a failed check or missing map as an error). Read-only is shown as expected, never as a warning. In the tier's settings (Edit), each row has a **Read-only** box: the user sets the tier read-only for that agent, the local agent included. Stored as `Tier.local_read_only` and one `tier_read_only` row (tier, agent) per host agent; deleting the tier or the agent deletes its rows. Changing it is a tier change (`PATCH /api/tiers/<id>` with `local_read_only` and `read_only_agents`, the full set), so it needs the admin token when one is set.

- **It only narrows.** A read-only pair gets scans of the tier and copies out of it (the tier as the source), never a job that writes there: a download, an import, a removal, a copy whose destination is the tier, or writing the tier marker (Write marker on the Tiers page is refused; `init-tier` refuses, as it does for a tier its own `agent.yml` has `read_only: true`; the local agent never writes the marker of such a tier before a job, so a copy out of a tier without its marker waits for the agent that writes it). Staging on the tier is not handed to that agent to clean, and the local agent's sweep keeps a staging cleanup on such a tier until it may write there again. It holds whatever the agent's `agent.yml` says, and the agent-side `read_only: true` keeps working: the access is the narrower of the two. Clearing the box never makes a writer of an agent that does not map the tier, does not reach it, or has it `read_only: true` in its `agent.yml`.
- **One rule.** `tiers/access.py` decides whether an agent may write a tier; the routing below and the copy routes the policy engine is given ([tiering.md](tiering.md), "Copy routing") both read it, so a pair the user set read-only is never routed a copy into the tier and is never counted as a copier either.
- **The chosen agent set read-only** is allowed (decided 2026-12-12): the tier then has no writer, and the tier card says so in plain words, as for a tier nobody works ("ai-01 has nas-flash read-only (set on the Tiers page): no agent writes nas-flash, so downloads, imports, removals and copies to it wait"). The local agent as the fallback does not take over while the chosen agent is connected, as for any job that agent cannot run; scans and copies out still run. Used for a tier that must keep a single writer elsewhere, or that is to be frozen for a while.
- **Write checks.** A failed write check of a pair the user set read-only is not reported as an error on the Agents or Tiers page: no job writes there. No write probe is made there either: the local agent skips it, and a host agent learns the setting from the service (`read_only` in `GET /api/agent/tiers`, read before its checks at each `hello`, and the list `read_only` in every ping answer; a tier whose setting changed is checked again at once). A host agent treats such a tier as it treats `read_only: true` in its `agent.yml`: no probe, no staging deleted, and a job that would write there is released. Its tier report's `read_only` stays its `agent.yml`'s own. A job claimed before the setting was made runs to its end, as a started job stays with its agent.

Which agent runs a job:

| Job | Runs on |
|---|---|
| Download, remove | The tier's agent while it is connected and may write the tier; otherwise the local agent when the tier allows the fallback and its own checks allow writing |
| Copy | The destination tier's agent, when it is connected, may write the destination and may read the source. Otherwise the source tier's agent, when it is connected, may read the source and may write the destination. Otherwise the local agent, when it may work both tiers (each tier has it as its agent, or as the fallback while that tier's own agent is not connected) and its checks allow reading the source and writing the destination. Otherwise the job waits and says why (see "Copying out of the serving tier") |

"May read" and "may write" mean the agent reaches the tier and its last read and write checks did not fail there; "may write" also needs the tier not to be read-only for that agent, neither by `read_only: true` in its `agent.yml` (see "Read and write checks") nor by the tier's settings on the Tiers page (see "The tier's agent list" above). A waiting reason says which ("which has nas-flash read-only (set on the Tiers page)"). An agent that has not reported checks (protocol 1) is not held back by them.
| Scan, import | The tier's agent while it is connected, speaks protocol 3, reaches the tier and may read it (a scan) or write it (an import). Otherwise the local agent, when the tier has it ticked and its own checks allow the same, whatever the host agent's state, since both take the folder lock. Otherwise it waits and says for which agent and why (see "Scans and imports") |

A job that has started stays with the agent that claimed it; the fallback applies only to jobs not yet claimed.

### Tier paths: the tier names a folder, each agent names its root

A tier stores only the folder that holds its models, relative to a root and the same on every machine (for example `models`). Each host agent's config names, for each tier, the root of that tier on its own machine: a local folder, or the mount point of a share. The model folder on that host is the root joined with the tier's folder.

```yaml
# agent.yml on the inference host (macOS)
service: https://modelharbor.example.lan
name: ai-01
tiers:
  mac-ssd: /opt/ai                               # root; the tier's folder "models" is added
  nas-flash: /nas/models-flash                   # root of the share, mounted by the administrator
  nas-archive: /nas/models-archive
```

```yaml
# agent.yml on the download host (Windows)
service: https://modelharbor.example.lan
name: workstation
tiers:
  nas-flash: '\\nas.example.lan\models-flash'     # network path; the folder "models" is added
  nas-archive: '\\nas.example.lan\models-archive' # network path; the folder "models" is added
```

Built 2026-12-13 (protocol 5). See the platform runs in [the plan](plan.md#phases).

- The service stores, for each tier, its name, level, role, budget and **folder** (`Tier.folder`, `models` by default; relative, `/` separators, no `..`; empty means the root itself). It stores no absolute path for a host tier, and nobody types a path into the web UI: `POST` and `PATCH /api/tiers` take `folder` and refuse `root` (`422`). The folder changes only while the tier holds no copies, since every copy's path is relative to it; changing it clears the tier's marker record and the local agent's checks.
- The **model folder** on a host is the root joined with the tier's folder. Everything an agent does on a tier is under it: the tier marker, the write probe, download staging, library folders, scans and imports. Copy records hold paths relative to it.
- An agent **reaches** a tier when the tier is in its map, the root exists (and is a mount point where `mount: true` is set), the folder exists under it, and the marker check below passes. Choosing an agent for a tier it does not reach is allowed and shown as a warning; the tier's jobs wait.
- At `hello`, and in each tier report, the agent reports per tier: `root`, `folder` (as the service gave it), `path` (the model folder), `mount` (true or false; null when `mount: true` is not set) and `mount_source`, plus `present`, the marker, `why`, free and total bytes (the service stamps each report with the time it took it, `reported`), `read_only` and the read and write results. The service keeps the last report per agent; the Agents page and each tier's agent list on the Tiers page show it read-only. A tier for which no agent reports a model folder that is there, and whose local agent has no root, shows "waiting for an agent that reports a folder" (`folder_waiting`).
- If agents report different folders for the same tier (or one other than the tier's), the service flags the tier (`folder_warning`). Different roots are fine. An agent whose reported folder is not the tier's is not counted as reaching it until it reports again, also when the tier's folder changes after its report (changing the folder ends the reach of every agent that reported another one, issue 154), so no job or scan goes to it in between; the service asks it for a fresh `hello` at its next ping.
- **A tier is one storage location.** Several agents may map a tier only when it is the same storage seen from each machine (one share, mounted on each). A disk of its own on another host is another tier, with its own name and its own agent; two disks under one tier's name would have the catalog list copies that only one of them holds. Three things keep to it: a second marker is never written by itself, each marker holds a storage id, and the service flags a tier whose agents read different ones (`storage_warning`; all under "Tier marker").
- **Changing a tier's agent** changes only who gets that tier's file jobs ("Each tier chooses its agent"). An agent that maps a tier it is not chosen for keeps running: it reports the tier, watches its engines, so the in-use guard still reads the models loaded from that tier, and runs a copy only where it is the chosen agent of the copy's other tier.
- The service sends tier names, each tier's folder and paths relative to the model folder, never an absolute path. The agent joins them to its own root and refuses any path that resolves outside the model folder.
- **The old layout.** An `agent.yml` written before protocol 5 names the model folder itself. A protocol 5 agent that finds the tier marker in the root but not in the model folder, or a root whose last part is the tier's folder with no such folder under it, reports the tier not present with the fix: the value is now the tier's root, so remove the trailing folder. It writes and changes nothing there.
- **The local agent** runs on the service's own machine and has no agent config. Its root for a tier comes from the service's machine configuration: `local_roots` in `harbor.yml` (tier name to absolute root: a local folder, a mount point, or the path a container mounts), else the root kept in the database at the upgrade (`Tier.local_root`); a `local_roots` entry overrides it. Neither is typed in the web UI; the Tiers page shows the local root, where it comes from and the model folder (`local_root`, `local_root_from`, `local_path`). A tier with Local agent ticked and no root does no file work, and its jobs and scans wait with "the local agent has no root for nas-flash on this machine: add nas-flash to `local_roots` in harbor.yml". `local_roots` is keyed by tier name, so renaming a tier needs its entry renamed too, as in an `agent.yml`.
- **Migration** (`tiers/upgrade.py`, `tier_folders`, run at every start; it changes only a tier with no folder yet, so it runs once per tier, on SQLite and PostgreSQL alike). The old absolute root is split: the last part becomes the tier's folder, the rest is kept as the local agent's root in the database, and the old root is cleared. The rest is not kept for a tier that has a host agent chosen and Local agent unticked: that root was a path on the agent's host, which the local agent never opened, and it is named in the agent's `agent.yml` instead (the upgrade logs the root it drops). `/Users/<service-user>/AI/models` becomes the root `/Users/<service-user>/AI` and the folder `models`; `\\nas.example.lan\models-flash\models` becomes `\\nas.example.lan\models-flash` and `models`. A root with nothing to split off (a bare drive `M:\`, a bare share `\\nas.example.lan\models-flash`, or `/`) keeps the whole root and gets the empty folder (the root itself); a root one part below a drive, a share or `/` (`/models`, `C:\models`) gets that drive, share or `/` as its root; a relative root is split the same way (one part alone gets `.`); an empty root gets the folder `models` and no root. The model folder is the same path as before, so the marker, the probe, staging and library folders stay where they are, and copy records, already relative to it, do not change. Existing installs keep working with no manual step: the local agent opens the same folder. A host agent's `agent.yml` must be changed to roots (it reports the old layout until then), and the agent upgraded to protocol 5. Seeding from `tiers` in `harbor.yml` takes `folder`; a seeded `root` is split the same way.

### Network shares are mounted by the administrator, not by the agent

An agent never mounts a share. Mounting needs root, and the agent runs as an ordinary account, so it would need a privileged component to do it. The administrator makes each share's mount, and the agent reports what it finds.

- **Where.** Each share is mounted at a path a daemon can see: an automount entry (run by root, so it works with nobody logged in) or a fixed mount. A mount made in a desktop login (for example under `/Volumes`, from Finder) belongs to that login and is not seen by a daemon.
- **Local tiers are outside every home too (decided 2026-12-13).** The serving tier on the inference host is a system folder, for example root `/opt/ai` with the models in `/opt/ai/models`, not a folder in an account's home. One service account runs the engines and the agent and owns the model folder (decided 2026-12-13, [plan.md](plan.md), "Accounts on the inference host"), so no group, setgid folder or umask is needed: what the agent writes, the engines can read. The agent writes only below the model folder (`/opt/ai/models`: the marker, the write probe, download staging and the library folders, as in "Tier paths"), so that folder is what it must be able to write; the root need only exist.
- **Mount locations (decided 2026-12-13).** A share is mounted outside every user's home, under one system folder: on the macOS inference host `/nas/<share>` (for example `/nas/models-flash` and `/nas/models-archive`), on Linux `/mnt/<share>`. The mount point is the tier's root in `agent.yml`, with `mount: true`. On macOS the root volume is read-only, so `/nas` is made with an `/etc/synthetic.conf` entry that points to `/System/Volumes/Data/nas` (one restart). The steps are in `deploy/agent/macos/README.md`.
- **Protocol: NFS for the model shares.** NFS with system authentication carries no password. The NAS authenticates the host and the user ID, so nothing secret is written to the config or the map. Limit the export to the host's address, and make the service account's user ID match the one the NAS uses for that account. On the inference host that account is the one service account, which also runs the engines, so an engine process can reach the shares too (accepted, 2026-12-13); the NAS refuses every other account on the host. NFS trusts the user ID the client sends, so an administrator on the host can act as any user on the share.
- **Postponed: SMB with a user and password.** Two things were found. The login keychain holds the credential for a user's own mounts, but a root mount reads the System keychain, and the server rejected the login from there in testing. The mount tool also has no option to set the owner of a root mount, so a non-root account can write only if the mode is open to everyone. Revisit when needed. The secret would come from the agent's environment file (`agent.env`), never from the config or a command line.
- **The agent does not install mounts.** An earlier design had an installer write automount entries from a `mounts` section in `agent.yml`. That is dropped for now. An installer may be added later as an optional step; if it is, it writes only entries it owns and never edits another entry.
- **What the agent checks** (`agent/mounts.py`). For each tier with `mount: true`, the agent checks that the root is a mount point and reports the mount's source. A root that is not a mount point is reported as "not present" ("the root … is not a mount point: the share is not mounted there"), never as an empty tier. On Linux the check is `os.path.ismount` with the source from `/proc/self/mounts`, on macOS `os.path.ismount` with the source from the `mount` command. On Windows a UNC root is a mount whose source is `\\host\share`, a root on a mapped drive letter is a mount whose source is what the drive maps to in the agent's own logon session (`WNetGetConnectionW`; a drive mapped in another session is not one), and a root on a local drive is not a mount.

### Tier marker

A share that is not mounted leaves an empty folder at its mount point, and a wrong map entry points one tier's name at another tier's folder. Both are caught by one file: `<model folder>/.modelharbor-tier` (the root joined with the tier's folder), holding the tier's **marker id** (a random UUID the service gives each tier when it is created, and to existing tiers at the upgrade), for people reading it the tier's name, and a **storage id** (a random UUID made each time a marker is written, on a line `storage <id>`; a marker written before 2026-12-13 has none). Never the database id: a database restored or recreated gives the same ids to other tiers.

- An agent has a tier **present** when the tier is in its map and the path exists, and **reaches** it when the marker there holds that tier's marker id. Only a reached tier is used for jobs.
- **Writing a marker.** `modelharbor-agent init-tier <name>` gets the tier's folder and marker id from `GET /api/agent/tiers` (read-only; it also lists the folders of the tier's verified copies), and is a dry run unless given `--execute`. `hello` also answers with the marker ids. The root must be there, and a mount point where `mount: true` is set; nothing is made outside the model folder. When the catalog lists no verified copy on the tier, `init-tier` makes the tier's folder under the root if it is missing (decided 2026-12-13: a new tier needs no other step). When the account cannot make that folder, write the marker or look in the folder, `init-tier --execute` prints one line naming the folder and the operating system's reason, ending "nothing written", removes any folder it made, and exits 1 (issue 180). Otherwise the folder must be there, and it refuses when none of the copies' folders exist under it (a wrong root or an unmounted share), when agent.yml is in the old layout, and when the folder holds another tier's marker. **One storage per tier:** when the service has the tier's marker as written already, this folder has none and the catalog lists no verified copy that could show it is the same place, `init-tier` refuses and says why (a wrong root, an unmounted share, or other storage, which needs its own tier); `--replace` writes it anyway, for storage that was replaced or a marker that was deleted on an empty tier. The local agent never writes a marker by itself once the tier's marker was written: its jobs carry the marker id and wait while the folder does not hold it. Agents report the storage id they read with the marker; when agents that reach a tier (the local agent included) read different ones, a marker with none counting as one value, the Tiers page warns that the tier is on more than one storage location (`storage_warning` in `GET /api/tiers`). The warning changes no routing. For a tier the local agent works, the Tiers page has a **Write marker** button with the same checks on the local agent's model folder; it is the one file the service itself writes in a tier, and it is not a model file. The service records when a tier's marker was written.
- **Mandatory.** Every agent, the local agent included, runs a job only on tiers it reaches. Built: before running a job, the local agent writes the marker of a tier it works when the tier has no verified copies (making the tier's folder under an existing root if it is missing) or when at least one of its verified copies' folders is under the model folder; otherwise it releases the job with the reason, and the tier waits for **Write marker**. A host agent never writes a marker on its own: only `init-tier`.
- **After the storage was replaced.** The service keeps the marker id and the record that a marker was written, so no agent takes the empty folder for the tier. Once its copies are marked missing ([tiering.md](tiering.md#storage-that-was-replaced)), **Write marker** is offered again for the local agent; on a host agent, `init-tier <name> --replace --execute` writes it.
- **When it is read.** Before a job is claimed for running, and again just before each irreversible step: each rename into place, each deletion. Missing or different: the job is released with the reason shown, and the tier is reported as not reached: when a job or scan is released or fails, the agent looks at its tiers again and sends its tier report at once if a tier's root, mount, folder or marker changed since the last report the service took (one report per change, not per released job; issue 117). The local agent does the same on the tier (`Tier.local_access`), and the Tiers and Agents pages say "does not reach" with the reason. A destination share that drops during a copy is caught at the rename even where the operating system reports no error.
- Scans already skip names that start with a dot.
- The marker proves the agent looks at the right folder, not that its account may use it: that is the read and write checks below.

### Read and write checks

Built (issue 31). Each agent checks, per tier in its map, whether its account can read and write the tier's model folder, and reports the result next to `present`, `reached`, `why`, `free` and `total`.

| Check | What it does |
|---|---|
| Read | Lists the model folder and reads the tier marker. A missing marker is not a read failure: the reach check reports it |
| Write | Creates, writes, reads back and deletes one small file in the model folder, `.modelharbor-probe-<agent name>` (`.modelharbor-probe-local` for the local agent). The name is fixed, so a probe left by a stopped check is recognised: the entry at that name is unlinked first (a symlink or hard link there is removed itself, never what it points to; a folder there fails the check), and the probe is then created exclusively (`O_CREAT | O_EXCL`, plus `O_NOFOLLOW` where the platform has it). An existing entry is never opened or truncated, and a probe that cannot be created exclusively fails the check. Model files, staging and the marker are never touched |

- **Dry run.** An agent started without `--execute` changes no file: it runs only the read check and reports `write` as not checked, which, as for a protocol 1 agent, holds nothing back and is not shown as an error. One exception: nobody waits for a [view](#views-for-builds-omlx-cannot-reach) from a dry run. The local agent has no dry run; with no tier ticked for it, it checks nothing.
- **When.** At every `hello` (so when a tier first appears in the agent's map, and whenever the service asks for a fresh `hello`), then every 30 minutes (`ACCESS_INTERVAL_S` in `agent/spec.py`; the agent takes it as a constructor argument, so tests do not wait). Every minute (`REACH_RECHECK_S`), each agent checks the root, mount, folder, directory listing and marker again. A cached marker can survive an outage, so both agents retry the directory read even after a failed check (issue 117). A change triggers a full check and report. Each agent probes its tiers in parallel with a shared ten-second deadline (`agent/probes.py`). On timeout the affected tier is not reached. A blocked OS call can outlive the deadline. Its late result is discarded and the next poll after the call returns starts a fresh check, so a tier that does not answer has one blocked call at a time. These are polling intervals, not guaranteed recovery times. A tier whose model folder is not there, or whose root is not mounted where the map says `mount: true`, is not checked.
- **While a job or scan runs on the tier.** Both agents go on looking every minute, since a share that stops answering hangs the job as well: the tier turns not reached after about a minute while the job still shows as running (issue 303). A look writes no file. The full check, whether due or called for by a change, waits until the job or scan ends, and until then the last write result stands. Not reached holds back new work only; the running job is neither stopped nor changed. A share too busy to list a folder within the ten seconds can show as not reached until the next look.
- **Report.** `read` and `write` (true, false, or null when not checked) with `read_why` and `write_why`, the operating system's reason, in `hello` and in `POST /api/agent/access` on the schedule, so a permission that changes is seen without a restart. A tier whose read check failed is reported as not reached, with the reason.
- **Read-only.** A tier entry in `agent.yml` may say `read_only: true`. The agent then skips the write check and reports the tier read-only, which the pages show as expected, not as an error. The service never gives that agent a job that writes there (a download, a removal, an import, or a copy whose destination is that tier), and the agent itself releases such a job if one reaches it; it may still be the reader of a copy out of that tier. Staging on it is not cleaned by that agent. The same can be set per tier and agent in the tier's settings on the Tiers page (issue 32, built 2026-12-12; "Each tier chooses its agent"), which narrows further and never grants.
- **A failed check is an error on that agent's tier.** The Agents page shows it per reported tier ("Write failed: Permission denied"); the Tiers page shows it for the agent that does the tier's file work now. The agent gets no job that needs the failed access: the job waits with the error as its reason, and `has_agent` (the download panel, the jobs list, the Tiers page) counts only an agent that may write the tier.
- **The local agent** runs the same checks on every tier with the Local agent box ticked and a root on its machine, on a thread of its own ("The worker's threads"), and keeps the result on the tier (`Tier.local_access`), cleared when the tier's folder or the box changes.
- **Protocol.** The checks came with protocol 2. A report without them (`read` and `write` null) still counts as not checked, never as failed; since protocol 5 every agent below 5 is refused ("Connection").

### Read speed

Built (issue 366). Each agent measures how fast the drive under a tier reads, and reports it with the tier. [ModelKnots](https://github.com/cmacnichol/ModelKnots) needs the figure to tell a model that was loaded from the drive from one that came out of the file cache. A figure below what an engine reaches would make it take normal loads for loads from memory, so in doubt there is none.

- **Nobody starts it.** An agent with nothing to do measures one tier that has no figure. It writes a test file of 4 GB with random bytes into the model folder, reads it three times with 8 threads, keeps the fastest and deletes the file (`agent/read_speed.py`).
- **The figure stays on the drive**, in `.modelharbor-speed-<agent name>` in the model folder, with the time and the drive's size. So neither a restart of the agent nor one of the service measures again, and another drive has none. A drive whose size changed is measured again. Delete the file to have it measured anew.
- **It goes last.** Before the test, every second while it runs and once at the end, the agent asks the service whether file work goes on at the tier or waits for this agent (`GET /api/agent/read-test`), and its engines whether one is loading a model or answering. Then the test stops, its file is deleted and there is no figure. It is tried again after a minute at the earliest. A model that is only loaded holds nothing back, since a front door may keep some loaded all the time. An engine that does not answer, or that has a model loaded and does not say whether it is answering, does.
- **The file cache is kept out.** On macOS with `F_NOCACHE`, on Linux with `O_DIRECT`. Before and after reading, the agent also asks the system how much of the test file is in the cache (`mincore`), and drops the figure when it is more than 1%. Only APFS and HFS+, ext4 and XFS are measured. Elsewhere, on Windows too, the report says that the cache cannot be kept out.
- **Not measured, with the reason in the report:** a network share, a tier that is read-only for the agent, a dry run, and a drive that the test file would fill above the tier's `high_water`.
- **The test file is handled like the one of the write check** ("Read and write checks"): a fixed name for each agent (`.modelharbor-speedtest-<agent name>`), a leftover removed first and never opened, created exclusively. No scan and no engine reads either file, because their names start with a dot.
- **The report** has `read_speed` in bytes per second and `read_speed_at`, or neither and `read_speed_why`. `GET /api/agents` and the Agents page show them.

Tried in a container on ext4, and on a real macOS host with APFS drives (2026-12-28), where the figures agreed with a separate reader to within 2%. In a virtual machine, the host may keep the file in a cache of its own, which nothing inside can see. The figure is then too high.

### The worker's threads

Built (issue 311). The service does its background work on three threads, so that a call on a share that stopped answering holds up only what needs that share:

| Thread | What it does |
|---|---|
| Housekeeping | Ends the claims of host agents that stopped reporting, reads the engines on the service's machine, brings the job list in line with what is wanted, gives waiting scans their reason, matches found models, checks for updates and applies them. It opens no tier folder. A worker pass in these docs is one round of this |
| File work | The local agent's jobs, scans, staging cleanup, views and read speed tests, one at a time |
| Tier checks | The local agent's looks and full checks, and the free space of its tiers, under the ten-second deadline |

- **A job or scan that hangs** keeps its claim and stays `running`: housekeeping ends only claims the local agent does not hold ("Claims and leases"). It goes on when the share answers. Cancelling it is seen by the job itself, once its call returns, and its staging is not cleaned before.
- **What waits behind it says so.** The local agent runs one job or scan at a time, so its other work waits, on healthy tiers too. The jobs list, the move requests and the scans show "waiting: the local agent runs one job or scan at a time, and job 12 (copy of chat-small, nas-flash) is running", and which tier of it is not reached. Host agents' jobs do not wait for it.
- **Stopping the service** waits for none of the three. A job in hand is released at its next chunk, or ends as interrupted at the next start.
- **The database** is never kept locked while a tier folder is opened, so a hung call cannot block the other threads or the pages.

Not covered: a request that writes a tier marker opens the folder itself, and so does reading what an oMLX engine on the service's machine serves from GGUF links.

### Copying out of the serving tier

A copy needs one agent that reads the source tier and writes the destination. In the planned layout the inference host's agent reads but does not write the NAS shares, and the download host's agent cannot see the inference host's SSD, so an artifact whose only verified copy is on the serving tier could not be copied colder (issue 33). Decided 2026-12-11: the download host reads the inference host's model folder.

1. **Share the serving tier's root read-only.** The root-plus-folder rule holds here too: the share is the root, and the tier's folder is under it. On the inference host, share the serving tier's root (for example `/opt/ai` on `ai-01.example.lan`, which holds the folder `models`) over SMB, read-only, to an account used only for this. Everything else under that root is readable through the share too, so give the serving tier a root that holds only its folder (for example a root `/opt/ai/serving` holding `models`, with that path in the inference host's own `agent.yml`) when the root holds anything else. On macOS: System Settings, Sharing, File Sharing, add the folder, and give that account Read Only.
2. **Map it on the download host's agent** under the serving tier's name, with `read_only: true`; the agent adds the tier's folder:

   ```yaml
   # agent.yml on the download host
   tiers:
     nas-flash: '\\nas.example.lan\models-flash'
     mac-ssd:
       root: '\\ai-01.example.lan\AI'   # the shared root; "models" is added
       read_only: true
   ```

   The agent holds no share credentials. If the NAS accepts the scheduled task’s service account, no saved credential is needed. For other cases see [Windows share credentials](../deploy/agent/windows/README.md#paths-in-agentyml).
3. **The tier marker must be visible through the share.** The marker is in the serving tier's model folder, under the shared root; `modelharbor-agent check` on the download host must report `mac-ssd` reached. Never write the marker through the read-only share: it is written by the inference host's agent (`init-tier`).

The routing above then runs such a copy on the download host's agent (the destination tier's agent, which also reads the source), and the NAS keeps a single writer. Until the share exists, the job waits and says what is missing, for example "waiting: no agent reads mac-ssd and writes nas-flash: workstation does not have mac-ssd in its agent.yml; ai-01 does not have nas-flash in its agent.yml; map the serving tier mac-ssd on workstation's agent (`read_only: true` is enough)". **Not done:** the check on the real hosts. When no agent is configured that reads the source and writes the colder tier, and the artifact has a source, the policy proposes downloading its locked commit to that tier instead, which only the user approves ([tiering.md](tiering.md), "Copy routing"; built 2026-12-12). The text above is then the proposal's reason, or, for a local artifact, the waiting reason. A copy whose agent is configured but not connected, or whose check failed, still waits with the reason above.

### Scans and imports

Built (issue 24, 2026-12-12) on this protocol; no outside tool (user decision 2026-12-11). What a scan and an import do to the files is [tiering.md](tiering.md), "Importing models already on a tier"; this section says how they reach an agent.

- **One implementation.** A scan is `scan_tier` in `agent/scan.py` (list the tier's model folder, recognise the found models, then read each GGUF variant's header hint, `agent/gguf.py`), called by the local agent and by `modelharbor-agent` alike. An import is an `import` job description run by `executor.run`, which calls `transfer.import_verified`; the local agent runs its imports through the same claim, executor and apply steps as a host agent, so it also checks the tier marker first.
- **Routing.** As in "Which agent runs a job": a scan needs the read check, an import the write check, so an agent that has the tier `read_only: true` scans it but never imports there (the import waits: "waiting for agent workstation, which has nas-flash read-only"). Only the tier's own agent is asked, never another agent that happens to map the tier.
- **Waiting.** A scan or import no agent can run now stays open, and `GET /api/scans` and the jobs list say which agent it waits for and why, from the same reasons the other jobs use: "is not connected", "does not reach nas-flash (…)", "cannot read nas-flash (…)", "cannot scan (it speaks protocol 2; scans and imports need 3): upgrade it", or "no agent works on nas-flash: choose an agent for nas-flash on the Tiers page, or tick Local agent for nas-flash …". Work for the local agent that waits its turn says what is running ("The worker's threads"). The worker's pass also stores the reason on the scan. A waiting scan starts as soon as an agent can run it.
- **A scan's claim.** `POST /api/agent/scans/claim` takes the oldest open scan of a tier this agent is to run, in one compare-and-set like a job's claim, with a claim id and a lease (`agents.lease_s`). It is not given while a running job holds a folder on that tier, and while it runs no job there is claimed (the folder lock). The answer carries the tier's name, folder and marker id and `covered`: the paths, relative to the model folder, that copy records already account for, so the agent leaves them out of its report as the local agent does. Before listing, the agent checks the marker; a tier it cannot open or whose marker is wrong fails the scan with the reason (the user scans again), it is not released.
- **Lease.** The agent sends `POST /api/agent/scans/<id>/progress` at least every two seconds of listing, and the ping names the running scan (`scan`, `scan_claim`); both extend the lease. A lease that runs out fails the scan ("the agent stopped reporting"); since a scan changes no file, nothing is unconfirmed, and a late report is refused (`409`). An agent that has had no answer for 80% of the lease stops scanning. A restarted agent's `hello` puts its claimed scans back in the queue (`released_scans`): an agent says hello only between tasks, so such a scan is not running.
- **Report in pages.** The found models go back in `POST /api/agent/scans/<id>/report` calls over the agent's own connection. A page holds up to 2,000 file entries (a found model's files and extras together) and up to 500 found models, whichever comes first, and a found model is never split, so one with more entries goes alone. The bounds live in one place, `agent/spec.py` (`SCAN_PAGE_FILES`, `SCAN_PAGE_MODELS`, `SCAN_PAGE_MAX`), which both the agent and the service import; the scan claim also sends `page_files` and `page_models`, and the agent never exceeds the smaller of those and its own. The service refuses a page with more than 10,000 entries or 500 found models (`413`) and one with a path that is absolute or climbs out with `..` (`422`). A found model may carry `hint`, what its GGUF header says (`name`, `basename`, `file_type`, `quantized_by`, `repos`); each field is bounded (at most 1,340 characters a hint, so about 670,000 a page at most), and the service cleans a reported hint with the same bounds and drops a malformed one rather than refusing the page.
- **Page numbers.** Each page carries `page`, counted from 0 within the scan's claim. The service keeps the pages on the scan by number and records them together when the page marked `final` arrives, so a scan cut off half-way records nothing. A page it already has (the agent retried after a lost answer) is acknowledged and not kept again; a page past the next expected one is refused (`409`), which stops the agent. A repeat of the final page after the scan was recorded is acknowledged and records nothing more. A page with `error` ends the scan as failed.
- **Cancel.** Cancelling a running scan sets it cancelled at once, as on the local agent. The next progress, ping or report answer says `cancel: true`; the agent stops listing, and nothing is recorded.
- **Import safety.** The import is the only step that moves files. Its description names the found model's folder (`source`, on the same tier) and `on_disk`, where each lock file is in it; the agent confines both to the tier root. Every file is hashed before any moves, and a file, or a link, whose real place is outside the tier root, or a library place that resolves outside it, fails the job before anything is hashed. Before the first move the agent reads the tier marker again and needs the claim confirmed ("No irreversible step without a recent answer"); cancel is seen between files while hashing. A mismatch, a cancel or a lost claim leaves every file where it was. On a sha256 mismatch the agent hashes the remaining files too and sends `found_hashes` with the failed result: path under the found model's folder -> sha256 as read, at most `IMPORT_HASHES_MAX` (2,000) entries (`agent/spec.py`). The service treats it as untrusted: a report that is not a map of strings, has more entries than the lock has files, or holds a value that is not 64 hex characters is dropped whole, and entries for paths that are not the found model's files are left out; the job's failure is applied either way. Every end of an import leaves the found model where the user can act on it: done makes it imported; failed, cancelled (also when the agent, stopping during the cancel, reports the job released, and when a restarted agent's hello ends a cancelling import) and cancelled while queued put it back to new; an ordinary release queues the same job again and the found model stays importing until it runs. A lease that runs out during an import marks its copy record `partial` and returns the found model to the list; a late `done` with the current claim is still applied. Moving a file an engine has open is not checked for: on Windows the move fails and so does the job.
- **Predictable names.** A file the agent writes at a name it chose (a kept import file's `.<name>.modelharbor-copy`, a copy's staging files) is created the way the write probe is: an entry already there is unlinked first (a link itself, never what it points to; a folder there fails the job), then the file is created exclusively without following a link. Every kept file is copied before any is placed or moved, and hashed as it is written and checked against the hash just read before its rename, so a copy that fails or comes out different moves nothing and leaves no temporary file. A link at a staging folder's own name is unlinked, never emptied through. A download's staging folder is kept for a retry, so before a download (re)starts every link in it is unlinked; regular partial files stay and resume.
- **Protocol 3.** Scans and the `import` op came with protocol 3; the job description gained `on_disk`. An agent lists `scan` and `import` in its hello `ops`; an agent that lists no ops gets copy, remove and download only. Since protocol 5 every connected agent speaks 3 or later, so only the list counts. The optional `hint` on a found model (issue 23) did not bump the protocol: a protocol 3 agent that sends none is accepted and its found models have no hint until a newer agent scans again, and a service that does not know the field ignores it. Nor did `found_hashes` on a failed import's result (issue 25): an agent that sends none leaves the service no hashes to look for the files' commit with, and a service that does not know the field ignores it.
- **Protocol 4.** An `import` job description may carry `keep`: the lock paths whose file another copy on the tier needs where it is, which the agent copies into the library folder and leaves in place ([tiering.md](tiering.md), "Importing models already on a tier"). A protocol 3 agent would have ignored the field and moved those files; since protocol 5 no such agent is connected, so the check that held those imports back went with it.
- **Protocol 5.** Tier folders ("Tier paths"): a tier's value in `agent.yml` is its root, and the service sends each tier's folder (`GET /api/agent/tiers`, the hello answer, `folders` in a job's description, `folder` in a scan's). The tier report gained `root`, `folder`, `mount` and `mount_source`, and its `path` is now the model folder. An older agent would take the root for the model folder, so the service refuses every agent below 5 (decided 2026-12-13): its `hello` and every other agent call but the health ping get `426` (issue 153: tier and engine reports, job and scan progress and results, claims, `ready`, `tiers` and `aliases`), so nothing it reports is kept; its ping still shows it alive, so the Agents page can ask to upgrade it, but extends no lease. Engine reports it stored before it was refused (a hello at 5, then one below) are kept but ignored while it is refused (decided 2026-12-14): no model is in use, loaded or served by an engine profile on their word, so they block no removal; the Agents page lists none of its engines, and the Engines page shows each as `needs upgrade`. The refusal is recorded at each hello (`Agent.refused`), so after an accepted hello its reports count again. It counts as not connected, so its tiers' jobs go to the local agent where allowed or wait with "speaks protocol 4; the service needs 5 or later: upgrade it". `agents.min_protocol` in `harbor.yml` can raise the minimum, never lower it below 5. Agents and the service are upgraded together.
- **`alias` (issue 97), no new version.** An engine report's model may carry `alias` (the alias a llama-swap model's `cmd` makes ready through `modelharbor-agent ready`), and a `remove` job's description carries the artifact's `alias` for the fresh engine read before the removal (step 10). An agent that sends or reads neither guards by folder as before, and a service that does not know them ignores them. `GET /api/agent/aliases` is a new read-only call that only `check` makes.
- **`views` (issue 268), no new version.** An agent that can make [views](#views-for-builds-omlx-cannot-reach) lists the op `views` in its hello, and an engine report's model may carry `view`, the name of the view it was loaded from. An agent that lists no such op makes none, and one that meets an older service (`404`) stops asking until its next hello.
- **`read_speed`, `read_speed_at` and `read_speed_why` (issue 366), no new version.** A tier report may carry how fast the tier's drive reads and when that was measured, or why it was not ("Read speed"). An agent that sends none has not measured. One that meets an older service (`404` from `GET /api/agent/read-test`) measures nothing until its next hello.
- **`commit` and `commit_note` (issue 344), no new version.** A hello may carry the commit the agent was built from, and why that is not known or not all there is to say ([architecture.md](architecture.md#version-and-commit)). For an agent that sends neither, the Agents page says that it does not report it. A service that does not know them ignores them.
- **Not done.** Running it on the real hosts.

### One job, self-contained

The service turns a transfer job into a job description that needs no catalog access to run:

```json
{
  "v": 1,
  "job": 412, "claim": "c7f3e1a0", "op": "copy",
  "source": {"tier": "nas-flash", "dir": "hf/owner/repo"},
  "dest":   {"tier": "mac-ssd",   "dir": "hf/owner/repo"},
  "staging": ".modelharbor-staging/job412-c7f3e1a0",
  "files": [{"path": "model-Q4_K_M.gguf", "size": 4920000000, "sha256": "…"}],
  "delete_after": ["model-Q4_K_M-old-shard.gguf"]
}
```

- `v` is the job description's version; `claim` is a random id the service gives each claim of a job (see "Claims and leases").
- A download has `"fetch": {"repo": …, "revision": …, "endpoint": …}` in place of `source`, and `"resume_from"` naming an earlier claim's staging folder when a download can resume.
- `reuse` (copy and download) maps lock paths to the sha256 the file already in the destination folder must have to be kept there instead of transferred: the unchanged files of the older revision the job replaces in place ([tiering.md](tiering.md#applying-an-update)). The agent hashes each before its free-space check, transfers every one that does not agree, and looks at the kept ones again just before the first file changes. Its result gives their size as `bytes_kept`, also when it releases the job for too little free space, and the job stores it. A description without the field, or an agent that does not know it, transfers every file.
- `delete_after` lists the files only an older revision had (today's `_replace_superseded`). The service compares the names exactly, so a file renamed only in letter case or Unicode form is listed under its older name. The agent leaves such a file alone when it is the same file on disk as one the job placed, and deletes it when the file system keeps two. For a remove job, `files` is already the artifact's own files with the ones another copy shares left out (today's `_shared_paths`).
- The service works these lists out when the job is claimed and applies the result when the job finishes: copy record state, the superseded copies' records, byte counts, and for a download the sha256 of files the lock had no hash for.
- **A failed removal.** A remove job's result says `touched` only when at least one of its files was deleted. A removal that fails before deleting any (a file in use, a folder the agent may not write) leaves its copy record `verified`; one that fails part way leaves it `partial`, never `missing` while files are on the tier. Either way the copy still occupies the tier, so the removal stays wanted, a move request that called for it is not done, and Retry runs it again: files already gone are skipped. An agent older than this sends `touched` for every removal it started, which the service takes as part way (issue 100).
- **Folder lock.** Because the lists are fixed at claim time, a running job holds the folders it touches: its destination folder and, for a copy, its source folder too. A job is not claimed while one of its folders is held by a running or cancelling job, a running import, or a scan of that tier. An import holds its library folder like any job; a scan holds its whole tier, and is not claimed while a running job holds any folder there.

### Claims and leases

- **Claiming is atomic.** `claim` picks the job and marks it running under the agent with one compare-and-set, `UPDATE … WHERE id = ? AND state = 'queued'`, retried with the next job when it changes no row. On PostgreSQL a second claimant's update of the same row waits for the first to commit and then finds the state changed, so the same statement is correct there without `FOR UPDATE SKIP LOCKED` (tested on both). The worker's claims for the local agent go through the same code. The service runs as one process; expiring leases and the worker pass assume it.
- **Claim id.** Each claim gets a new random id, returned in the job description. `progress` and `finish` carry it; the service answers `409` to a call whose claim id is not the job's current one (the job was retried or claimed again). An agent that gets `409` stops the job before its next irreversible step and deletes its staging.
- **Lease.** A claim has a lease, `agents.lease_s` in `harbor.yml`, 10 minutes by default. Both `progress` and the health ping (which names the running job and its claim id) extend it, so a long hash with no progress report keeps its lease as long as the agent is alive.
- **No irreversible step without a recent answer.** The agent notes when the service last answered one of its calls for the job. Before each rename into place and each deletion, it needs an answer younger than 80% of the lease; without one it holds the job (staging kept), keeps trying to report, and does nothing irreversible. When no answer has come for 80% of the lease, it stops the job: a copy's staging is deleted, a download's is kept for a resume. The service therefore expires a lease only after the agent has stopped touching files.
- **Lease expiry.** The job is marked failed ("the agent stopped reporting"), or queued again for an automatic retry when nothing is known to have been placed or deleted ([tiering.md](tiering.md#automatic-retries)). The service does not know which files changed, so every copy record the job could have changed becomes unconfirmed: `partial` for the copy a remove job was removing (files may be left, so the removal stays wanted and a retry finishes it) and for the destination of a copy or download and for a superseded copy whose files `delete_after` would have trimmed. None counts as verified, so no guard counts on it. Copy records left `transferring` by the job are settled the same way. The exception is a job that asks before it changes files on the serving tier and was never told to go ahead (step 10): the copy it was to remove or replace is as it was and stays `verified`. So is the copy a `repair` was adding missing files to, always: it has every file it had. The local agent's claims have no lease (next item).
- **The local agent's claims** (issue 312). It runs in the service's process, so its claim ends with the process, not with a lease, and it knows itself which job or scan it is running. What it does when the database refuses a save (another connection holds SQLite's write lock, PostgreSQL is away):
  - *Progress.* The job goes on, the log says so, and the next save writes what this one held. A cancel is seen as soon as the state can be read.
  - *The record that files are about to change.* Written before the first rename or deletion on every tier, not only on the serving tier. When it cannot be saved, no file is changed and the job goes back to the queue.
  - *The result.* Kept in the process and saved by a later pass of its thread, before the local agent starts anything new, until it succeeds. The job shows as running until then and ends with its true outcome; no file is transferred again.
  - *The result of a scan.* Not kept. The scan ends as failed at the next pass, and the user scans again.

  Any other job or scan that is claimed here and that the local agent does not run is ended (`jobs.fail_interrupted`), at the start of the service and before the local agent starts anything new. A job ends as failed, or as cancelled when the user had cancelled it, and the user retries it (no automatic retry); the reason says that the service stopped only when it did. Once the record above was saved, the copy records are settled as for an expired lease: the copy a removal was deleting is `partial`, and so is an older revision being replaced. Without it no file was changed, so every verified copy stays as it was. A result kept in the process is lost when the service stops before it is saved, and the job then ends this way.
- **A late finish.** A `finish` that arrives after the lease ran out, with the job's current claim id, is accepted and applied as if on time, and the job's detail says it came late. A job that waits for an automatic retry of that claim keeps the claim id, so its late result is accepted too. The user's Retry, or the next claim, gives the job a new claim id, and only then is a late result refused.
- **A lost claim answer, an agent restart.** The answer to `hello` lists this agent's running and cancelling jobs with their claim ids. An agent that starts, or whose claim call got no answer, sends `hello` and releases every listed job it is not running (a download's staging is kept for a resume). If such a job had been told to go ahead with a change on the serving tier, the copy it was removing or replacing becomes `partial`, because some files may be gone. A job is never resumed half-way by a restarted agent.

### Releasing and cancelling

- **Release.** An agent releases a job it cannot run now: a tier not reached, too little free space, an engine using a model it would remove. A share that stops answering during copy staging also releases the job while its destination files are untouched: a timeout, or, on Linux and macOS, an input/output, stale-handle or unreachable-host error on a file of a tier whose root is on a network share (a `soft` NFS mount on Linux gives the first; `mounts.on_share` reads the mount table before the copy starts). The same error on a disk of the machine itself fails the job, since running it again would not help. Once placement begins, an I/O failure still requires review and Retry. A job that ends `failed` says whether the failure is `temporary` and, when the source asked for it, the `retry_after` seconds; the service then queues it again by itself ([tiering.md](tiering.md#automatic-retries)). An agent that sends neither is as before. A released job goes back to queued with the reason as its wait and a back-off: it is not handed out again for one poll interval, doubling up to 15 minutes. A job released for too little free space leaves that back-off early, and its next back-off starts afresh, when room is made on the tier: at once when a removal there finishes, and when the agent that is to run it reports free bytes that cover the job and its margin (the local agent reads them itself on every worker pass). The agent still measures the disk again before it writes anything. `claim` skips jobs in back-off and blocked jobs, as `next_job` skips blocked jobs today, so one job cannot hold the head of the queue.
- **Cancel.** Cancelling a running job sets it to **cancelling** (a new job state). The next `progress` or ping answer tells the agent to stop; it stops between chunks, deletes a copy's staging (a download's is deleted too, since a cancelled download does not resume), and finishes with `cancelled`, and only then does the service mark the job cancelled and clear its copy records. A cancelling job keeps its lease: if the agent never reports again, lease expiry ends it as above.
- **A result after a cancel.** A `done` that arrives for a cancelling job is applied as done, since the files are already in place, and the job's detail says the cancel came too late.

### Staging

- Staging is named by job and claim id (`.modelharbor-staging/job412-c7f3e1a0`), so two claims of the same job never share a folder, even when a retry runs on another agent while the first one is still stopping.
- A download that resumes is given the earlier claim's folder in `resume_from`; the agent renames it to its own staging name before writing (a rename on the same filesystem), and starts afresh when the rename fails.
- **The service decides what is deleted.** Staging of a finished, failed, released or cancelled claim that will not be resumed goes on a cleanup list. The answers to `hello` and `claim` give an agent the cleanup entries for tiers it reaches, and the agent deletes those folders and nothing else under `.modelharbor-staging`; it never deletes a folder because it does not recognise it. The local agent works from the same list.

### Connection

An agent is added on the Agents page first. That creates its **token**: generated by the service, or typed in by the user, and shown once. The service keeps only its sha256.

- **Where the token lives on the host.** The agent reads it from `MODELHARBOR_AGENT_TOKEN`, or from the file named by `MODELHARBOR_AGENT_TOKEN_FILE`. The file is the way for services: it is written at install, readable only by the service account (mode 600, or an ACL on Windows), and holds `HF_TOKEN` and engine admin keys as well. The token is never in `agent.yml`, on a command line, or in a service definition kept in a repository.
- **Transport.** The agent refuses an `http://` service address unless it is a loopback address, or `allow_http: true` is set in `agent.yml`, which it logs as a warning at every start. The service must know the name in that address: a `403` that names `allowed_hosts` means it is missing there ([README](../README.md#security)).
- The agent calls the service's address from its config file; ModelHarbor never connects in to it. Every call carries the token as a bearer token, and the token says which agent is calling.

| Call | Agent sends | Service does |
|---|---|---|
| `GET /api/agent/tiers?names=a,b` | (nothing) | Read-only, for the tiers named: each one's `folder`, `marker_id`, the folders of its verified copies, whether its marker was written, `read_only` when the user set it read-only for this agent, and `serving`, whether it is the serving tier. The agent reads it before the checks of each `hello`, and `check` and `init-tier` read it too |
| `GET /api/agent/aliases?name=a&name=b` | (nothing) | Read-only, for `check` (step 5): which of the named aliases it knows (`known`), meaning a current artifact that is not removed, and which not (`unknown`); at most 500 names (`422` beyond) |
| `POST /api/agent/hello` | agent version, the commit it was built from, protocol version, the job ops it can run, OS, and for each tier in its map: `root`, `folder`, `path` (the model folder), `mount`, `mount_source`, present, the marker it found and why not, free and total bytes, `read_only`, and the read and write checks (`read`, `read_why`, `write`, `write_why`) | Records the agent as seen, what it reaches and its checks; answers with the poll, ping and lease settings, the marker id and the folder of each tier in its map (`markers`, `folders`), this agent's running and cancelling jobs with their claim ids, and its cleanup list (tiers it may write only). Answers `426` with the minimum version when the agent's protocol is below 5, keeping nothing it reported |
| `POST /api/agent/access` | the same per-tier report as `hello`, sent when the 30-minute checks ran, and at once when a tier's root, mount, folder or marker changed (seen after a released or failed job or scan, or at the one-minute look) or its free space moved: any change after a job that was done or cancelled, and 1 GB or more (`SPACE_CHANGE_BYTES`) at the one-minute look | Records it as `hello` does, and ends the back-off of jobs that waited for room the report shows ("Release") |
| `POST /api/agent/ping` | its state (`idle`, `running` with the job id and claim id, or the scan id and claim id; `stopping`), version, seconds since it started | Records the ping, marks the agent active and extends the named job's or scan's lease; answers with the ping interval, `{"cancel": true}` when that job is cancelling or that scan was cancelled, and `{"hello": true}` when it wants a fresh `hello` (which also reruns the read and write checks) |
| `POST /api/agent/scans/claim` | (nothing; protocol 3) | Takes the oldest open scan this agent is to run (see "Scans and imports"), and returns the tier, its marker id and the covered paths; `204` when there is none or the agent does not run scans |
| `POST /api/agent/scans/<id>/progress` | claim id, the current step | Extends the lease; `{"cancel": true}` when cancelled; `409` for a stale claim |
| `POST /api/agent/scans/<id>/report` | claim id, page number, one page of found models, `final`, or `error` | Keeps the page by number (a repeat is acknowledged, not kept twice); on `final` records the scan, on `error` fails it; `{"cancel": true}` when cancelled; `409` stale or a page that skips ahead, `413` over the bound, `422` malformed |
| `GET /api/agent/read-test?tier=a` | (nothing) | Read-only: `hold`, why the agent is not to measure that tier's read speed now, or null, and the tier's `high_water` ("Read speed") |
| `GET /api/agent/jobs/next` | (nothing) | The job `claim` would give this agent now, without claiming it: for `run` without `--execute` |
| `POST /api/agent/jobs/claim` | `cleaned`, the cleanup entries done; `asks`, true from an agent that sends `guard_reports` before it changes a guarded file (step 10) | Takes the oldest queued job this agent is to run (rules above, skipping back-off, blocked and folder-locked jobs, and ops the agent did not list), checks the guards again (`jobs.wanted`, `jobs.blocked`), marks it running under this agent with a claim id and a lease, and returns its description and the cleanup list; `204` when there is none |
| `POST /api/agent/views/claim` | `force`, true at its start and after a job | From an agent that lists the op `views`: holds the serving tier for it and answers with the views to make and the names to keep ("Views for builds oMLX cannot reach"); `204` when there is nothing to do, a job or scan works there, or another agent is to do it |
| `POST /api/agent/views/report` | claim id, the names of the views that are there, and why the others are not | Records them, so those builds are offered, and lets the tier go; `409` when it was no longer held |
| `POST /api/agent/jobs/<id>/progress` | claim id, bytes done, the current step; `guard_reports`, and `released`, just before a guarded change | Saves both, extends the lease, answers `{"cancel": true}` when the job is cancelling; with `guard_reports` also `guard`, the reason not to go ahead or null, and `release`, the aliases the front door has to release first; `409` for a stale claim |
| `POST /api/agent/jobs/<id>/finish` | claim id; `done`, `failed` with the reason, `released` with the reason, or `cancelled` | Applies the result (also after the lease ran out, see "A late finish"); a released job is queued again with its back-off; `409` for a stale claim |

- **Text longer than its column** (issue 71). The service stores reported text in columns of fixed length; `catalog/limits.py` reads each length from the schema, and request models take the same lengths. Display text is cut to fit: the version, OS and ping state, a job's or scan's step, reason and error, and the model name an engine gives. A name that finds or matches something is never cut: `POST /api/agent/engines` answers `422` naming an engine or profile name that does not fit, and nothing of that report is kept; `finish` answers `422` for a reported sha256 that does not fit; in a scan report, a found model whose folder, key, layout, format, quantization or a file name does not fit is left out and the rest are recorded, the finished scan's detail saying which and why (shown in Found on disk), and a location hint (repository, commit) that does not fit is dropped and the found model kept. The local agent's scans go through the same check, and an engine of its own whose name does not fit is skipped with a warning in the log.
- `has_agent` (tiers and jobs in the API) is true when an agent that would run the work is connected, or the local agent would. For a tier, that agent must also be allowed to write it by its read and write checks.
- **How an agent learns its tiers' folders** (protocol 5). At each `hello` the agent first reads `GET /api/agent/tiers` for the tiers in its map, takes each tier's `folder` (and `read_only`), runs its checks on root plus folder, and then sends `hello` with that report. The hello answer repeats the folders; one that differs from what the agent used (changed in between) makes it say `hello` again before its next claim. When a tier's folder changes later, the service answers the next ping with `{"hello": true}`, since the agent's last report names another folder. A job's description carries the folders of its tiers and a scan's the folder of its tier, so a job never runs on a folder the agent assumed; a job whose root, mount or folder the agent cannot find is released with the reason.
- **Versions.** The job description and `hello` carry a protocol version. The service refuses `hello` and `claim` to an agent below the minimum (5 since tier folders; "Scans and imports", "Protocol 5"), and hands an agent only ops it listed, so a later op (import and scan since protocol 3, engine jobs) never reaches an agent that cannot run it. Upgrading an agent is done on its host (`uv tool upgrade`, then a service restart); the Agents page shows each agent's version and flags one that needs an upgrade.
- New records: an `agent` table (name, sha256 of the token, last seen, last ping, the state the last ping gave, when it last became active or inactive, version, protocol version, ops, OS, reported tiers with path, presence, reach and free space, revoked); on `Tier`, `agent_id`, `marker_id` and when the marker was written; on `TransferJob`, `agent_id`, `claim_id`, `lease_until`, `not_before` (the back-off, or the wait for an automatic retry), `retries` and `wait_reason`; a `staging_cleanup` table (tier, folder, since); the `cancelling` job state. Every rule that depends on a foreign key (an agent is removed only when no tier chooses it) is also enforced in code, which gives the reason.
- The agent routes always require an agent token, whatever the rest of the API does about access control (plan, "Access control"). Behind a reverse proxy with single sign-on, `/api/agent/` must reach the service without the sign-on step, since an agent cannot sign in. The routes that manage agents and choose a tier's agent are admin routes (step 4).

### Health ping

A host agent tells the service it is alive with `POST /api/agent/ping`, on a fixed interval, whether or not it has work. This is what decides whether the agent is **active**.

- **Its own timer.** The ping runs on its own thread, apart from the job loop and the engine reads, so a 50 GB copy, a long hash, a slow share or an engine that does not answer does not make the agent look stopped. It starts as soon as the first `hello` is answered.
- **Interval.** The service sets it in the answer to `hello` and to each ping: 30 s by default, a setting in `harbor.yml` (`agents.ping_interval_s`). The agent uses what it was last told.
- **Active / inactive.** The service holds an agent active while its last ping is less than three intervals old (90 s by default), and inactive after that. An agent never pinged is shown as never connected; a revoked one as revoked, whatever it sends.
- **After the service starts.** For three ping intervals after the service starts, an agent that was active when the service stopped counts as connected, so the local agent does not take its tiers' jobs before the agent's first ping. The last ping is kept in the `agent` table across restarts.
- **What inactive changes.** The agent is not connected: unclaimed jobs on its tiers go to the local agent where the tier allows the fallback, or wait, and `has_agent` turns false. A job it already claimed keeps its lease, which only runs out after the lease length without a ping or progress (see "Claims and leases"), so a short network gap fails nothing. A job the fallback has claimed stays with it when the agent comes back.
- **What changes are kept.** Each change between active and inactive is logged with its time, and the Agents page shows it ("inactive since 14:02").
- **Asking for a `hello`.** The service answers `{"hello": true}` when it has had no `hello` from the agent since the service started (its tier map may have changed meanwhile), when the agent's ping gives a version different from its last `hello`, or when something the `hello` answer carries changed: a marker id written, a tier renamed or added to the agent. The agent sends `hello` before its next claim.
- **Failures on the agent side.** A ping that gets no answer is not retried at once; the next one goes at the next interval. The agent logs the first failure and the recovery, not every miss. A `401` means the token was replaced or revoked: the agent stops claiming, does nothing irreversible in a running job (which therefore stops at 80% of the lease, as above), logs why, and keeps pinging at the interval so it resumes when a valid token is set and it is restarted.
- **The service's own health** (`GET /api/health`) does not depend on any agent: an inactive agent never makes the service unhealthy. Nor does the container's health check ([architecture.md](architecture.md#deployment)), so the orchestrator does not restart the service for it. `GET /api/health` adds a count of active and inactive agents for monitoring.
- **The local agent** has no ping: the worker records a heartbeat in the process on each pass, and the Agents page shows it the same way (active while the worker runs).

### Agents page

A new section of the app beside Tiers and Settings. It lists the local agent and every configured agent.

**Install an agent** (issue 143, built 2026-12-14). A collapsed panel above the list: one section per OS (the browser's own first) with the first command (`uv tool install` of the backend package, from `GET /api/agents/install`), links to that OS's page and service file under `deploy/agent/`, and an `agent.yml` to start from with this service's address (`allow_http: true` is added when the address is plain http, as an agent would refuse it otherwise; never a token). It ends with a commented `engines:` example, a front door and a plain engine. The box shown after adding an agent has the same text with the agent's name; the service writes both (`starter_config`). The OS pages and [deploy/agent/README.md](../deploy/agent/README.md) own the full steps; the panel repeats none of them. The links and the command point at the git tag in `agents.release_tag` (harbor.yml) when one is set; with none they point at the default branch, and the panel says that the branch may be newer than the service. `agents.repo_url` names the repository (default: the public one).

| For each configured agent | |
|---|---|
| Shown | Name, active or inactive with the time of the last ping and of the last change, what the last ping said it was doing, version and [commit](architecture.md#version-and-commit), protocol, OS, each tier it reports with its root there, the folder and the model folder they make, whether the root is a mount point and its source, reached or not and why, its access (read, write, read-only by its `agent.yml` or by the tier's settings on the Tiers page, or the failed check with the reason), free space, how fast its drive reads, the tiers that chose it, the job it is running |
| Add | A name, and a token to generate or type in. The page then shows the token once, with the config file and environment variable to put on the host |
| Replace the token | The old one stops working at once |
| Replace or revoke while a job runs | The running job's calls are refused, so the agent does nothing irreversible and stops; the job ends by lease expiry, as in "Claims and leases" |
| Revoke | The agent's calls are refused; tiers that chose it fall back or wait |
| Remove | Only when no tier chooses it (checked in code; see "Connection") |
| Loaded models | Only the models its engines report loaded, each listed once, with its artifact and whether it is busy. The engines themselves are on the [Engines page](#engines-page) |

The local agent has one row: built in, no token, the version and commit of the service it is part of, the tiers it works on or is the fallback for, its root for each of those tiers (`local_roots` in `harbor.yml`, or the one kept at the upgrade), its access to each model folder, and the same Loaded models list for this machine. Which agent a tier uses is set on the Tiers page, not here.

### Engines page

Built 2026-12-13 (issue 139). A section of the app beside Agents, read by `GET /api/engines`. It lists every engine an agent watches, grouped by host (the local agent first, as "This machine", then each host agent by name; a host with no engine is left out), from what the agents reported on their engine poll (step 10). The service never polls an engine or connects in to an agent. The page can approve an immediate [oMLX refresh](#omlx-on-macos-researched-2026-12-11).

| For each engine | |
|---|---|
| Status | `reachable` or `not reachable` by the last report (with the engine's error and when it last answered); `stale` when no report came for three engine intervals (`agents.engine_interval_s`), so its agent stopped reporting, and the last report still guards (fail safe); `not reported` when its agent lists it in `hello` and has not reported it yet. An engine its agent no longer lists is gone from the page (see "Fail safe", step 10); a badge says when the agent does not list an engine whose report is kept (an agent refused for its protocol lists none) |
| Last seen | The age of the last report |
| Engine endpoint | Engine type, the URL the agent reads, where its activity comes from (`api`; `log` for a log file, which no adapter reads yet), and who has its models loaded and unloaded: the front door it is behind, else the engine itself (`loads: itself`) or the host that started it with its model (`at-start`) |
| Clients use | `client_url` and `restrictions` from the engine's entry, and nothing else; behind a front door, from the front door's entry ("Client access", step 10) |
| Supported, Not supported | The [capability report](#10-engine-monitoring-which-models-are-in-use) of its last answer; "not reported" for an older agent |
| Web UI | A link to `ui_url` from the engine's entry in `agent.yml` (`engines` in `harbor.yml` for the local agent), only when the user configured one: the agent reports it with each engine and never calls it, and the service keeps it only as an `http(s)` URL that fits its column whole, else no link |
| Views not listed | A badge on an oMLX that answers but lists none of the [views](#views-for-builds-omlx-cannot-reach) made for it, with the folder to add as its second model folder. Behind Berth it can also mean that Berth has not had oMLX look again yet |
| Models | The in-use guard's own rows (`engine_state`), each with the artifact it was matched to or "unknown model" (see the [guard](tiering.md#guards)), loaded and busy, and for a loaded one the engine that really runs it where the report says so |
| Engines (a front door's card only) | The engines Berth says it has, each with its type, whether it answers, and the models in its memory that Berth did not load ([why they matter](#front-door-hooks)). When Berth does not know those for an engine, the card says what that holds back. With an older Berth or agent it says that an oMLX behind it needs an entry of its own. In the answer: `behind`, and `past_front_door` on a model |
| Workloads (a front door's card only) | What its workloads point to, which the guard keeps in use also while nothing is loaded: the name, the alias and the draft's alias, each marked when no artifact in the Library has it. When the front door did not answer its agent's last read, or no read came, how old its last answer is. "It has no workloads" is what it answered; "Not reported yet" means that it never said |
| Active profile | The active engine profile its reports made, or one written by hand for that host, with its artifact |

The workloads are `workloads` in the answer, only for a front door: what it last reported (`entries`, `null` when it never did), when, and its age. MCP clients read them too ([tiering.md](tiering.md), "Move requests").

The service keeps how each engine is reached and whether it answered in an `engine_status` table (one row per agent and engine, written on every report, reachable or not). The guard reads `engine_state`, so an unreachable engine still keeps its last loaded models; it reads this table only to know whether a [front door](#front-door-hooks) answers, and whether an engine that does not answer the fresh read is known to be down (step 10). Removing an agent deletes its rows, and an engine its agent no longer lists loses its row ("Fail safe", step 10).

### Unwatched serving tier

Built 2026-12-23 (issue 309). ModelHarbor knows which models are loaded only from the engines an agent lists. The serving tier is **unwatched** when neither of these holds (`tiers/unwatched.py`, the one place that decides it):

- An agent that works on the tier lists an engine, of any type. An agent works on it when it is the tier's chosen agent, or maps the tier and may write it. The local agent works on it when Local agent is ticked for the tier; its engines are those in `harbor.yml`.
- Any agent, the local agent included, lists a front door (type `berth`), even an agent that maps no tier.

A read-only mapping does not count: it is how another host copies out of the serving tier, and that host's own engines say nothing about the inference host. A revoked agent and one refused for its protocol never count. An engine that is listed counts whether it answers or not; its status is on the Engines page. With no serving tier nothing is unwatched. With a serving tier no agent works on, it is.

| Where | While it is unwatched |
|---|---|
| Engines page, `GET /api/engines` (`unwatched`) | A warning with the tier, the hosts whose agents list no engine, the reason and what to add, also when other hosts list engines |
| Library, catalog API (`in_use_unknown`) | A model with a copy on the serving tier (not `missing`) that nothing puts in use reads "Not known" with the reason, not "Not in use". The In use filter and its counts go on meaning known to be in use |
| Remove model | The confirmation says that use is not known. It refuses nothing |
| MCP `get_model`, `list_in_use` | `in_use_note` and `note` say it in words |
| `modelharbor-agent check` | A warning when its `agent.yml` lists no engine and maps the serving tier, which it may write. The exit code stays the same. It sees only its own `agent.yml`, so it also warns when another agent reports the engines. An older service does not say which tier serves, and then there is no warning |

**It holds back nothing.** The guards, proposals and jobs are the same as without the warning: a removal the user confirms goes ahead, and so does an automatic demotion or replacement, also of a model an engine has loaded.

## Steps

Each step ends with `uv run pytest` and `uv run ruff check` passing (and `npm run build` where the UI changes), and can be merged on its own. Steps 1 to 3 add nothing to manage: step 1 changes how a copy's path is stored and shown, step 3 adds cancelling a running copy and the tier marker's **Write marker** button.

**Order: macOS first, then Windows, then Linux** (user decision 2026-12-11). The inference host is a Mac, and the serving tier, the engines and the in-use guard's data are all there, so the first working agent is the one on the inference host.

| Part | Steps | Ends with |
|---|---|---|
| 1. macOS | 1 to 11 | The inference host's agent runs as a LaunchDaemon, stages models to the serving tier, removes them from it, and reports its engines' loaded models and usage |
| 2. Windows | 12 | The download host's agent runs as a scheduled task and takes the NAS tiers' downloads and removals |
| 3. Linux | 13 | An agent runs as a systemd unit on a Linux host |

- Shared code stays portable from step 1: `pathlib` paths, no POSIX-only calls outside a check that names its OS, and nothing that assumes `/` or `\`. Parts 2 and 3 add each OS's checks, service template and tests; they do not rewrite part 1.
- Steps 1 to 7 are the same on every OS; in part 1 they are built and tested on macOS (and on the developer's machine, whatever it runs).
- Until part 2, where the inference host may only read the NAS shares, the NAS tiers keep the local agent as their fallback (the service's machine mounts them) for downloads and removals; otherwise those jobs wait. Copies to the serving tier need only read access to the NAS and run on the inference host's agent.

### 1. Copy paths relative to the tier root

- `Copy.path` holds the folder relative to its tier's root with `/` separators (`hf/owner/repo`), as `FoundModel.path` already does.
- `copy_dir` returns the relative folder; callers join it to a root.
- **Migration, once at startup.** Every writer today sets `Copy.path` from `copy_dir`, so the new value is computed from the artifact (`copy_dir` relative), not by cutting a prefix off the old one. The old value is then compared with the tier root joined to the new one, both normalised (either separator; case ignored for a Windows-style root, also when the service runs on Linux). Equal: the row is rewritten. Different: the row is left, marked as not matching its tier, logged, and shown in the Library; no job runs on that copy (a remove there could miss a shared projector, since shared files are found by comparing folders) until the user fixes the tier root or removes the record.
- After this step a tier root can change while copies exist without leaving stale absolute paths behind.
- The API shows a copy's path in the tier's own style through `tiers/paths.py`.

### 2. Split the local agent

- `agent/spec.py`: the job description and result as plain dataclasses, with JSON in and out. No imports from the catalog.
- `agent/executor.py`: `run(spec, roots, report, fetch)` for copy, remove and download, calling `transfer.py`. `report` carries progress and status and raises `Cancelled`. No database, no FastAPI.
- `tiers/dispatch.py` (service side): `claim(session, agent)` picks and guards a job and builds its description; `apply(session, job, result)` writes the outcome. The guard re-check, `_shared_paths`, `_replace_superseded` and the copy-record transitions move here from `LocalAgent`.
- `LocalAgent` becomes `dispatch.claim` → `executor.run` → `dispatch.apply` in one process for the three job kinds, with roots taken from `Tier.root`. Scan and import kept their own code here; issue 24 later moved them onto the shared scanner and executor too ("Scans and imports").
- A test imports `modelharbor.agent.executor` in a fresh interpreter and fails if `sqlalchemy` or `fastapi` was loaded.

### 3. Checks the executor needs on any host

| Check | Behaviour |
|---|---|
| Confinement | Every path is resolved and must lie under one of the agent's model folders (a tier's root joined with its folder); otherwise the job fails before any file is touched |
| Tier marker | As in "Tier marker": read before the job and before each irreversible step, for every agent including the local one; the **Write marker** button and the one-time marker at the upgrade come with this step |
| Claim still held | Before each irreversible step, the executor asks its `report` callback whether the claim is still confirmed ("Claims and leases"); the local agent's callback first records that files are about to change, and answers no when the job was cancelled |
| Engine using it | Before removing or replacing a serving copy, the executor invokes the fresh engine check in step 10. |
| Free space | Before a copy or download, `shutil.disk_usage` on the destination root must show the job's bytes plus a margin (default 5%); otherwise the job is released with the reason |
| Cancel a running copy | `jobs.cancel` sets a running job to cancelling; the progress callback raises `Cancelled` between chunks; staging is cleared, and the job then becomes cancelled ("Releasing and cancelling") |
| Stop | A stop signal (SIGTERM, which `launchctl` and systemd send, or SIGINT) ends the job between chunks and releases it. A copy's staging is cleared; a download's is kept so it resumes |
| Leftover staging | Only the folders on the service's cleanup list are deleted ("Staging"); `LocalAgent.sweep` uses the same list |
| Files in the way | When pruning empty folders, `.DS_Store` and `._*` files are removed first (macOS writes them on network shares) |
| A share that went away | On macOS an SMB volume that drops while mounted can leave its mount point as an empty local folder; the tier marker catches it before the job, and an error of the share while a copy is staged releases it ("Releasing and cancelling") |

The Windows-only checks (a file in use, long paths, the Windows stop event) are step 12.

The destination is not read back after a copy: the sha256 is taken from the bytes read from the source as they are written (decided, plan "Atomicity").

### 4. Agent records, tokens, routes and the tier's agent

- The records listed under "Connection"; `api/agents.py` for managing agents (list, add, replace token, revoke, remove) and `api/agent.py` for the calls an agent makes (the table under "Connection").
- **Admin routes first.** Managing agents and choosing a tier's agent can hand out a token or redirect file work, so this step needs the admin token of the plan's "Access control": built here if it is not built yet. (Since issue 76 every route that is not a read needs it; plan, "Known gaps", "Access control".) Standalone without an admin token, the service listens on localhost only, as today; behind the reverse proxy, single sign-on covers these routes.
- Claims, claim ids, leases, back-off, the folder lock, the cleanup list, the `cancelling` state and the start-up grace, as in the design above. The claim is tested on SQLite and on PostgreSQL.
- `dispatch.claim` applies the "which agent runs a job" rules for host agents and for the local agent; `LocalAgent.handles` is replaced by them. Leases and their expiry run in the worker pass, and so does marking agents inactive when their ping is three intervals old.
- `POST /api/agent/ping` and the ping interval setting; `GET /api/health` adds the agent counts.
- `PATCH /api/tiers/<id>` takes `agent` beside `local_agent`; `has_agent` follows the new rule.
- Tests drive the routes with the agent's own client against the app in process, on temporary folders: claim, progress, cancel, finish, release with back-off, lease expiry and the records it leaves unconfirmed, a late finish accepted, a stale claim id refused, two agents claiming at once, a restarted agent releasing its jobs, staging deleted only from the cleanup list, a revoked token, an agent that does not reach the source tier, the fallback taking a job while the tier's agent is not connected and leaving it alone while it is. Ping: an agent turns inactive after three missed intervals and active on the next ping, a claimed job survives a short gap in pings, a ping after a service restart is answered with `hello: true`, and a revoked agent's ping is refused.

### 5. The `modelharbor-agent` command

Second entry point of the same package (plan, "Agent packaging"); it imports only `agent/spec.py`, `agent/executor.py`, `agent/transfer.py`, `agent/fetch.py` and an HTTP client.

| Command | Does |
|---|---|
| `modelharbor-agent check` | Reads the config, asks the service for each tier's folder and read-only setting (`GET /api/agent/tiers`; it does not call `hello`), and checks each tier: root, folder and model folder, mount, marker, free space, the read check and the write check (below); then each `llama-swap` engine in `agent.yml`: whether it answers, and which `ready` aliases its models start with that the service does not know (below). Its only change to a tier is the write probe, created and deleted. It warns, without failing, when the serving tier has no engine listed ([unwatched serving tier](#unwatched-serving-tier)) |
| `modelharbor-agent init-tier <name>` | Writes the tier marker in the tier's model folder, making the folder under an existing root for a tier with no verified copies ("Tier marker"). Dry-run unless `--execute` |
| `modelharbor-agent run` | The loop: `hello`, claim, run, report, wait, with the health ping on its own thread. Dry-run unless `--execute`: without it, it pings and logs the job `GET /api/agent/jobs/next` gives, and claims nothing |

- Config file: `MODELHARBOR_AGENT_CONFIG`, else `/Library/Application Support/ModelHarbor/agent.yml` on macOS, `%PROGRAMDATA%\ModelHarbor\agent.yml` on Windows and `/etc/modelharbor/agent.yml` on Linux. A config that cannot be used stops every command with exit code 2 and one line on standard error naming the file and the key, never a traceback (issue 177): a file that is missing or not UTF-8, YAML that does not parse (with its line and column), or a value of the wrong type (the file not a mapping, `tiers` not a mapping, a tier that is neither a folder nor a mapping with `root`, `engines` not a list of mappings each with `name`, `type` and `url`, a `mount`, `read_only` or `allow_http` that is not `true` or `false`). A token file that is not UTF-8 is a token warning, without its bytes.
- One job at a time. Logs go to standard output and error; the service manager keeps them.
- The service is unreachable: the running job continues up to its next irreversible step and holds there; progress is retried, and the result is sent when the service answers. After 80% of the lease without an answer the agent stops the job ("Claims and leases"). A result already decided is sent when the service answers, and is accepted unless the user retried the job meanwhile.
- The token is read from the environment or the token file ("Connection"); `check` reports which, and whether the file's permissions are too open.
- **What `check` prints** (issues 118 and 126, built 2026-12-13): one block per tier in `agent.yml`. `mount` is "not checked" unless the tier has `mount: true`. The read check runs on a model folder that is there. The write check is the running agent's own probe ("Read and write checks": `.modelharbor-probe-<agent name>` created, read back and deleted in the model folder), and `check` always runs it, with or without `--execute` elsewhere, except on a tier that is read-only for this agent (`agent.yml`, or the tier's settings on the Tiers page, which the service gives) and on a tier that is not reached, where it says it skipped and why. A failed check carries the operating system's own reason, as the Agents page shows it. On Windows, a root on a drive letter that is not there gets a hint: a mapped drive belongs to the logon session that mapped it, so a service account needs a network path (`\\host\share`) instead.

  ```text
  config: C:\ProgramData\ModelHarbor\agent.yml
  service: https://modelharbor.example.lan
  token: from C:\ProgramData\ModelHarbor\agent.env
  ready listener: off (ready_listen not set)
  service: answers

  tier nas-flash
    root:          \\nas.example.lan\models-flash
    folder:        models
    model folder:  \\nas.example.lan\models-flash\models
    mount:         not checked (`mount: true` not set)
    state:         reached
    free:          812 GB
    read:          ok
    read-only:     no
    write:         failed: Permission denied (create the probe file)

  tier mac-ssd
    root:          \\ai-01.example.lan\AI
    folder:        models
    model folder:  \\ai-01.example.lan\AI\models
    mount:         not checked (`mount: true` not set)
    state:         reached
    free:          410 GB
    read:          ok
    read-only:     yes (agent.yml)
    write:         skipped: the tier is read-only for this agent

  tier nas-archive
    root:          M:\
    folder:        models
    model folder:  M:\models
    mount:         not checked (`mount: true` not set)
    state:         not there: the root M:\ is not there
    hint:          M: is not there in this logon session. A mapped drive belongs to the logon session that mapped it, so a service account does not see a drive mapped in your desktop login: give the network path (\\host\share) as the root
    read:          not checked: the model folder is not there
    read-only:     no
    write:         skipped: the tier is not reached
  ```

  `state` is `reached`, `not there: <why>`, `no marker: run modelharbor-agent init-tier <name> --execute`, or `not reached:` the read check failed, the folder holds another tier's marker, or the service has no tier of that name. Free space is shown in MB below 1 GB.

  A service that does not answer gets a line naming the address tried and what failed, in plain words (issue 156): connection refused, timed out connecting, connected but no answer in time, the name does not resolve, no route to host, or a TLS failure with its reason; `check` then exits 1. The agent's own logs give the same words, and no reason holds the token. A token that cannot be sent in a header (non-ASCII, a control character, whitespace at either end) gets the fixed sentence "the token holds a character that cannot be sent in a header", never a traceback: `check` exits 1, the other commands exit 2. Every `modelharbor-agent` command logs only its own lines: the HTTP client's per-request log lines appear only with `-v`.

  ```text
  service: the service at https://modelharbor.example.lan does not answer: connection refused
  ```
- **llama-swap engines in `check`** (issue 97, item 5, built 2026-12-13): after the tiers, one block per engine of type `llama-swap`; other engine types get none. llama-swap's config is written by hand until the config writer exists, so it can drift from the registry: a model whose `cmd` runs `modelharbor-agent ready <alias>` with an alias the service has no current, non-removed artifact for cannot start (`ready` is refused) and, without a folder in its command, is not in use for the guard while it runs. `check` reads the aliases from llama-swap's config file (`config` in the engine's entry) and from the `cmd` of each running model where `GET /running` gives one; llama-swap's API documents no call that lists every configured model with its `cmd`, so without `config` only running models are checked, and the block says so. It asks the service which aliases it knows (`GET /api/agent/aliases`) and prints a `warning:` line per unknown alias. It reaches llama-swap with the same two calls as the adapter (step 10), so a scoped key is enough. `reached` says whether llama-swap answered; one that does not is reported and is not a failure by itself.

  ```text
  engine swap
    type:          llama-swap
    url:           http://127.0.0.1:8080
    reached:       yes
    config file:   /opt/ai/llama-swap/config.yaml (3 models, 2 through `ready`)
    ready aliases: chat-small (known), old-coder (unknown)
    warning:       old-coder (llama-swap model coder): the service has no current model of that alias (never added, removed, or renamed): llama-swap's hand-written config has drifted from the registry. `ready` refuses to start it, and while it runs it is not in use for the guard unless its command names the model's folder
  ```

  `reached` is `yes` or `no (<reason>)`. `config file` is the file with its count of models and of those that start through `ready`, the reason it cannot be read, or `not set: ...`. `ready aliases` is each alias with `(known)` or `(unknown)`, `none found`, or the aliases with `(not checked: <why>)` when the service did not answer or refused the call.
- **`check`'s exit code**: 0 when the service answers, the token file raises no warning, every tier is reached and passes its read check and, unless it is read-only for this agent, its write check, and no `warning:` line was printed for a llama-swap engine. A read-only tier is not a failure, nor is a llama-swap engine that does not answer. 1 when anything else is found: a tier not reached (no marker included), a failed read or write check, the service not answering, a token warning, or for a llama-swap engine an unknown `ready` alias, a config file that cannot be read, or the service refusing the alias call. Unknown aliases fail `check` as the token warnings do, since a model that cannot start and is not guarded is worth fixing before the agent runs. 2 when the config cannot be read (as for every command).

### 6. Downloads on a host agent

- The executor's download path is the local agent's (`download_verified` with `hf_fetcher`): resume from staging, cancel between progress reports, the sha256 of unhashed files returned in the result.
- The agent reads `HF_TOKEN` from its own environment for gated repositories; the service never sends it. The job description carries the source's endpoint.
- `POST /api/downloads` and the download options report a tier as usable when an agent would run the download there (the tier's agent, or the fallback).
- Tests: a download claimed by a host agent with a fake fetcher, a resumed one after a lease ran out, and one that falls back to the local agent.

### 7. Agents page and the tier's agent choice

- `frontend/src/pages/Agents.tsx` as described under "Agents page", with a link in the navigation; each agent shows an active or inactive badge from its health ping, and the navigation link shows a warning when a configured agent is inactive.
- Tiers page: the Local agent checkbox becomes the **File work by** choice and the fallback checkbox; a warning where the chosen agent does not reach the tier or is not connected.
- Jobs list: the agent running each job, and for a waiting job which agent it waits for.

### 8. macOS service

Every OS's service template lives in `deploy/agent/<os>/`, with placeholders, runs `modelharbor-agent run --execute` as a named account and restarts it on failure. The account must be able to open every path in `tiers`; ModelHarbor sets no permissions. `modelharbor-agent check`, run as the service account, is the test that the paths are visible, that the account can read and write them, and that the service answers (step 5).

- `deploy/agent/macos/`: a LaunchDaemon template with `UserName`, `KeepAlive` and `RunAtLoad`, logs to files under `/Library/Logs/ModelHarbor/`. The real plist lives in the provisioning repo, as decided; the template is what it is written from.
- The plist holds no secret: it sets `MODELHARBOR_AGENT_CONFIG` and `MODELHARBOR_AGENT_TOKEN_FILE`, the second to `/Library/Application Support/ModelHarbor/agent.env` (owned by the service account, mode 600), which holds the agent token, `HF_TOKEN` and engine admin keys. That file is written at install, by hand or from the secret manager, and is never in the provisioning repo; the plist kept there stays free of secrets.
- **Shares for the service account.** A volume mounted in a desktop login belongs to that login and is not seen by a daemon. The administrator mounts the network shares at a path a daemon can see, as described in "Network shares are mounted by the administrator, not by the agent" above. The tier root in `agent.yml` is that mount point.
- **No sleep, no App Nap**: the plist sets `ProcessType` to `Standard`; a headless inference host already has sleep off.
- **Full Disk Access** is needed for the agent's Python before the daemon can use a tier on a network share or an external drive (found on the inference host, issue 182); a serving tier in a system folder (`/opt/ai`) needs none. The README says what to grant.

### 9. Checks on the inference host (macOS)

- CI runs the executor and command tests on a macOS runner (the project has no CI yet; plan, "Project hygiene"). Parts 2 and 3 add Windows and Linux runners.
- By hand on the inference host, from the handoff's acceptance list: a copy interrupted by a service stop, a share that is not mounted (and one unmounted during a copy), a destination without room, a cancelled copy, a download resumed after a stop, a removal of a variant that shares a projector, the service restarted during a job, the agent stopped and shown inactive within three ping intervals and active again after `launchctl` restarts it, a reboot with nobody logged in, and a tier falling back to the local agent while its agent is stopped.
- This run replaces the provisioning repo's staging script (phase 3).
- Built: `.github/workflows/ci.yml` runs ruff and pytest on macOS and Linux runners (Windows is off for now; plan, "Project hygiene") and builds the frontend. **Not done:** the checks by hand; they need the inference host.

### 10. Engine monitoring: which models are in use

Built: adapters for LM Studio, `llama-server` (single model and router mode), oMLX, Splash, Basalt, mlx-serve and llama-swap in `agent/engines/adapters.py`, with fixture tests. Live observations below apply only to the versions and platforms tested. The fresh read before a removal leaves the usage counters' baseline alone, so its differences still reach the next report. An engine that does not answer keeps its last report (fail safe).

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
  - name: swap
    type: llama-swap
    url: http://127.0.0.1:8080
    key_env: LLAMA_SWAP_KEY   # optional: a key that may read /running and /api/metrics/activity
    config: /opt/ai/llama-swap/config.yaml   # optional: llama-swap's config file, for each model's cmd
    ui_url: https://swap.example.lan/ui      # optional, any engine: its web UI, for the Engines page
    client_url: https://swap.example.lan/v1  # optional, any engine: where clients may reach it
    restrictions: Local network only         # optional, any engine: who may use it, in your words
  - name: images
    type: mlx-serve
    url: http://127.0.0.1:11234
    key_env: MLX_SERVE_KEY    # optional: its API key
    model_dir: /opt/ai/image/models   # the folder it was given as --model-dir
```

An agent may have engines and no tiers, tiers and no engines, or both. An engine's admin key, where it has one, comes from the agent's environment. Each report also carries the engine endpoint (`url`, `ui_url`, `activity`) for the Engines page (see "Engines page"); an older agent sends none of them, and the page then shows only what it has.

**Client access.** Three addresses stay apart: `url` is where the agent reads the engine, `ui_url` is its web UI, and `client_url` is where clients may send requests. Only the user's entries give `client_url` and `restrictions`, and Berth reports neither (decided 2026-12-27). Clients connect to a front door, not to the engines behind it, so an engine behind one is shown with the front door's two values and never its own (issue 387); a front door's entry without `client_url` leaves "through" and its name. An engine that answers its agent over loopback is not open to clients by that, and nothing in a report can say it is. Neither key opens or limits anything: they are shown on the Engines page. The agent refuses a `client_url` that is not `http(s)` or that carries a user name, a password or a query; in `harbor.yml` such an address is not shown.

**Capability reports** (issue 232, built 2026-12-22). Each answer carries `capabilities: {"version": 1, "can": {...}}`: what this agent can read from that engine, or do to it. `true` is supported, `false` is not supported, and a name left out is not known.

| Name | Meaning |
|---|---|
| `loaded` | The engine says which models are loaded. Splash does not: its model counts as loaded while it answers |
| `busy` | It says whether a model is serving now |
| `requests`, `tokens` | It has these counters. Without `requests`, use is an estimate (step 11) |
| `backend` | It shows which engine really runs each model |
| `refresh` | The agent can have it reread its model folder (oMLX). `false` for one [behind Berth](#omlx-behind-berth) |

- They describe the engine as it is running: `llama-server` and `mlx-serve` without `--metrics` report no counters, and a key that may not read llama-swap's activity leaves them out too.
- An engine that does not answer keeps the capabilities of its last answer. An agent that sends none, or a version the service does not know, reads as not reported, never as not supported. The guard does not read them.
- A name can be added without a new version. The version goes up when a name's meaning changes.
- Loading and unloading are not listed, since no agent does either.
- `backend` on a model names the engine that runs it: its own type for `llama-server`, `splash`, `basalt` and `mlx-serve`, and for Berth the engine each load names. oMLX, LM Studio and llama-swap may use another engine without saying so, so they report none ([#242](https://github.com/cmacnichol/ModelHarbor/issues/242) covers oMLX).

Engines differ in how a model gets loaded, so each engine says which kind it is with `loads`:

| `loads` | Meaning | Default for |
|---|---|---|
| `itself` | The engine loads any model it holds when a request names it, and reports which are loaded now | `lm-studio`, `llama-server` in router mode, `mlx-serve`, `omlx` (to confirm) |
| `at-start` | The engine serves the one model it was started with; another model means starting it again | `llama-server` with one model, `splash`, `basalt` |

Monitoring reads the setting to know what a report means: for `itself`, the loaded list is the truth; for `at-start`, the model the process was started with is in use for as long as the process runs. Starting an engine is not part of this step (see "Long-term goal").

| Engine type | Loaded state | Read from | Checked |
|---|---|---|---|
| `lm-studio` | Yes | `GET /api/v1/models`: a model with a non-empty `loaded_instances` is loaded (older builds: `GET /api/v0/models`, `state`) | From the [LM Studio docs](https://lmstudio.ai/docs/developer/rest/list), 2026-12-11; not run |
| `llama-server`, router mode | Yes | `GET /models` (a status per model, and in `status.args` the command with its model path) and `GET /metrics?model=<id>&autoload=false` for each loaded model (busy and token counts; only with `--metrics`) | Run on Windows with build 13735 (1.2.0-dev), 2026-12-27 |
| `llama-server`, one model | The model it was started with | `GET /props` (model path), `GET /slots` (a slot is busy) and `GET /metrics` (only with `--metrics`) | See [live usage checks](plan.md#known-gaps-and-implementation-notes) for the builds tested without a request counter |
| `omlx` | Yes | `GET /admin/api/activity` (loaded models and what is running) and `GET /admin/api/models` (load state), with the main key | See “oMLX on macOS” for observed response shapes and issue 181 |
| `splash` | None: one model per process, memory freed when idle | The profile file the process was started with, reported as the active engine profile | See the [in-use guard](tiering.md#guards) |
| `basalt` | The model it was started with, and side models (embedding, reranking) | `GET /v1/models/current` (its name, and whether it is ready), `GET /v1/models` (side models) and `GET /api/v1/stats` (requests now and in total, generated tokens). See "Basalt" below | From its docs and source at v0.24.0, 2026-12-23; run at 0.24.0 on macOS, 2026-12-28 |
| `mlx-serve` | Yes | `GET /v1/models` (each model it can serve and its state) and `GET /metrics.json` (requests, tokens and finished media jobs per model; only with `--metrics`). See "mlx-serve" below | From its docs and source at v26.12.6; read once on macOS with no model loaded, 2026-12-27 |
| `llama-swap` | Yes | `GET /running` (running models and their state) and `GET /api/metrics/activity` (requests and tokens); each model's `cmd` from `/running` where it has one, else from llama-swap's config file (`config`) | Both endpoints seen on v280 (2026-12-11, "Existing products as the man in the middle"); Windows v282 returned `cmd` in `/running` (issue 97) |

- **llama-server.** With `--api-key`, set `key_env`: every call carries the key. In router mode, busy and token counts need `--metrics`. `/slots` is not asked there: llama.cpp counts it as work, so it would keep an idle model from [going to sleep](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md#sleeping-on-idle). `/metrics` did not in build 13735. In an older build (1a064ab, shipped with LM Studio) it did, and woke a sleeping model: there, leave out `--metrics` or do without sleep. That build also counted no tokens for embedding requests, so their use was not seen. With one model `/slots` is asked, so a server started with `--sleep-idle-seconds` may not go to sleep while an agent watches it.
- **Adapters in platform order.** This step builds the inference host's engines: `splash`, `omlx`, `llama-server` (both kinds) and `llama-swap`. `lm-studio` is built here only if LM Studio runs on the Mac (see "LM Studio on macOS"); otherwise it comes with step 12, for LM Studio on Windows.
- `agent/engines/`: one small adapter per engine type with one method, `read() -> EngineState` (models loaded, the active profile, and counters where the engine has them). No database. An engine that does not answer is reported as not reachable, never as "nothing loaded".
- **Which artifact is it?** An engine names a model by file path or by its own id. The agent turns a path under one of its tiers' model folders into the tier and relative path, and the service finds the copy that owns it. A model named only by id (LM Studio keys, oMLX ids) is matched by its folder: the agent's adapter asks the engine for the model's path where the engine gives one, and otherwise the engine entry in `agent.yml` may map ids to tier-relative folders (`models: {<id>: hf/owner/repo}`). A loaded model that matches nothing is shown on the Engines page and activates the [guard](tiering.md#guards) on the single serving tier. It contributes no usage until it can be identified.
- **Basalt** (goodmai/basalt, for Apple silicon). Start it with `basalt serve --rest --model-path <absolute folder>`: it then names that folder, which gives the exact copy. Started with `--model <owner>/<repo>`, it uses the Hugging Face cache instead of ModelHarbor's copy and names only the repository. That is an unknown loaded model, which guards the serving tier, unless `models:` maps it. With both flags it loads from the folder but still names only the repository, so it needs the same mapping (`<owner>/<repo>: <tier>:<folder>`); a service that wants the repository as the model name starts it that way. Its model counts as loaded while it answers, and as still loading until it is ready. Not covered: the other models of a compose file, which none of these calls list. With an API key, set `key_env`. Tried with 0.24.0 on macOS (2026-12-28): `--model-path` alone and both flags together were mapped and guarded, a side embedding model was reported loaded, and requests and output tokens were counted. It does not answer before its model is loaded, so until then it reads as not reachable rather than loading. Not tried: `--model` alone, and an API key.
- **mlx-serve** (ddalcu/mlx-serve, for Apple silicon; issue 372). An entry is for a server that something other than Berth starts, such as a system service that makes images. Berth reports the ones it starts itself, so those need none.
  - *Which copy.* The server gives no path. A model's id is its folder below `--model-dir`, so set `model_dir` to that folder, as a full path. It may hold links to only some models: the agent follows them to the tier. An id cannot lead out of the folder. For a server started with `--model`, map its id in `models:`. A loaded model that neither finds is an unknown loaded model, which guards the serving tier.
  - *State.* `ready` is loaded, and so is `evicting`, whose files are still open. `loading` counts as loaded and still loading, as does a state the agent does not know. `unloaded` and `error` are not loaded. Models that other machines or cloud providers offer through the server are left out.
  - *Use.* Start the server with `--metrics`: then each text request, embedding request and finished image, video or audio job counts. Without it the agent reports what is loaded and no use, so an `idle` rule can move a model that is in use every day. The server's number of running requests names no model and leaves media out, so the agent does not report a model as busy, and a [read speed](#read-speed) test waits until no model is loaded.
  - *Calls.* Only the two `GET` calls above, both with the key when `key_env` is set. `/v1/models` must answer.
- **Engines started through `ready`** (issue 97, item 2; built 2026-12-13). A llama-swap model whose `cmd` is `modelharbor-agent ready <alias> ... -- <command>` and whose command has no `-m` (Splash or another wrapper) has no path to read. The adapter reads the alias out of `ready`'s own arguments in the `cmd` (the executable by its name `modelharbor-agent`, with or without a path, quotes or `.exe`, or `python -m modelharbor.agent.cli`; `--config` and `-v` before `ready`; `ready`'s options before or after the alias, in `--opt value` or `--opt=value` form or abbreviated as the command accepts them; the alias is `ready`'s one positional argument before `--`, and nothing after `--` is read for it) and reports it as `alias` beside the model. The `cmd` comes from `GET /running` where llama-swap gives it there, else from the model's entry in llama-swap's config file named by `config` in `agent.yml` (`models: <id>: cmd:`; the initial executable may be a `${name}` macro defined in the top-level `macros` mapping as a literal path to `modelharbor-agent`. The agent does not expand other arguments or look up environment variables in the command). A config file named there that cannot be read makes the engine not reachable, so its last report stays in force (fail safe). The service ties `alias` to the alias's current artifact, removed or not (copies may remain while it is removed); an alias it does not know adds nothing, and the model is kept as an unknown loaded model, never an error. An alias says nothing of the revision, and an engine started before an update moved the alias still reads the older revision's files, which a newer copy replaces in place. So the superseded revisions of the alias that still have a copy are kept as loaded too, and the copy or download that replaces one waits as for any older revision in use; usage is counted for the current revision only. A wrapper engine started through `ready` therefore needs no `models:` entry.
- **Which wins.** The folder: from `-m`/`--model` in the command, else from `models:` in `agent.yml`. The service matches by tier and folder first and uses the alias only when that finds no copy (a folder outside the tiers, or none at all), so a model is never left unguarded because its folder named nothing. The fresh read before a removal (below) counts a model as in use when either its folder or its alias names the copy being removed, whichever revision of the alias the engine loaded (fail safe). A model started before an update moved its alias is tied by alias to the newer artifact in the service's report; `-m` or `models:` ties it to the exact folder.
- **What the agent calls on llama-swap**: `GET /running` and `GET /api/metrics/activity`, nothing else (no `/ui`, `/logs`, `/v1/models`, unload or config calls). With `key_env`, both carry the key as `Authorization: Bearer <key>` (the OpenAI-style header; accepted on Windows with llama-swap v282 and on macOS and Linux with v283). `/running` must answer; `/api/metrics/activity` answering `401` or `403` only leaves the usage counts out (`requests` is then null). `modelharbor-agent check` makes the same two calls.
- **Monitoring key** (issue 97, item 3, decided 2026-12-16). Prefer the narrowest working key. The Windows v282 test found that the `operator` grant also permits unloading. That grant is acceptable without a read-only intermediary. Monitoring still makes only the two GET requests above. Verify the grant on the target version with `check` and the Agents page.
- `POST /api/agent/engines`: the agent sends every engine's state on each poll. The service keeps it in a new `engine_state` table (agent, engine, model as reported, artifact when matched, loaded, seen at) and updates the engine profiles.
- **Engine profiles come from the agent.** Nothing creates engine profiles today. For each engine, the agent reports the profile it is serving: for an `at-start` engine the model it was started with (`/props`, or the `profile` file in `agent.yml`), for an engine that loads models itself the models it holds. The service creates or updates an `EngineProfile` row per agent and engine and marks it active; a profile written by hand stays as it is. `EngineProfile` gets an `agent_id` column, which decides whose report it is; `host` stays the name shown.
- **Poll interval.** The agent reads its engines every `agents.engine_interval_s` (15 s by default, sent with `hello`) and sends the report then, apart from the ping.
- **A fresh read before a removal or replacement.** The claim checks the latest stored reports. Immediately before the first destructive step, agents read their engines again without advancing usage counters. On a serving removal or replacement the service sets `guard_serving` on the job and includes its alias. A replacement is any job that gives a file of another copy new content: an older revision's, or a projector another variant lists too. A host agent sends fresh `guard_reports` to the job progress route. The local agent calls the same check directly. When nothing speaks against the change, the service records the go-ahead on the job (`untouched` becomes false) in one conditional update, so a claim that has ended never gets one. Behind a front door the first answer instead names the aliases it has to [release](#front-door-hooks) (`release`); the agent then reads again and repeats the call with them in `released`. Another model that only shares a file holds the change while it is loaded or loading, not because a workload points to it: two variants would otherwise hold back each other's updates for good. An unknown loaded model, a matching folder or alias, a missing confirmation, a [front door](#front-door-hooks) that does not answer, or another engine that does not answer and is not known to be down (next item) releases the job. `guard_serving`, `guard_reports`, `asks`, `release`, `released` and `by_user` are optional additions to protocol 5. Upgrade both service and agents for this protection. An older agent ignores the new flag and an older service omits it, so mixed versions lack the fresh unknown-model check. For an agent that does not send `asks`, the service cannot tell whether files were changed: lease expiry counts them as changed, and a restart does not. An agent that does not know the release gets no go-ahead behind a front door, so its job waits.
- **An engine that does not answer the fresh read** (issue 295, decided 2026-12-23). It may have loaded a model since its last report, so the service goes by that report, from the agent that runs the job:

  | Last regular report | What the job does |
  |---|---|
  | The engine answered | Released, with the reason "`<engine>` did not answer, so what it has loaded is not known" |
  | None yet | The same: the engine is not known to be down |
  | The engine did not answer | Goes on. The models it last reported loaded stay in use ("Fail safe") |

  An engine whose `front_door` answered this read does not hold the job by itself. A front door that does not answer always does. A released job runs later without the user: once the engine answers and has nothing in the way loaded, or once a regular report says that it does not answer. The fresh read changes no stored report, so a retry before the next one is held again. The wait before a retry doubles each time (from `agents.poll_interval_s`, 10 s), so it soon outlasts the engine interval (15 s) and an engine that is switched off holds a job only briefly. A model loaded just after an outage, before a report has reached the engine again, can still be missed. The service decides this for both agents and needs nothing new from an older agent. An engine whose name is longer than the service stores (60 characters) never has a stored report, so it holds until it is renamed or taken out of the list. Two engines with one name in an agent's list share one stored report, so give each its own name: otherwise one that is switched off can hold jobs for as long as the other answers.
- `tiers/state.py`, `in_use_ids`: adds the artifacts reported loaded. `artifact_views` already takes `loaded_ids`; nothing passes it today.
- **Fail safe**: when an agent that watches engines stops reporting, its last report stays in force. A loaded model stays in use until an agent says otherwise. So does an engine the agent still lists that does not answer, however long it is down, across restarts of the agent.
- **An engine no longer listed** (issue 178, decided 2026-12-14): taking an engine out of `agent.yml` and restarting the agent is how the user says it is gone. At each accepted `hello` the service deletes what that agent's reports kept for every engine its `engines` list no longer names: its `engine_state` rows (so its models stop being in use and block no removal), its `engine_status` row (it leaves the Engines page) and the engine profiles its reports made; usage already counted stays. The local agent does the same on each worker pass for an engine no longer in `engines` in `harbor.yml` (hand-written profiles are left alone). The rows are deleted, not kept and ignored: no report would ever replace them, and adding the engine back starts it afresh as `not reported`. An engine is known by its name, so renaming it counts as removing one and adding another. A hello the service refuses for its protocol changes nothing. Remove an engine from the list only once it is stopped: one still running with a model loaded is no longer guarded by the service, though the fresh read before a removal still covers every engine the agent lists.
- The local agent reads the same `engines` list from the service's config, for a standalone install with an engine on the same machine. This replaces the plan's idea of the service polling an engine directly.
- UI: the Agents page lists the models each agent's engines have loaded; the Engines page shows each engine's status, endpoint and web UI link by host; the Library marks an artifact as loaded and names the engine.
- Tests: each adapter against recorded responses, the alias read from a table of `cmd` shapes and its option sets checked against the command's parser, the alias route and its precedence end to end through the in-process agent and the HTTP API, a scoped key, the path-to-artifact match and the id map, profiles created from reports and hand-written ones left alone, the guard blocking a removal while loaded and while the agent is silent, and a removal released when the fresh read finds the model loaded.

### 11. Usage records

Agents report engine usage as hourly counts. See [live verification results](plan.md#known-gaps-and-implementation-notes).

The `idle` rule and the eviction order under `pressure` use `last_used`. The `demand` rule uses request counts. Keeping a model loaded does not by itself count as a request.

What each source can give:

| Source | Gives | Limit |
|---|---|---|
| Loaded state (step 10) | Time loaded in each hour; a busy slot or instance says "in use now" | Loaded is not used: an engine may hold a model nobody calls |
| Engine counters (`llama-server --metrics`, per model in router mode; oMLX `GET /admin/api/stats`) | Requests and tokens since the engine started; the agent reports the difference between polls | Not every engine has them (LM Studio's list call and Splash do not); a restart resets them |
| Engine log (Splash) | One line per request | A parser per engine and log format |
| The LLM gateway | Every request with the workload asked for | Only traffic that goes through the gateway; needs a hook or a log read on the gateway host, which is shared infrastructure |

**Usage accounting**

- A `usage_hour` table: artifact, engine, agent, hour (UTC), requests, tokens in, tokens out, seconds loaded. The agent sends differences with its engine report; the service adds them to the row of the hour they arrive in and sets `last_used`. One row per artifact, engine and hour in which something happened: at most about 8,800 rows a year for a model in use around the clock, so nothing is thinned out for now.
- `demand` counts requests from `usage_hour` instead of `UsageEvent` rows; `POST /api/usage` and the MCP `report_usage` tool add to the same table, so a client can still report. A report from an MCP client (`source: "mcp"`) is refused unless the user turned MCP usage reports on in Settings ([tiering.md](tiering.md), "Move requests").
- Where an engine has no request counter, a report whose token counters grew since the last report, or a poll that finds the model busy, counts as one use for that report (at least one request; both together still count one), and the token counts are kept. Some llama-server builds have the token counters but no `llamacpp:requests_total` (issue 105). The agent's first read after it starts reports no growth, a counter that went down means the engine restarted (every counter then counts from zero), and a counter missing from one read keeps its last value. This is enough for `idle` and `demand`, and is labelled as an estimate in the UI.
- **Tests of ModelKnots are not use.** An engine counts them like any other request, so they are in `requests` too, and `usage_hour.tests` says how many of those they were. Before the rules are evaluated, each worker pass reads from ModelKnots when each test of the last 30 days began and ended and how many requests it sent (`modelknots:` in `harbor.yml`, `modelknots.py`), and marks as many in the hours of that test, or in the next one when its end was within 5 minutes of it. Tests are matched by alias, repository and revision. While a test goes on, every request for its model counts as a test. The Library, a model's page, `last_used` and the `demand` rule all go without them, and `last_used` goes back to the last hour with another use. The tokens and the time loaded are kept as reported. When ModelKnots cannot be read, what was marked stays so, and newer tests count as use until it can be read again. Two limits: a move or an assignment sent in the middle of a test is evaluated with the marks of the last pass, and an estimate for an engine without a request counter can be below the number of tests, which then takes another use in the same hour with it.
- A model tied to its artifact by its `ready` alias (step 10) counts its use the same way as one tied by its folder.
- Never recorded: prompts, responses, client addresses or user names.
- UI: the Library shows last used and requests over 30 days, and can sort by them; a model's page shows its use by hour of day and by day. That is also the evidence for what to retire, and for when the housekeeping window should be.
- Later, and a separate decision: reading the LLM gateway's records to attribute use to workloads.

### 12. Windows agent (the download host)

Part 2. Needs part 1; adds no service-side feature, only what Windows needs.

| Check or piece | Behaviour |
|---|---|
| A file in use | A file an engine or another program has open cannot be replaced or deleted; the job fails with that reason and the rest of the artifact is left as it was |
| Long paths | Every path under a tier root is opened in extended-length form (`\\?\`, `\\?\UNC\` for network paths), so a path over 260 characters works whether or not the system allows long paths; confinement compares the plain forms of the path and the root. A single name over 255 characters still fails, with a reason that gives the path's length and its longest name |
| Stop | `CTRL_BREAK`/`CTRL_CLOSE` console events end the job between chunks and release it, as SIGTERM does on macOS. Task Scheduler's End leaves no agent process (checked in the Windows run); what it does to a job that is running is not verified (issue 129) |
| Paths in `agent.yml` | Network paths (`\\nas.example.lan\...`) and drive letters; a drive letter is accepted only when `check` finds it in the task's own session |
| Config file default | `%ProgramData%\ModelHarbor\agent.yml` |
| Engine adapter | `lm-studio`, if step 10 did not build it (LM Studio on Windows is monitored; holding requests for it is out of scope) |

- `deploy/agent/windows/install-agent.ps1`: installs a scheduled task at startup that runs as the named account whether or not it is logged on, restarts it on failure, and points `MODELHARBOR_AGENT_TOKEN_FILE` at `%ProgramData%\ModelHarbor\agent.env`, whose ACL allows only that account and administrators; the tokens are never on the command line or in the task definition. A drive letter mapped in a desktop session does not exist in the task's session: use network paths in `tiers` (`modelharbor-agent check` gives that hint for a drive-letter root that is not there). The installer also checks that the account holds the "Log on as a batch job" right, which Task Scheduler does not grant (issue 115), and can run `check` and `init-tier` once as that account (`-AgentCommand`, issue 129).
- The NAS tiers then choose the download host's agent for their file work, and keep the local agent as their fallback if wanted.
- CI adds a Windows runner. By hand on the download host: the acceptance list of step 9 that applies to it (downloads, a removal on the NAS, a share that is not reachable, the agent stopped and restarted, a reboot with nobody logged in), plus a file held open during a removal and a path over 260 characters.

### 13. Linux agent

Part 3. Needs part 1; part 2 is not required.

- Config file default `/etc/modelharbor/agent.yml`. Stop is SIGTERM, as on macOS.
- `deploy/agent/linux/`: a systemd unit with `User=`, `Environment=MODELHARBOR_AGENT_TOKEN_FILE=/etc/modelharbor/agent.env` (the file owned by the service account, mode 600), `RequiresMountsFor=` each network tier's root (the share's mount point), `Restart=on-failure`. The administrator mounts the shares over NFS under `/mnt/<share>` (`/etc/fstab`); the README has the steps.
- CI adds a Linux runner. By hand on a Linux host: step 9's acceptance list, with a share unmounted while the unit runs.
- The llama-swap checks on Linux (plan, open question 7) are run here, where a Linux host serves models.

## Long-term goal: answer model requests

**Superseded 2026-12-19.** A separate front door answers model requests, not the agent: see [ADR 0006](adr/0006-serving-moves-to-a-front-door.md). The agent's part becomes two hooks (inventory and prepare, by alias), reading the front door's state, its workloads included, and a release request ([ADR 0007](adr/0007-the-front-door-owns-workloads.md)). The text below is the earlier design; its make-ready logic is reused by prepare, and llama-swap stays in use until the front door replaces it.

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
- **llama-swap is adopted** for engines started by a command (`llama-server`, and others that start the same way). The check passed on Windows and [on Linux](https://github.com/cmacnichol/ModelHarbor/issues/95#issuecomment-8012202893); on macOS part of it is still open ([issue 94](https://github.com/cmacnichol/ModelHarbor/issues/94), checks 9.3 and M17).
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
    cmd: modelharbor-agent ready coder-large --port ${PORT} -- llama-server --port ${PORT} -m <serving tier>/hf/owner/repo/model.gguf
    env:
      - "MODELHARBOR_AGENT_CONFIG=/Library/Application Support/ModelHarbor/agent.yml"
    ttl: 600
```

`env:` names the `agent.yml` the agent daemon uses: `ready` reads the daemon's address (`ready_listen`) from it. Leave it out only when that file is at the system location (step 5, "Config file"). When `ready` cannot read it, it exits with code 2 before binding the port, and llama-swap reports only `upstream command exited prematurely` (seen in the macOS run, issue 94); `ready`'s reason is on its standard error, in llama-swap's log. `--daemon 127.0.0.1:<port>` in `cmd` is the other way to give the address.

`modelharbor-agent ready <alias> --port ${PORT} -- <command>` has the move requested (source `agent`, so the user's mode for agent requests applies), waits until the serving tier has a verified copy, then runs the command in its place. A model already there starts at once. A request for a retired artifact, or one the service refuses, makes the command exit and llama-swap reports the start failed. Built: see "Making a model ready for llama-swap" below.

What ModelHarbor then builds instead of a proxy:

- The `ready` command (built 2026-12-12, issue 75).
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

### Making a model ready for llama-swap (built 2026-12-12, issue 75)

`modelharbor-agent ready` is the `cmd` llama-swap runs to start a model. It is a thin client of the agent daemon (`modelharbor-agent run --execute`) on loopback: it runs as the account llama-swap runs under (on the inference host the same service account as the agent; it works as another account too), never reads or sends the agent's token, and leaves the engine command's environment without `MODELHARBOR_AGENT_TOKEN` and `MODELHARBOR_AGENT_TOKEN_FILE`. The daemon holds the token and talks to the service. Neither `ready` nor the listener reads, copies or removes a model file: the copy is an ordinary transfer job, run by whichever agent the copy routes choose.

The llama-swap entry is the example in "Existing products as the man in the middle" above.

**The daemon's listener.** Off unless `ready_listen: 127.0.0.1:<port>` is set in `agent.yml` (`deploy/agent/agent.example.yml`). Any address that is not loopback (`127.0.0.1`, `::1`, `localhost`) is refused when the config is loaded, since the listener takes no credential. Only `run --execute` starts it; a dry run does not, because it creates move requests. It serves two calls and answers `404` or `405` to anything else:

| Call | Body or query | Answer |
|---|---|---|
| `POST /ready` | `{"alias": "<alias>"}` and nothing else (`400` for any other field, such as a tier, `assign` or `source`; at most 1 kB) | `{"alias", "ready", "move", "phase", "reason", "progress"}` |
| `GET /ready` | `alias`, and `move` from the `POST` answer | the same |

A `POST` must be `application/json` (`415` otherwise), so a web page in a browser on the host cannot send one without a preflight the listener never answers, and a request whose `Host` header is not a loopback address is refused (`403`, against DNS rebinding). A refusal from the service (`403`, `404`, `409`, `422`) is passed on as `{"error": "<reason>"}` with its status; any other failure of the service, the token refused among them, is `502` with no detail of the service's.

**The service's routes** (agent token, like every `/api/agent/` route; no admin token):

| Call | Does |
|---|---|
| `POST /api/agent/ready` `{"artifact": "<alias>"}` | The alias's current artifact. First refused, even with its copy on the serving tier, when it is removed or being removed (its copies stay verified until the removal jobs run), assigned to another tier (retired included) or a dependency of other models (`409`). Ready, meaning a verified copy on the serving tier of the artifact and of every dependency it needs ([tiering.md](tiering.md), "Following a request"): `ready: true`, nothing created. Assigned to the serving tier: the assignment makes the copy, so its progress is reported and nothing is created. Assigned to another tier: `409` (a retired artifact says so; only the user changes an assignment). Otherwise a **one-time move request to the serving tier with source `agent`**, through the same `request_move` as `POST /api/moves`, so the user's mode for agent requests approves it at once or leaves it pending, and its refusals apply (requests turned off `403`, unknown alias `404`, superseded, removed or a dependency `409`). The request records the agent; that agent's open request for the same artifact is reused instead of a new one. The caller names no tier, no source and no assignment (`422` for any other field) |
| `GET /api/agent/ready?artifact=<alias>&move=<id>` | The same answer, read again, with the same refusals checked again (a model removed while `ready` waits ends the wait); changes nothing. Only the agent that made the request reads it (`404` otherwise) |

Both answer `403` when the calling agent does not reach the serving tier (the tier chose it, or its last tier report has it reached), and `409` when there is no serving tier. `phase` and `reason` are those of `GET /api/moves/{id}` ([tiering.md](tiering.md), "Following a request"), so a missing dependency is a step whose reason names it, and its failure or block ends the wait. `progress` counts bytes across the artifact and its dependencies (verified copies whole, running copies by bytes done) and stays below 1 while any is missing; `ready` is true only when all are verified there.

**`ready <alias> [--hold] [--port PORT] [--host 127.0.0.1] [--health-path /health] [--timeout S] [--poll 2] [--daemon HOST:PORT] -- <command...>`**

- **The daemon's address**: `--daemon`, else `ready_listen` from `agent.yml` (`--config`, `MODELHARBOR_AGENT_CONFIG` or the system location; the file holds no token).
- **The port.** llama-swap's configuration documents `${PORT}` as a macro it replaces in `cmd` before running it; `ready` relies on nothing else (no environment variable). It does not look for the port inside the engine command (every engine spells it differently), so the port is given to `ready` as well, with `--port ${PORT}`. Without `--port`, `ready` waits without answering health checks, and llama-swap's `healthCheckTimeout` is never extended.
- **Already ready**: the command runs at once; the port is never bound.
- **Waiting**: `ready` answers every request to `--health-path` (default `/health`, llama-swap's `checkEndpoint`) on `--host`:`--port` with `503` and `{"progress": <0..1>, "message": "<alias>: <phase>: <reason>"}`, and `404` on other paths; never `200`. `progress` is the move's own progress (the running copy's bytes), kept at its last value while the move reports none, so it changes only when the copy moves: llama-swap restarts `healthCheckTimeout` when it changes. `pending` keeps waiting, its message saying it waits for the user's approval; `queued`, `running`, `waiting_room` and `waiting_agent` keep waiting.
- **Verified**: it stops listening, closes the port, checks that the port can be bound again (up to 10 s, as a server binds it), then launches the command. By default on macOS and Linux it is `exec`: the command takes over `ready`'s process, so llama-swap's signals reach the engine directly. On Windows, where exec does not replace the process, it starts the command, ties it to a job object that kills it when `ready` ends however it ends, passes Ctrl+C, Ctrl+Break and termination signals on to it, and exits with its code.
- **`--hold`** (issue 84) is for a short command that starts an independently managed server. After verification and port release, `ready` runs it as a child. A failed launch exits immediately with the command's status (127 if it could not be started). On success `ready` stays alive until signalled or its parent disappears. It leaves the health port to the server. `--timeout` only limits the wait for the serving copy. The hold does not monitor server health or shut down an external daemon. Pair it with a stop command as shown below.
- **Stopped while waiting** (llama-swap gave up, or a signal): it closes the port and exits at once. The move request is **not** cancelled: the copy is still wanted by policy, and the next start of the model finds it there or under way.
- **Its parent gone while waiting** (issue 130): `ready` checks every 0.5 s whether the process that started it is still there, and when it has gone, closes the port and exits with code 7, the move request kept as above. Nothing cancels it: the listener has no call for that, and the next `ready` for the alias reuses the agent's open request. On macOS and Linux the parent has gone when `ready`'s parent pid changes (an orphan is given to init, launchd or a subreaper). On Windows, which does not reparent, `ready` opens a handle to its parent at start and tests it; a reused pid cannot fool the handle. There `ready` is not llama-swap's child but its great-grandchild (llama-swap → `modelharbor-agent.exe` → the virtual environment's `python.exe` → the interpreter), and both launchers wait on their child and would outlive llama-swap, so it walks up through them and watches each and llama-swap; any one gone counts. A call to the daemon cannot be interrupted (its HTTP timeout is 30 s), so when `ready` is inside one and has not ended 2 s after the parent went, it closes the port and leaves at once with the same code. A parent already gone when `ready` starts is not watched, so `start` or a double fork can still start it on purpose. There is no switch to turn this off: run by hand, `ready` ending with its shell is what one wants. `ready`'s standard error and output are usually pipes to llama-swap, so a killed llama-swap leaves them without a reader: the lines `ready` writes then are lost, and the streams are pointed at the null device so the exit code stays 7 (issue 179; before, Python's failed flush at exit made it 120). The same holds for every other exit code below.
- **The daemon unreachable while waiting** for more than 30 s: exits as below.

| Exit code | When |
|---|---|
| the command's | it ran the command. On Windows a status code passes through unchanged: an engine ended by Ctrl+Break or Ctrl+C exits with `0xC000013A` (`STATUS_CONTROL_C_EXIT`, read as 3221225786 unsigned or -1073741510 signed), and so does `ready`. Before issue 130 `ready` turned it into -1 (`sys.exit` cannot take a number that large), which is the -1 the Windows run recorded for Ctrl+Break (issue 93, W7) |
| 2 | bad arguments: no command after `--`, an unreadable `agent.yml`, a bad `--daemon` or `--health-path` |
| 3 | the request was refused (unknown alias, retired, removed, superseded, a dependency, requests from agents turned off, the serving tier not reached) or the move ended `blocked`, `failed` or `cancelled`; the reason is on standard error |
| 4 | `--timeout` passed first |
| 5 | the daemon is not reachable, or `ready_listen` is not set in `agent.yml` |
| 6 | `--port` could not be bound, or was not free again in time |
| 7 | the process that started `ready` (llama-swap) has gone, while waiting, starting or holding with `--hold`, or running a Windows engine. An active child command is stopped |
| 128 + signal | stopped by a signal while waiting or holding: SIGTERM 143, SIGINT (Ctrl+C) 130, SIGHUP 129 on POSIX. On Windows too while waiting: Ctrl+Break gives 149 (SIGBREAK is 21; checked), Ctrl+C 130 (from the code; not sent). On Windows, termination by another process (`TerminateProcess`, which is how a Windows process is killed) is no signal: the exit code is the one the killer chose |

**When llama-swap stops.**

- **While `ready` waits**: `ready` ends within about a second with code 7 and frees the port, so a restarted llama-swap can start the model again; the copy carries on.
- **After the engine has replaced `ready` (macOS, Linux)**: `ready` is gone, and the engine is llama-swap's own child; stopping it is llama-swap's job. In the macOS run (issue 94, llama-swap v282 with `llama-server`), stopping llama-swap with SIGTERM left the engine running and bound to its port, and a restarted llama-swap answered from the old engine. ModelHarbor cannot see this from `ready`. In the [v283 retest](https://github.com/cmacnichol/ModelHarbor/issues/94#issuecomment-7794678213), SIGTERM stopped the engine and freed its port. Unloading first also worked. Check the installed version and verify the port is free before restarting.
- **While the engine runs under `ready` (Windows)**: the engine is in a job object that ends it when `ready` ends, however `ready` ends, and `ready` also stops it and exits with code 7 when its parent has gone. Killing `modelharbor-agent.exe`, the process llama-swap starts, ended the engine too (checked by hand on Windows 11). Tested with a stand-in parent that is killed (`backend/tests/test_ready.py`): `ready`, the engine and the engine's launcher are gone within the test's deadline. Not run with llama-swap itself in this check.

Tested on Windows, macOS and Linux CI against a stand-in engine (a small HTTP server run as the command) with the test polling the health path as llama-swap would: `backend/tests/test_ready.py`. For a parent gone, a stand-in parent starts `ready` (as `python -m` and through the console script) and then exits or is killed; the Windows-only tests also check the engine goes and the exit codes. The [v283 run](research/acceptance-112b46b.md) exercised a real wrapper and `llama-server` on macOS and Linux. On both systems, killing llama-swap while `ready` waited freed the port, preserved the move request and returned 7 within one second. The second ready tier and automatic `pressure` rule remain deployment steps.

### LM Studio on macOS (researched 2026-12-11)

From the [LM Studio docs](https://lmstudio.ai/docs/developer/core/headless) and its command help, plus two read-only calls to an LM Studio server on Windows. The macOS checks below used an isolated headless installation.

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

[Mac check, 2026-12-16](https://github.com/cmacnichol/ModelHarbor/issues/94#issuecomment-7784629871). With the desktop server disabled and nobody logged in at the console, a system LaunchDaemon started `llmster` 0.1.5-1 as the service account. `lms server start` exited 0 with the API ready and no chat model loaded. `lms load -y` exited 0 with one loaded instance visible immediately, and chat returned HTTP 200. This tested startup after logout. Startup at boot remains unverified.

Set `downloadsFolder` directly to `<model folder>/hf`. A promoted GGUF appeared in `GET /api/v1/models` within 0.35 seconds of the worker pass. After unload and demotion, the listing cleared in 3.3 seconds. The next promotion appeared in 0.25 seconds under the same daemon. A symlink to that folder gave stale listings, missed a promotion for over 30 seconds and blocked startup when its target disappeared. Check for the model key before loading.

Integration with llama-swap:

1. **The serving tier is LM Studio's models folder.** Set LM Studio's models folder to `<model folder>/hf`. Every artifact with a verified copy on the serving tier is then a model LM Studio has, with no import step and no second copy. LM Studio must not download into it; downloads stay ModelHarbor's.
2. **llama-swap starts LM Studio's server.** The check on Windows showed llama-swap cannot hold a request in front of a server that is already up. So the server is not left up: each LM Studio model in llama-swap's config has a start command that makes the model ready, then loads the model and starts the server, and a stop command that stops the server.

   ```yaml
   models:
     writer-large:
       cmd: modelharbor-agent ready writer-large --hold --port ${PORT} --health-path /api/v1/models -- lms-serve model-key ${PORT}
       checkEndpoint: /api/v1/models
       cmdStop: lms-stop ${PID}
       useModelName: writer-large
   ```

   `lms-serve` and `lms-stop` here are site scripts for a dedicated server. Give llama-swap the agent config location or add `--daemon` before `--`. Have the start script wait a bounded time for the exact model key in `lms ls --json`, run `lms load "$1" --identifier writer-large -y`, then `lms server start --bind 127.0.0.1 --port "$2"`. Fail on any error and unload on failed startup. Loading first keeps the models endpoint from passing health checks too soon.

   With llama-swap v283 a custom `cmdStop` replaces its normal termination signal. The stop script must also signal `ready`. For example, run `lms server stop`, `lms unload writer-large` and `kill -TERM "$1"` in that order, ensuring the signal is sent even on cleanup errors. Keep LM Studio models in one exclusive group. If llama-swap dies abruptly, check for a server left running before starting another.

   On macOS with v283 and llmster 0.1.5-1, the listener returned 503 during promotion. After the launch script exited, llama-swap served two chat requests (HTTP 200). Unloading through llama-swap stopped the server, unloaded the model and ended the hold. The running list was empty.

3. **Monitoring** (step 10) reads `GET /api/v1/models` as planned, and llama-swap's `/running`.

What this costs: LM Studio's own loading by itself and its keeping of several models are not used; llama-swap decides what runs. If that is not wanted, the simpler arrangement is item 1 alone, with LM Studio left running: everything on the serving tier is served, and a request for a model that is not there fails with the `400` above until it is moved.

On macOS with no console login (issue 94, llmster 0.1.5-1), setting `downloadsFolder` to the serving tier’s `hf` directory exposed both GGUF and MLX under `<publisher>/<repository>`. Filter `lms ls --json` by `type: llm` to exclude bundled embeddings. The CLI reported `safetensors` for the MLX directory and the API reported `mlx`. The tested GGUF key included the publisher while the MLX key ended in `@bf16`. Use the discovered keys. Other variants remain unverified.

Loading and starting GGUF, then MLX, then GGUF again took 3.56, 8.05 and 0.51 seconds respectively. Server start alone took 0.12–0.13 seconds. Each chat returned nonempty content. These timings exclude unload and stop.

### oMLX on macOS (researched 2026-12-11)

From the [oMLX repository](https://github.com/jundot/omlx): its README, `docs/admin-api.md` and `docs/usage-analytics.md`. Nothing was run.

| Topic | Finding |
|---|---|
| Running as a service | `omlx serve --model-dir <folder>` stays in the foreground, which is what a LaunchDaemon wants. `--headless` turns off only the web pages. Also a menu bar app and a Homebrew service. Settings in `~/.omlx/settings.json`; command-line flags win over it |
| Models folder | One `--model-dir`. It accepts model folders directly below it or two levels down as `<organisation>/<model>`, which is the layout of a tier's library folder below `hf/`. Its site says it also reads the Hugging Face cache and LM Studio's folders. Whether links are followed: not documented; its discovery code at 0.8.6rc2 follows them (read 2026-12-23) |
| Seeing a new model | `POST /admin/api/reload` rescans the folder. See the macOS checks below. |
| Several models at once | Yes: a pool of loaded models (chat, vision, embedding, reranker) with least-recently-used eviction under a memory limit (`--memory-guard`, `--memory-guard-gb`). Idle timeout and pinning per model in its admin page |
| Loading by itself | Not stated outright; the pool loads and evicts. To check |
| Load and unload by call | `POST /admin/api/models/<id>/load` and `/unload`, and `POST /v1/models/<id>/load` and `/unload`; no body |
| What is loaded | `GET /admin/api/models` (load state, size, settings) and `GET /admin/api/activity` (loaded models and what is running now; meant for polling) |
| Usage | `GET /admin/api/stats?scope=session|alltime&model=` and `GET /admin/api/usage?range=today|7d|…&model=`; it keeps its own usage database |
| A model it does not have | Status and message not documented. To check |
| Its own downloads | It can download from Hugging Face (`POST /admin/api/hf/download`). No documented way to turn that off |
| Callers and admin | `--api-key`; listening on the network requires a main key. The admin calls take the main key as a bearer token |
| Disk cache | A paged cache on the SSD (`--paged-ssd-cache-dir`, default size half the free disk). It is not a tier and is budgeted apart from weights |

Integration based on the macOS run below (2026-12-16 decision, issue 203).

1. **Model folder.** Point oMLX at `<model folder>/hf` under the serving tier, for example `/opt/ai/models/hf`. A verified copy can still be waiting for discovery. The service account must be able to read every model folder. In the macOS check on 2026-12-13, oMLX 0.8.6rc2 discovered MLX models two levels down and exited at startup if a folder was unreadable.
   **Second model folder.** Also give it `<model folder>/mlx-views`, for example `--model-dir /opt/ai/models/hf,/opt/ai/models/mlx-views` (or `OMLX_MODEL_DIR` with the same value, or its model folder settings), once, when it is set up. The agent makes [views](#views-for-builds-omlx-cannot-reach) there for the builds oMLX cannot reach in `hf`. The folder is separate so that `hf` holds only real copies: a scan, an import, a removal or a count that walks `hf` never meets a link. It does not exist until a build needs a view. By its code oMLX 0.8.6rc2 warns about a model folder that is missing and goes on; not checked with a running one. ModelHarbor never changes oMLX's settings.
2. **Pending refresh.** A verified addition, replacement or removal on the serving tier marks each monitored oMLX engine as pending on the Engines page. The agent automatically calls `POST /admin/api/reload` only when fresh activity and model responses confirm that nothing is loaded or busy. Unknown or conflicting state defers the refresh. **Refresh now** warns that every loaded model will unload. Confirming allows one immediate attempt on the next agent poll, for this engine and change only. A transfer never authorizes an unload. Refresh approval does not bypass [transfer guards](tiering.md#guards). None of this holds for an oMLX [behind Berth](#omlx-behind-berth).
3. **Discovery after reload** (issue 215). Engines shows **Discovery unconfirmed** until a subsequent `GET /admin/api/models` report lists each new verified MLX copy by its serving tier and relative folder. Only a copy oMLX can list is waited for: one with a `config.json` at the top of its model folder (its build folder, when the files sit in one). oMLX 0.8.9 takes no other folder for a model (its `model_discovery.py`, read on the inference host 2026-12-27), so an image model that keeps each part in a folder of its own, such as an MLX FLUX.2 klein, is never listed and raises no warning, here or behind Berth ([#386](https://github.com/cmacnichol/ModelHarbor/issues/386)). Only an observed `model_path` counts: the copy's folder, or a folder inside it (a build folder, [model-browser.md](model-browser.md), "Variant parsing"; builds of one repository share the library folder, so one listed build confirms each of them). The folder cannot identify a revision. Each placement has a new identifier, so replacing a copy in place requires a fresh observation. Removed copies drop out. The service checks reports 1, 2, 4, 8 and every eighth report thereafter, starting over on progress or another reload. Ordinary load checks continue every poll. A missing folder or unreadable response leaves the warning in place without another reload or transfer. If it persists, check the agent version, tier mapping, oMLX model directory, read permissions and admin key.
4. **oMLX is left running on its own**; llama-swap does not start it. Unlike LM Studio, its value is the pool of several loaded models and its cache, and one process per model under llama-swap would give both up.
5. **Monitoring and usage** (steps 10 and 11) read `/admin/api/activity` and `/admin/api/stats`; the agent sends the differences between polls.

The service stores the latest serving change on the tier and the last acknowledged refresh per engine. This coalesces changes and keeps newer work pending when an earlier refresh finishes. Upgrade both the service and the agent. After an engine report the executing host agent claims pending work through `POST /api/agent/engines/refresh` and acknowledges it through `POST /api/agent/engines/refreshed`. The local agent uses the same rules in process. Dry runs never reload. The engine URL and admin key come from the agent's configuration and environment.

The explicit approval expires after one minute and is consumed on claim, even if the call fails. A claim also expires after one minute. A failed or lost refresh remains pending for an idle check or another confirmation. The idle check and reload are separate calls, so a new request can still arrive between them.

A request for a missing model fails at oMLX until the copy is verified and oMLX has discovered it. Berth holds such a request, and has oMLX rescan for it.

#### oMLX behind Berth

An oMLX behind Berth needs no entry ([when](#front-door-hooks), "Engines behind Berth"). **If it has one, set `front_door:` on it**. Berth alone refreshes that oMLX (user decision 2026-12-22, [#242](https://github.com/cmacnichol/ModelHarbor/issues/242)): when a request needs a model oMLX does not list, Berth has it rescan by its own rules, which spare running answers and resident models. Without `front_door:` ModelHarbor goes on refreshing it, and can unload a model Berth is loading or using.

- **No reload.** With `front_door:` set, ModelHarbor never calls oMLX's reload: not after a change on the serving tier, and not while Berth does not answer. The service offers the agent no refresh and refuses an approval (`409`). An approval given before is dropped. The agent also asks for none, by its own entry, so it holds when either of the two is an older version. The service goes by the agent's list in `hello` or its last report, whichever names a front door.
- **Any name counts.** In `harbor.yml` a `front_door:` that names no `berth` entry is not refused, and it stops the refresh too.
- **Engines page.** No pending refresh, no **Refresh now** and no **Discovery unconfirmed**. It says that Berth has oMLX look for new models when a request needs one, and names the folders not yet seen in oMLX's list (`unlisted` in the API). A model no request has needed yet is one of them, and that is no fault.
- **Discovery** compares every report, since Berth's rescan comes without notice. It says only that oMLX lists the folder: for a copy replaced in place that can be the listing from before.
- **Taking `front_door:` out again** (and restarting the agent or service) brings the behaviour above back. Changes made on the serving tier meanwhile are then one pending refresh, carried out once nothing is loaded, after which every folder has to be confirmed anew. Without such changes nothing is pending, unless ModelHarbor had never refreshed that oMLX.

Tested with stand-in engines for both agents, not with a live oMLX and Berth.

Checked on the Mac (issue 94, second run, 2026-12-14, oMLX 0.8.6rc2 on a scratch folder):

- A request for a model it has but has not loaded loads it and is answered.
- A model it does not have: `404`, `{"error": {"type": "not_found_error", "message": "Model '...' not found. Available models: ..."}}`.
- A copy written to the folder is not seen until `POST /admin/api/reload` (a request for it gets the 404).
- `reload` unloads every loaded model (`loaded: false`); the next request loads it again. This is why step 2 defers the refresh.
- The name it gives a model is the repository's last part (`<repo>` of `hf/<owner>/<repo>`).
- `GET /v1/models/status` and `/admin/api/models` give `model_path` as the model's folder, not a file; `/admin/api/activity` lists loaded models under `active_models.models[]`. The updated adapter reads both shapes (issue 181). Active or waiting requests and a load in progress count as busy. The [macOS acceptance run](research/acceptance-112b46b.md) confirmed the removal guard.
- The admin routes need the main key on loopback too.

Checked again on macOS (issue 215, 2026-12-17, oMLX 0.8.6rc2). A scratch instance started with an empty model directory. An embedding request returned 404 both before and after the local agent placed a verified MLX copy through a download job backed by a local file source. The next worker pass automatically reloaded the idle engine. Engines showed the folder as unconfirmed until the following inventory report. The same request then returned 200 and a 1,024-value embedding without a restart or manual refresh. The host agent path was tested with a stand-in engine.

**GGUF identification (checked on macOS, 2026-12-17).** oMLX can report a generated `gguf/<model>` directory outside the tier. The host agent inspects its immediate `.gguf` entries and those in its `split/` folder, where oMLX puts the parts of a split model (from its `gguf.py` at 0.8.9; not run). All must be symlinks to existing GGUF files in one managed library folder. Exactly one target must be a weight, or every part of one split weight, which is then named by its first part. Targets with `mmproj` in their name are projectors. The agent reports the weight's tier, folder and relative filename so the service can distinguish variants. It reads no weights and never guesses from a model ID. If identification fails, the existing explicit `models:` mapping still applies. An unidentified load keeps the [serving guard](tiering.md#guards) in force.

## Front door hooks

How Berth learns which models exist, has them made ready, and reports what it uses. The JSON is in the [Berth hook contract](https://github.com/cmacnichol/Berth/blob/main/docs/hook-contract.md); who owns what is in [ADR 0007](adr/0007-the-front-door-owns-workloads.md). Built 2026-12-21 (#264). Changes on the serving tier were run on 2026-12-23 with a real `berth serve` on Windows and a fake `llama-server` ([plan](plan.md#still-unverified)); nothing has run on macOS or with a real engine behind Berth. The release request is sent only just before files change (below), and unloads a loaded model only for an action the user started (issue 267, tested with a stand-in Berth only).

**Setup.** The steps are in [Integration with Berth](guides/berth.md). Set `MODELHARBOR_BERTH_TOKEN` in the host agent's environment or agent secrets file and enable its loopback `ready_listen`. The same listener then answers `GET /v1/inventory` and `POST /v1/prepare` for callers with that token. Under `engines`, add an entry of type `berth` with Berth's loopback hook URL and `key_env: MODELHARBOR_BERTH_TOKEN`, so the agent reads its state. Both sides use the same token. In the example configs the agent listens on `127.0.0.1:8770` and Berth's hooks on `127.0.0.1:8767`. Add the `berth` entry only once Berth serves its state: until it answers, nothing on the serving tier is removed or replaced.

**When the service is down**, the agent answers both hooks with `502`. Berth reads that as no answer and uses its cached inventory; only a `409` with `"state": "refused"` is a refusal.

**Inventory** lists every current artifact with a verified copy that may be on the serving tier: not removed, not retired or assigned elsewhere, not only a dependency of another model, and not a [draft](model-browser.md#draft-models), linked or not (prepare says so by name). A model whose lock does not say which file plays which role ("Which file is the model", below) is left out, and prepare gives the reason. So is a split build, unless the front door knows the role of its companion table ("Roles", below), and a Strata build always. So is a model locked with several vision projectors, until the user [chooses one](tiering.md#choosing-one-projector). So is an MLX build that oMLX cannot reach (next paragraph). Each model carries every draft linked to that artifact that is not removed, superseded or assigned elsewhere, has a verified copy, matches the model's format (GGUF or not) and needs no other artifact itself. A [Splash draft](model-browser.md#splash-drafts), a safetensors folder, matches a GGUF model as well as an MLX one, and is listed with `engines: ["splash"]` alone, so that it is offered to no other engine. A draft in an MLX build's own `-mtp` folder is listed under the model's own alias. The `revision` is the alias with the artifact's commit, or with a digest of its lock when it has no commit.

**A model stays listed through its update** (issue 368). Berth holds a request only for a model that is listed, and refuses one for any other at once. The newer revision has no verified copy at first. It is listed all the same, with `on_serving_tier: false` and no `files`, while an older revision of the alias has or had a verified copy: an update that began to replace the only copy leaves that one `partial`. Berth then asks prepare, which answers `202` while the download or a copy runs, and `409` with the reason when it failed. A draft stays listed with its model in the same way. A model that was never here, such as a first download that still runs, is not listed, nor is a retired or a removed one.

**Roles** (issue 378). A file the front door has to load has a role: `model`, `mmproj` (a projector), `draft`, or `ple`, the companion table of a [split build](model-browser.md#variant-parsing), which `llama-server` takes with `--ple`. Without it the model does not load. Two more are for speech models: `codec` and `voice` ([linked by hand](model-browser.md#codecs-and-voice-files)). So the front door says which roles it knows, with commas, in the query of both hooks: `?roles=model,mmproj,draft,ple,codec,voice`.

- **Left out means `model`, `mmproj` and `draft`**, and words ModelHarbor does not know are ignored. A model that needs a file in one of these roles that the list lacks, `voice` aside, is not in inventory, and prepare refuses it, before any copy, with the role's name. Each question is judged by its own list, never by an earlier one.
- The agent passes the list on as it is. An older agent drops it, and an older service ignores it: the split build, or the model with a codec, then stays unlisted, as with an older front door.
- The table is one of the model's own files. It is listed among `dependencies` with the model's alias and revision and its own size, which the model's `bytes` leave out, and has its path in `files`.
- A split build is offered with exactly one table in its lock. Refused whatever the front door knows: several tables, a table beside a complete model, any part of a Strata build, and a numbered set that lacks a part, unless it is the last one and the table is there, and a model whose name says that its table is left out (`no-ple-`) without one. A split build is never offered as a draft.
- A codec is an artifact of its own, which several models can share (issue 471). It is listed among `dependencies` with its own alias, revision and size, and its path in `files` is in its own library folder: it is never copied beside the model. Prepare brings it with the model, and neither is ready without it. A model is not listed before its codec has a verified copy, nor while it is known to need one and none is linked ([model-browser.md](model-browser.md#the-codec-comes-with-the-model)). A codec whose lock does not say which file it is keeps the model back.
- A voice file is optional. It is listed, and named by prepare, only to a front door that knows `voice` and while its copy is on the serving tier. Otherwise it is left out without a word and the model is served all the same. Prepare does not fetch it or wait for it.
- A dependency in another role, such as `tokenizer`, is not held back: it is listed, and the front door judges it.
- The service keeps the list an agent's front door gave last (`agent.front_door_roles`), only for the reason the Library shows.

**Which file is the model** (issue 466). `sources/gguf_roles.py` alone decides it for a GGUF model, by the names of the files in the lock:

- One file, or one numbered set (its first part), is the model once the files known to be something else are set aside: a projector, a companion table, a draft (`mtp-`, `dflash-`, `dspark-`, `eagle3-`), an adapter, a calibration file (`imatrix`), a codec or another known part of a speech model, a voice file, or a converter's test dump (`diff-harness-ref/`).
- Several other files are never guessed between, whether they are two builds of one quantization, different models or parts of one: the model is not offered, and the reason names the files. `Model-Q8_0-mtp.gguf` beside `Model-Q8_0.gguf` is such a case, since it is a whole model with its draft built in.
- A lock with only a projector, a table, a codec, voice files or test dumps has no model and is not offered. One file named like a draft, an adapter or a calibration file is offered when it is all there is.
- A codec or voice file in the same lock does not keep the model back. The front door is not told of it: the roles `codec` and `voice` are for linked ones.
- A name with a precision before "codec", such as `moss_tts_v15_q8_0_codec_f16`, is a model that holds its codec. `moss-tts-v1.5-codec-f16` is a codec.
- A linked draft with several files is left out of its model's drafts, and a required part with several keeps its model back.

The entry keeps its files and its lock. Names of speech parts come from CrispASR's model list and are matched narrowly; a name that is not known counts as a model file.

**MLX builds oMLX cannot reach** (issue 268). oMLX takes a folder with a `config.json` for a model and looks two levels below its model folder, `<model folder>/hf`. It finds `hf/<owner>/<repo>` and `hf/<owner>/<repo>@<short commit>`, but not a [build folder](model-browser.md#variant-parsing) in one. Berth would be told that such a build is ready, have oMLX rescan once, which unloads its idle models, and then fail. So the agent makes a view of the build (next section), and Berth gets that path. While no view exists and none can be expected, inventory leaves the build out, and prepare refuses it with the reason and copies nothing:

- The path the engine would get decides, not the label. A repository whose only files sit in one folder is left out too, and so is one that has a `config.json` only in folders below its top.
- A linked draft of an MLX model in such a folder is not listed, and prepare refuses it by name. The model itself is still offered. A draft in a build's own `-mtp` folder is as deep as the build, so it is never offered from `hf/<owner>/<repo>`. Only a repository without an owner (`hf/<repo>/<build folder>`) has both within reach.
- GGUF models are not affected: `llama-server` gets the file's path.
- Neither is a model known to work with `mlx-serve` and not with `omlx` (issue 436): it is offered by its own folder and gets no view, since `mlx-serve` loads the folder it is given.
- The Library's inspector shows the reason once an agent lists a `berth` engine ("Why a model is not offered", below).

Once its view exists, the build is offered like any other, with the view as its path; a linked draft and the drafter in the `-mtp` folder likewise, each by its own view.

**Before its view exists** (issue 443), a build is offered when a view can be expected, also with copies on colder tiers only. Inventory lists it with `on_serving_tier: false` and no `files`. Prepare starts the copy and answers `202` until the view is reported, then `ready` with the view's path. A view can be expected when all of these hold:

- The build can have one ("Which builds", next section).
- An agent can make it: the one that works the serving tier, or the local agent there, makes views and may write the tier. Not one that is too old or revoked, only makes a dry run, has the tier read-only or failed its last write check, nor a local agent without a root for the tier. An agent that is only disconnected, or does not reach the tier now, is waited for, as for a copy.
- Its copy on the serving tier, if there is one, is recorded inside the tier root, and no attempt to make a view of that copy failed.

Whether a view can really be made shows only after the copy. If it fails, the build is left out with the reason. That reason belongs to the copy on the serving tier and goes with it: once a rule removes that copy, the build is offered again, and the next request copies it again and may fail the same way. That is accepted, since the cause may be gone by then.

**Why a model is not offered** (issue 444). Once an agent lists a `berth` engine, the Library's inspector gives the reason (`not_offered` in the catalog API):

- A current model assigned to another tier than the serving one: that assignment, which Automatic or the serving tier would solve ([several models at once](tiering.md#setting-several-to-automatic)). For the archive tier it says that the model is retired. When prepare would still refuse the model once it is automatic, because of its files or its dependencies, that reason is named too. It comes from the checks prepare makes itself: no files in the lock, a role that the front door did not know when it last asked, a companion table that does not make a split build ("Roles"), no GGUF target, a numbered set that lacks a part, several separate model files, a build that oMLX cannot reach and that no view can show (its own or that of a part it needs), several projectors, two dependencies in the same required role, or a required dependency that was removed or superseded.
- Any other current model: the same reason from its files or dependencies.
- A dependency only when it is a draft that oMLX cannot reach or that has several separate files. A draft no model is linked to, and a removed or superseded artifact: nothing.

The `engines` of a model and of each draft is the hint from "Engine support", below. So are a model's `suggested_engines`, and the `incompatible_engines` that models and drafts have.

**Model type** (issue 455). A model may have `model_type`: what it produces, `text`, `embedding`, `reranker`, `image`, `video`, `speech` (text to speech), `transcription` (speech to text), `audio` (any other sound) or `other`. It is the [type](model-browser.md#model-type) the Library shows, a hint from the source, and is left out while none is known. Drafts have none. A front door that does not know the field ignores it, and one that reads it should expect values it does not know.

**Context length** (issue 449). A model may have `context_length`: the most tokens it was made for, prompt and answer together, as its own files state it. It says nothing of what an engine or this host can give. Drafts have none.

- **It is left out when it is not known**, and the model is listed all the same. It is never a guess.
- **Only for models with a source** (user decision 2026-12-29). A [local artifact](../CONTEXT.md#sources-and-catalog), one imported without a match, never has the field, even when its files state a length: no agent reads it from a tier, at a scan or at an import. Matching the model to a repository when it is imported gives it one.
- **Where it is read.** The service reads the artifact's own file at the source, at the lock's commit: `<architecture>.context_length` in the first 256 KiB of the GGUF file (the first shard), or `max_position_embeddings`, else `model_max_length`, in the build's `config.json`, under `text_config` first and else at its top. Lengths named elsewhere in a config (vision, drafter, rope scaling) do not count. The Hub's GGUF metadata is not used, since it is for a repository and not for one file. No weights are downloaded.
- **RoBERTa models** (`roberta`, `xlm-roberta`, `camembert`), such as many embedding models and rerankers, get none from a `config.json`: the number there counts two positions that no token can use.
- **A commit gone from the source** is read at the latest commit, when the file there is the locked one by its hash; otherwise the length stays unknown.
- **When.** On a worker pass, for at most 10 current artifacts that have none recorded, or no memory per token (below), those from before this was built included. Both come from one read, once per revision: a new one is read again. A read that failed is tried again after 6 hours, and a rate limit stops the reads as it does the [update check](tiering.md#update-check). Files that give no number are not read again.
- A Berth that does not know the field ignores it; using it is [Berth issue 175](https://github.com/cmacnichol/Berth/issues/175).

**Memory per token of context** (issue 464). A model, and each of its drafts, may have `context_bytes_per_token`: the bytes that the KV cache takes for one more token of one request, over all layers, keys and values together, with 16-bit values. A whole number above 0, for example `131072` for Llama 3.1 8B, so about 2.1 GB for 16,384 tokens.

- **What the host decides is not in it**: the number of requests, the context length in use and another data type of the cache. The front door works those in.
- **It may be too high and is not too low.** Where some layers keep only a sliding window (Gemma 2 and 3, gpt-oss, Phi-3 and others), all layers are counted in full, which gives 2 to 6 times what an engine takes at a long context. So a front door must not refuse a context length on this number alone. One known limit: with flash attention off, llama.cpp takes more than the number for a model whose layers differ (`deci`, such as Llama 3.1 Nemotron 51B). The number assumes it is on. It has not been compared with a running engine yet.
- **How.** The sum over the layers of KV heads × (key length + value length) × 2 bytes, from the file and by the rules of "Context length" above: the metadata of the GGUF file, or the `config.json`. Layers for multi-token prediction count.
- **It is left out when it is not known**, and the model is listed all the same. Only architectures and model types whose cache the formula was found to describe get a number. They are listed in `catalog/context_bytes.py`, with the keys that refuse a listed one too: compressed, shared or recurrent layers, or weights that are not 16-bit or whose type is not stated. So Qwen3.5, Qwen4, Gemma 4, DeepSeek and the other hybrid models have none, nor has a build whose files lack a value it needs, such as some Gemma 3 builds for MLX without `head_dim`.
- **A draft** has a cache of its own, to be counted beside its model's. A draft in its model's own files has no number, and neither has a DFlash draft.
- A Berth that does not know the field ignores it; using it is [Berth issue 206](https://github.com/cmacnichol/Berth/issues/206).

**Bytes read on demand** (issue 377). A model, a dependency or a draft may have `on_demand_bytes`: how many of its `bytes` belong to a table that llama.cpp reads from the file as needed and does not keep in memory, by the rule of [Size in memory](model-browser.md#size-in-memory). A whole number above 0 and never more than `bytes`, which stays the size on disk.

- **It holds for `llama-server` only**, from v0.7.0 on Apple silicon, and only while its lazy reading is on. The front door checks that; ModelHarbor does not know the version or the options.
- **It is left out when there is none or it is not known**, and the model is listed all the same. Every doubt leaves it out, so that no front door reserves too little.
- **Where it is read.** From the file's header at the source, and only for a model with a file over 4 GiB. The architecture comes from the read that gives the context length. Only the four architectures of the rule are read further, on a worker pass, for at most 5 artifacts. What a model page read already is not read again. A local artifact has it only when the same file was read for another one. A failed read is tried again after 6 hours, as above.
- A Berth that does not know the field ignores it; using it is [Berth issue 227](https://github.com/cmacnichol/Berth/issues/227).

### Views for builds oMLX cannot reach

Built 2026-12-23 (issue 268, step 3). A **view** is a folder `mlx-views/<name>` in the serving tier's model folder that holds one symbolic link for each file of one build. oMLX's whole model list fails while it sees a view whose files are gone (seen on macOS), so the order of the steps below matters.

- **Which builds.** An MLX or safetensors artifact whose files are all in one build folder, or in that and its `<build folder>-mtp`, which gets a view of its own. Not a build oMLX finds in `hf`, one that Berth is never offered (a dependency that is no draft), or an artifact with several builds or with files beside the build.
- **What is in it.** The build's files, with those of its `tokenizer-compat` folder at the top in place of files of the same name. The links are relative and lead only to files of that artifact. Before making a view the agent checks that each is a regular file of the size in the lock, reached without a link, and that no name leads out of the library folder or the view.
- **Its name** is what oMLX calls the model: repository, build and ten characters of a digest of library folder, build and alias; the drafter's is that plus `-mtp`. It is unique across repositories, builds and aliases, and stays the same through an update.
- **Who makes it.** The agent that writes the serving tier, host agent or local agent alike, at its start, after each job and otherwise every 10 minutes or when the service has something new. Not a dry run, and not on a tier it has read-only. The service holds the tier meanwhile (up to 120 s), so no job or scan starts there, and none is running.
- **Whole or not at all.** The links are made in `.modelharbor-views/`, which oMLX skips, checked, and shown by one rename.
- **It goes first.** Before a removal, a replacement in place, an import or [choosing one projector](tiering.md#choosing-one-projector) changes a file, and after the service's go-ahead (step 10), the agent renames every view that leads to such a file into `.modelharbor-views/`. If it cannot, the job fails with nothing changed. From the go-ahead the service gives out the view's path no more. Prepare answers `202` until an update's new view is there; a build that was removed is copied again when it is asked for.
- **Cleaning up.** At its start and after each job the agent takes away views with a link that leads to nothing and what a stopped run left, before anything else. Files removed by hand break a view until then. A folder of links in `mlx-views` counts as the agent's, whoever made it. A file in one is never deleted (macOS litter such as `.DS_Store` aside), and nothing follows a link to delete.
- **In use.** The agent reports a loaded view as the build folder it shows, so the guard protects that artifact. A view that is gone, broken, mixed or not made of links is reported by its own path, which matches no copy, so it guards the whole serving tier as any [unknown loaded model](tiering.md#guards).
- **An older agent** makes no view, so its builds are not offered, wherever their copies are. If views exist already, it is given no job in their library folders ("upgrade it"), since it would not take them away first.
- **When one cannot be made**, the reason stands in the Library's inspector and in prepare's refusal for as long as that copy is on the serving tier ([front door hooks](#front-door-hooks)). On Windows the account needs the right to create symbolic links.

Tested with real links on Linux, stopping at every file operation, and with stand-ins for the links on Windows. Not verified: that a running oMLX lists and loads a view the agent made, by which name, and how it behaves while one is renamed away.

### Engine support

Built 2026-12-23 (issue 235; `catalog/engine_support.py`). Which engine types an artifact is known to work with. The types are `llama-server`, `omlx`, `splash`, `basalt`, `mlx-serve`, `lm-studio` and `crispasr`, by the names Berth's hook contract uses (it ignores a type it does not know). The registry spellings `llama-cpp` and `llama.cpp` mean `llama-server`. The first row that applies wins:

| State | When |
|---|---|
| Incompatible | The user set it so. Nothing else does, and a failed load does not |
| Verified | An engine of that type reported this exact artifact loaded. The time it was last seen is kept; it does not expire |
| Compatible | A linked DFlash2 draft (`splash` only, below), the user set it as working, or the registry entry names the type; when that names none, the type is the format's default (GGUF: `llama-server`, MLX: `omlx`). An MLX model of the type image or video has no default, since oMLX makes neither, and a model for sound (Speech, Transcription, Audio) has none in any format |
| Unknown | Otherwise |

**Splash and its draft** (decided by the user, 2026-12-29). A model that depends on a DFlash2 draft is compatible with `splash`, and `splash` is verified or compatible for no other model. A DFlash2 draft here is a safetensors draft in the library, not removed and not Denied for `splash`, that is in the table of [Splash drafts](model-browser.md#splash-drafts), or whose engines name `splash` or the user set it as working. Without one the state is Unknown, whatever the registry entry, the user or an engine's report says, so `engines` and `suggested_engines` leave `splash` out; it is not listed as incompatible. The user's setting and the reports are kept and count once a draft is linked. The Library then says that the type needs a linked draft. A draft itself needs none.

Inventory's `engines` lists the verified and compatible types, those the user set as working first. An empty list means unknown, not unusable. Berth picks the engine.

**`suggested_engines`**, on each model in inventory, lists only the types the user set to Allowed, so Berth can tell the user's choice from what ModelHarbor worked out. It is empty when the user set none, every type in it is in `engines` too, and its order means nothing. It is a suggestion: an engine set in Berth, by a workload or as the model's default, comes first. Drafts have no such field, since a draft runs on its model's engine. A Berth that does not know the field ignores it; using it is [Berth issue 80](https://github.com/cmacnichol/Berth/issues/80).

**`incompatible_engines`** (issue 322), on each model and on each draft in inventory, lists the types the user set to Denied for that artifact, and nothing ModelHarbor worked out. A type that is only missing from `engines` may be one nothing is known about, which Berth is free to pick.

- It is empty when the user set none, and its order means nothing. No type in it is also in `engines` or `suggested_engines` of the same entry.
- Drafts have it, unlike `suggested_engines`: Berth decides by the draft's own lists whether the draft may run on its model's engine, and an empty `engines` means that it may. A linked draft has the types set for the draft, not its model's. A draft in the model's own files has its model's.
- It is a statement about the model, not an order: an engine named in Berth still comes first. A Berth that does not know the field ignores it; not picking such a type by itself is [Berth issue 85](https://github.com/cmacnichol/Berth/issues/85).

**What a new registry entry names** (`sources/engine_hint.py`). A download or import starts with the format's default (GGUF: `llama-server`, any other: `omlx`), with these exceptions.

- **Images.** An MLX model whose [type](model-browser.md#model-type) is image, by its repository's own task or tags, names `mlx-serve`, since oMLX makes no images (issue 372).
- **Videos** (issue 436). An MLX model names `mlx-serve` when it has a layout that engine reads, by the `model_type` in its `config.json`: `minimax_h3`, or `AudioVideo` with `connector.safetensors` beside it (LTX-Video). These are mlx-serve's own rules at v26.12.6. It says that the layout fits, not that the model runs: LTX 2.3 also needs a text encoder from another repository.
- **Speech, Transcription and Audio** (issue 455). A model names only the engines that know its family, and none when no engine does; the format's default is not assumed. That a family is known says that the engine recognises the model, not that it was seen running.

| Files | Engine | When |
|---|---|---|
| GGUF | `llama-server` | The variant has a projector. llama.cpp keeps half of every such model it runs in an `mmproj` file made by its own converter ([its list](https://github.com/ggml-org/llama.cpp/blob/master/docs/multimodal/tts.md)); a GGUF model without one is for another program, such as CrispASR, whisper.cpp or audio.cpp |
| GGUF | `crispasr` | No projector, and both of the following (issue 470). The architecture in the files' header is that of a speech or transcription family CrispASR loads, by its own table. And the files are made for it: the repository has the source tag `crispasr`, or is by `cstr`, who publishes nearly every model in CrispASR's own list. The architecture alone is not enough: llama.cpp, qwentts.cpp and CrispASR write `qwen3tts` or `qwen3-tts` into files that are built differently |
| MLX | `omlx` | The `model_type` in `config.json` is one oMLX detects: the speech-to-text, text-to-speech and sound-to-sound models of the mlx-audio version it is built with, but not the names chat models share (`qwen3`, `llama`, `dense`, `mimo`). Ming-3.0-tts 0.5B says `dense` and is known by the architecture beside it, `BailingMMNativeForConditionalGeneration` (issue 468). Kokoro and Parakeet are also known by the repository's name or tags when the config has no `model_type`, since oMLX detects those too |
| MLX | `mlx-serve` | The `model_type` is one it claims, with the file it waits for: Qwen3-TTS, Kokoro, Supertonic, Qwen3-ASR, Nemotron Transcribe, ACE-Step, YuE2, HeartMuLa, MiniMax Music 3, Stable Audio 3, Ming-3.0-tts 0.5B (by the same architecture; mlx-serve itself goes by two parts of the config that the source's metadata leaves out) and Nemotron 3 Diarization, which it loads only to tell speakers apart in a transcription |
| Safetensors | `mlx-serve` | Phonon (`gradium_phonon_tts`) and Ming-3.0-tts 0.5B, which it reads as published |

Read on 2027-01-01: oMLX at `5883092`, which is built with mlx-audio `a6fd88e`, mlx-serve at `3344931` (v27.1.1), and CrispASR 0.8.61.

The source gives one architecture for a whole repository. Where that is the one of a codec or another part, as for Chatterbox, CosyVoice 3, Dia and MOSS-TTS, the repository names no engine; the user can set `crispasr` to Allowed.

- **Any other image or video model** that is not GGUF, such as Wan, names no engine: which one runs it is not known, and oMLX does not.
- **Basalt.** A source repository can say that it is for Basalt. It does when it has the source tag `basalt` together with `mlx`, `mlx-lm` or `apple-silicon`. The tag alone is not enough: an unrelated CUDA engine uses it too. Such an entry names:

| Files | Engines |
|---|---|
| GGUF | `llama-server` and `basalt` |
| MLX | `omlx` and `basalt` |
| MLX in one of Basalt's own quantizations (MACaQ, QTIP, GSQ-RCO, PHOTON, FlatQuant, LIRQuant, Diff4Diff, Hadamard, by a source tag or the repository name) | `basalt` only: what undoes the packing is described only in Basalt's part of `config.json` |
| Any other format | `basalt` only |

An entry that already exists keeps the engines it has, also through an update; the user can set them. One exception (issue 436, which changes a decision of issue 372): an image or video model that names exactly `omlx`, because that was the default when it was added, or a model for sound that names exactly its format's default (issue 455), gets what a new entry would. So does such a model that names no engine, because none was known for it then (issue 468). The update check does it, and so do Update and Download again. An entry a registry import wrote, and one with an engine type the user set, are left alone. Which entries a registry import wrote is told by their remark (`notes`), since nothing else records it.

**What verifies a type** is stricter than what guards a file (step 10), because a guard may keep too much and evidence may not:

- The engine reported the model by path, and that path is the artifact's own model in its verified copy: a weight file of a GGUF artifact, or the model folder of any other. Another quantization or build in the same folder, a folder two artifacts share, a folder without a file name for GGUF, and a match by alias verify nothing.
- The load is finished. An agent reports a model an engine is still loading with `loading: true` (optional, no protocol change). It guards as a loaded one, and verifies nothing. An older agent does not send it.
- It counts for the engine that reported it. llama-swap's report never counts, since it starts another engine. For Splash the evidence is what its report rests on: the process answers, and its profile or `models:` names the artifact.
- Berth names the exact revision and, from `1.0.0rc2`, the type of its engines. A finished load of its own (in `loaded`) counts for the type of the engine it is on, while that engine answers and the artifact has a verified copy on the serving tier (issue 321). The agent sends these types as `ran_on`. A model Berth did not load and a dependency of a load, such as its draft, verify nothing. Nor does any load of an older Berth, or one an older agent reports.
- It is kept for the exact artifact, in the `engine_evidence` table. A new revision, another quantization and another conversion start without any, and so does a registry entry that is locked to other files.
- A model's load says nothing of its draft. A draft in the model's own files is always listed for `omlx`, unless that type is marked.

**The user's setting** per type is in the Library's inspector, **Engines**: **Not set**, **Allowed** or **Denied** (`compatible_engines` and `incompatible_engines` in `PATCH /api/catalog/artifacts/{id}`: every type so set; one type in both is refused). Allowed suggests the type to Berth; Denied takes it out and tells Berth so, for a model and for a draft. Not set brings the earlier state back, evidence included. An MCP client can set the same with `set_engine_support` ([tiering.md](tiering.md), "Move requests"). The Library can be filtered by the types a model is known to work with.

**Several Allowed types** are not ranked by ModelHarbor, and the order of its list makes no difference: the front door chooses. Berth's rule on 2026-12-27 (read in its source, not run):

1. An engine set on the workload or the model default in Berth comes first.
2. Else, among the engines of an Allowed type that serve the model's format and the task: Berth's default engine for the format, if it is one of them.
3. Else the first of them in Berth's host config.

- **A newer revision inherits these settings**, like the note and the tags. Updates apply on their own by default, and without them Berth could pick an engine the user has ruled out. They are shown and can be changed.
- A new alias beside a held revision, and an alias that the registry gives to another repository or format, start without them.
- A superseded revision's settings are read-only, and a removed model's cannot be changed until it is restored (`409`).

**Prepare** takes an alias and one listed draft's alias, or `null`. It makes a one-time move to the serving tier of exactly those artifacts, under the **Front door** requester mode in Settings; calls that need the same copies share the move. The agent turns the paths into absolute ones under its serving-tier root.

**Which waits are refusals** (issue 334). A wait that ends by itself is answered with `202 preparing`, so Berth holds the request. One that needs somebody is `409 refused` with the reason, and Berth's client gets that at once.

| The move waits for | Answer |
|---|---|
| Its turn, its running copy, another transfer of the model or of a dependency or draft it needs, queued removals that make room, an agent to run its job | `202` |
| A copy that an automation rule had only proposed: the front door's request approves it, and the next worker pass queues it | `202` |
| Only the in-use guard: by the last engine report the older revision that the copy replaces is loaded, or another model that shares a file with it | `202` |
| The in-use guard, for something no report will end: a load the front door keeps resident, the last report of an engine that has not answered for three engine intervals (45 s), an engine profile written by hand | `409` |
| The user's approval (of the request itself, under the **Front door** requester mode, or of a proposed download), room that nothing queued makes, a retry of a failed job, or any other guard, such as an unknown loaded model or a front door that does not answer. Also when the in-use guard holds the move too | `409` |

- **Why a wait.** Berth asks for a load it does not have. When it has just unloaded the model, the guard still rests on the last report, and the next one (every 15 s) ends the wait.
- **It counts for every part** the load needs: the model, its dependencies and the draft Berth named. One part that needs somebody makes the answer a refusal, with that part's reason. So a transfer of the draft that ends by itself does not hide a projector with no copy to come from. Whether there is room is known only once such a transfer has ended, and the answer can then still be a refusal.
- **How long.** The service sets no limit. While the older revision really stays loaded, the answer stays `202`, and each request ends at Berth's own hold limit. Transfers shows the move as blocked, with the reason.
- **Which of them only an unload ends** (issue 368). Two workloads in Berth can use one model with other load settings, which are two loads: the first keeps the older revision loaded, and the second waits for the copy that replaces it. So every `202` says `waits_for_unload`. With `true`, Berth unloads the older revision once it is idle, never a resident or a busy load. It is `true` only when **every** missing part could be copied now if the guard let it. It is `false` when one of them is being copied, waits for its turn, for room or for a back-off, when its agent is missing or has another job or scan, when another agent's scan or job holds a tier or folder the copy needs, and while a job changes the files or a view is awaited: a model that answers must not go for a copy that does not need it, or cannot start. An older Berth ignores the field, and one that gets none reads `false`.
- **Only the answer differs.** The copy still waits for the guard, which is read again just before the files change (step 10).
- The service tells the waits apart by their kind (`policy.JobWait`, `engines.needs_user`), never by the words of a reason. The agent passes the answer on as it gets it. `modelharbor-agent ready` (llama-swap) does not follow this rule: it still ends on such a wait.

**While a job removes or replaces a copy** (issue 276), from its claim until the claim ends, neither hook gives out that copy's path. Inventory lists the model, or the draft, as not on the serving tier. Prepare answers `202 preparing` and makes no move request. The same holds for every copy that lists a file the job replaces, such as a shared projector. A file that two variants share is not deleted with one of them, so removing one leaves the other available. A job that removes only projector files the user gave up changes no file of any copy's lock, so the model stays available; to the agent it is a `remove` job that lists those files.

- This closes the time between the fresh read (step 10) and the first changed file. Berth's state answer waits for its open prepares. So a `ready` given before the claim shows as a load in the fresh read, which releases the job, and after the claim none is given.
- It follows from the job's state alone, so nothing stays blocked when the job ends. If it failed, was released or lost its agent before the go-ahead, the copy is offered again. If files may have changed, the copy is `partial`, and the next prepare brings a new one.
- `modelharbor-agent ready` (llama-swap) does not follow this rule: it can still report such a copy ready.

**A release just before the files change** (issue 276). Berth loads from the inventory it kept while the service or the agent gives no answer. That inventory can still list a path whose files a job has begun to change. So the agent that lists Berth first sends `POST /v1/release`, over loopback with the hook token. After a `200` Berth no longer uses the paths it kept for that alias until prepare says `ready`, also after a restart of Berth. The order, inside the claim:

1. The fresh read (step 10). If anything the job changes is in use, or Berth has any revision of the alias loaded, the job is released and nothing is sent. The one exception is a load of the job's own alias for an action the user started (next paragraph).
2. A release for the job's alias, and for the alias of every other copy that lists a file the job changes. The service names them.
3. The fresh read again, because a load may have started, and then the go-ahead.

- It is sent for every removal or replacement on the serving tier, whatever started it ([ADR 0006](adr/0006-serving-moves-to-a-front-door.md)), and never when no agent lists a `berth` engine. A new copy that changes no other copy's files needs none.
- A `409`, any other status or no answer releases the job with the reason, and no file is touched. An alias that was already released can be loaded again at its next prepare.
- If the service stops answering after the release and before the first changed file, Berth cannot load that alias until the service is back, although its files are intact.

**Unloading a loaded model for the user** (issue 267). The same release, in the same place, also unloads the model when the user started the action: an applied update, Remove model, or retiring. Which actions count is in [tiering.md](tiering.md#a-loaded-model-and-the-users-actions). The service decides it from what it recorded and sets `by_user` on the job.

- Berth unloads every load of the alias, of any revision, and every load that uses it as a dependency, or none of them. Another model that shares a changed file is never unloaded: while it is loaded the job waits.
- A `200` does not replace the guard. The state is read again, and only that read gives the go-ahead. If the model was loaded again in between, the job is released and asks again on a later pass.
- A `409` (busy, loading or resident) releases the job. Its wait shows Berth's reason; when the state read just before showed the load as resident, it first says to unload the model in Berth or clear its resident mark. Nothing is decided by Berth's wording. The job asks again after the usual back-off of a released job (below 15 minutes).
- A workload, a model loaded past Berth, an unknown load and a Berth that does not answer still stop a removal before anything is sent. A workload does not hold an update back.
- Before an update is copied to the serving tier, the last report is looked at: while it shows the model resident or answering requests, the copy waits with that reason. Otherwise the whole model would be copied again after each refusal.
- Neither the token nor Berth's answer is logged; the reason is shown with the job.
- Mixed versions keep the model loaded or keep the guard. A service from before this never names a loaded alias. An agent from before it but after issue 276 releases what the service names and reads again, as above; it just does not say that a model is resident. An agent older than that sends no release and changes nothing.

**State.** The `berth` adapter reports each load and each dependency it names by alias and exact revision, and every workload with its alias and draft. A state that lacks any of these, or a load's `id` or `names` list, reads as not reachable. An empty `names` is valid: no workload or alias points to the load any more, and it still keeps its files in use. **Use** comes from the state's `requests`: how many requests each revision has had since Berth started. The agent reports the difference since its previous read, also for a revision that is no longer loaded; a changed `since` means the counts began at 0 again. Its first read after it starts only sets the baseline. There are no token counts. Counts the agent cannot read are 0 for that report, and the next ones it can read have them too; that never makes Berth unreadable. With a Berth that sends no counts, or before there is a baseline, a request in flight or queued, or a `last_request_at` that moved since the previous read, counts as one estimated use. So no request is counted twice, and a few can be missed: those around a restart of the agent or Berth, and those of a report that did not arrive. The agent keeps that time per load `id`, because one alias can have several loads at once, and forgets it when a state no longer lists the load.

**Models Berth did not load** (issue 321). Berth also says, for each of its engines, which models are in its memory that are not Berth's loads (`others` in its state, `1.0.0rc2` and later). The agent sends them apart from Berth's loads, in `behind` of the report, each with the tier and folder its path leads to, as in a direct read. A [view](#views-for-builds-omlx-cannot-reach) and oMLX's folder for a GGUF model lead to the artifact they show.

- **The guard is that of a direct read.** The artifact and every draft linked to it are in use, whatever the alias, in the last report and in the fresh read before a change. A path that is missing or leads to no copy is an unknown loaded model, which guards the whole serving tier. They add no use.
- **A release never clears them**, not even while Berth has loaded the same model too: an action the user started waits until the engine has let go of it.
- **Not known** (`others: null`, or something the agent cannot read) is not "none". The last known ones stay in force. No job that removes or replaces files on the serving tier starts, and Remove model is refused while the model has a copy there. The fresh read releases a job that had started. The reason names the engine, and the job goes on without the user once Berth knows again.
- **Mixed versions.** With a Berth, an agent or a service from before this, the guard is as it was, without these models. An older service does not read `behind`, and they are never listed among Berth's own loads, which a release may end.
- A [read speed](#read-speed) test waits for them too, since Berth does not say whether they are answering.

**Engines behind Berth.** From Berth `1.0.0rc2` on, an engine Berth sends requests to needs no entry of its own, when the agent and the service are as new as this version (issue 321). The Engines page says when one of them is too old. Without the entry these are lost:

- Token counts, which Berth does not have.
- The folders oMLX lists: whether it has found a new copy, and the badge **Views not listed**.

With an older Berth, or an older agent or service, keep the entry of an oMLX: nothing else shows what was loaded past Berth. An entry that is there goes on working. Give it `front_door:` with the name of the `berth` entry in the same list. For oMLX this is required: it leaves the [refresh](#omlx-behind-berth) to Berth. A model both report loaded, matched to the same artifact, is then one load:

- Berth's report alone says what is in use, so a linked draft Berth does not name is free. The direct report still guards what Berth does not report loaded, with every linked draft.
- **Berth's request counts are the only ones** for every model of an engine behind it, loaded or not, once Berth sends counts (`1.0.0rc2` and later; decided 2027-01-01). The engine's own entry adds tokens and the time loaded. A request sent straight to the engine, past Berth, counts toward no use. While Berth does not answer, its last answer says whether it sends counts, so the engine's do not step in: two counters read at different moments count some requests twice.
- With an older Berth, use comes from the engine's own counters where it has any, else from Berth's estimate. This also holds for a model that was used and is out of memory again.

Without `front_door:` both reports count, which keeps too much and never too little. The agent refuses a name that is not a `berth` engine in its list; in `harbor.yml` such a name changes nothing here. The Engines page shows it as "Behind".

**What the guard does with it:**

- A load keeps its exact revision in use. A revision the catalog does not know keeps every revision of the alias in use, and an unknown alias guards the whole serving tier, as any unknown load does.
- A workload keeps its alias's current artifact in use, with what that always needs and the draft the workload names. Other linked drafts are free, unlike with an engine read directly. The service stores the workloads as Berth names them (`front_door_workload` table), so they follow an alias that moves.
- While Berth does not answer, its last report stays in force, and no copy on the serving tier is removed or replaced. The job waits when the last report already says so, and is released when the fresh read just before the change (step 10) gets no answer. That read must come from the agent that lists Berth, so a job run by another agent is released too.
- Remove model is refused unless Berth's last report is an answer and not stale, also with no copy on the serving tier.
- To say that Berth is gone, take it out of `agent.yml` and restart the agent ("An engine no longer listed", step 10), or remove the agent.

## What this leaves open

- See [platform checks](plan.md#phases) for host verification and [guards](tiering.md#guards) for the protection when a loaded model cannot be identified (issue 181).
- Tier budgets still use catalog arithmetic. The free space an agent reports is stored and shown (Tiers page, "Drive space" in [tiering.md](tiering.md)); using it for the pressure watermarks of tiers other than the archive is the plan's "Measured free space" gap.
