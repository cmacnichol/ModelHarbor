# Host agent: cross-OS review and fix plan

Written 2026-12-13 from the agent-related GitHub issues, the Windows test run (issue 93, build `aa4d7e6`), the macOS test run (issue 94, build `9b3192c`) and the code on `main` at `76b08d2`. The Linux run (issue 95) has not started, so the Linux agent is covered only by CI's unit tests.

Tracking issue: 131. Each issue below carries an `agent-phase-N` label. This file plans the work. [plan.md](plan.md) stays the owner of decisions and status; move each item there (or to its issue) as it is taken up, and delete this file when the last phase closes.

## 1. Does a bug found on one OS exist on the others?

"Shared" means the cause is in code every agent runs (`backend/src/modelharbor/agent/`, or the service code that applies an agent's result), so the bug exists on every OS whether or not a run reached it. No fix for any issue below is on `main` yet.

### Found on Windows

| Issue | Cause, as read in the code | macOS | Linux |
|---|---|---|---|
| 100: a failed removal marks the copy `missing` and leaves the files | `tiers/dispatch.py` `apply`: any failed `remove` that passed its first irreversible step sets the copy to `missing`. `agent/transfer.py` `remove_files` stops at the first file it cannot delete and does not say which files went. | **Affected.** Not reached in the run. Any delete that fails does it: a permission error on an NFS share whose user ID does not match, a share mounted read-only, a busy file. More likely now that the model shares are NFS. | **Affected**, same cause. |
| 117: tier stays `reached` while its share is gone | `agent/runner.py`: the tier report is sent at `hello` and every 30 minutes. A job released with "the folder is not there" or a missing marker sends no report. | **Affected.** Not tested (M7, M15 not run). | **Affected.** |
| 118: `check` says `reached` whatever the access | `agent/cli.py` `cmd_check` makes no write test and prints neither the read result nor read-only. | **Affected.** The macOS run saw the same gap from the other side: `check` does not say a tier is read-only (7.5). | **Affected.** |
| 103: a failed import blocks Remove model and cannot be cancelled | Service code (`tiers/jobs.py` `cancel`, `tiers/removal.py`). | **Affected.** | **Affected.** |
| 105: llama-server use not counted without a request counter | `tiers/engines.py`: with `requests: None` the token counts are dropped. | **Affected, and seen**: the macOS run recorded 0 requests with `--metrics` on (9.2) and put it down to "not built". It is this bug. | **Affected.** |
| 98: a path over 260 characters is refused as "outside the tier root" | `agent/executor.py` `inside` resolves the path before `long_path` adds the extended-length prefix. | Not affected (no such limit). | Not affected. |
| 115: a local account cannot start the scheduled task | Task Scheduler does not grant the batch logon right; the installer does not check it. | Not affected: the LaunchDaemon started at boot as a standard service account with nobody logged in (M2). | **Not tested.** No equivalent right in systemd; check in the Linux run that the unit starts as the `nologin` system account. |
| 116: `uv tool install` into a shared folder leaves files the service account cannot read | uv hard-links from the installing user's cache. | Not affected as written: the README installs as the service account into its own home. Two gaps instead: the account can change its own executable, and an engine account that runs `ready` needs its own install (the run did this; the README does not say so). | Same as macOS; **not tested.** |
| 126: drive letter mapped in another session reads "the folder is not there" (W10) | No hint for a drive-letter root. | Not applicable. | Not applicable. |
| 124: free-space messages read "0.0 GB" on a small volume (7.4) | `agent/executor.py` formats in GB only. | **Affected.** | **Affected.** |
| 130, 129: `ready` exits -1 on Ctrl+Break; Task Scheduler's End not verified | Windows spawn-and-wait path. | Not applicable (`ready` replaces itself with the engine). | Not applicable. |

### Found on macOS

| Issue | Cause, as read in the code | Windows | Linux |
|---|---|---|---|
| 120: an import whose folder differs only in case merges into an existing folder | `api/found.py` looks for an existing local artifact with an exact-case match on the repository. The folder locks in `tiers/dispatch.py` already compare in lower case; the registry check does not. | **Affected** (NTFS ignores case). W3 tested only aliases and one download, not a local import. | Affected only where the tier is on a case-insensitive share. |
| 113: a refused import leaves an empty artifact | Service code: the artifact row is created before the job runs and is not removed when the agent refuses. | **Affected, and seen**: issue 98 reports the same leftover entry. | **Affected.** |
| 114: import of a retired artifact's files removes the working copy at once | By the retire rule; needs a decision. | Same. | Same. |
| 97.1: plist assumes the agent runs as the engine account; no `Umask` | macOS template. | Not applicable (ACL inheritance). | Same gap: the unit has no `UMask=`. |
| 97.2, 97.3, 97.5: in-use paths for wrapper commands, scoped llama-swap key, `check` for unknown `ready` aliases | Shared engine adapter and `check`. | **Affected.** | **Affected.** |
| 97.4: `mount: true` on a folder below a share root | Settled by the design change: the root is the mount point and the tier's folder is added (section 2). | Not applicable today: `mount` is not checked on Windows. | Settled the same way. |
| 130: `ready` needs `MODELHARBOR_AGENT_CONFIG` in llama-swap's `env:` | Docs only. | Same; the Windows run passed 9.3 but the spec does not show the `env:` line. | Same. |
| 130: stopping llama-swap leaves the engine running | llama-swap's behaviour after `ready` has become the engine. While `ready` is still waiting it holds the port itself and does not notice its parent has gone. | **Not tested.** The job object ties the engine to `ready`, but nothing ends `ready` when llama-swap goes. | **Affected** (same as macOS). |
| 125: an agent's tier report lacked free space for one tier (7.4) | **Not explained.** `tier_report` sends free space for every tier whose folder is there. Reproduce before fixing. | Not seen: free space was reported for all three tiers. | Unknown. |
| 128: agent output is in `agent.err.log`; `agent.log` stays empty | The agent logs to stderr and the plist names two files. | Not affected (one file). | Not affected (journal). |

### Not agent bugs, found by the same runs

Service or UI only, the same on every OS, each with its own issue: 99, 104, 106, 107, 112, 102, 90, and 108 (no download proposed in place of a copy; a copy with no route is `queued`, not waiting). They are outside this plan except where a phase below says so.

## 2. Design changes not yet built

Issue 122 and `docs/host-agent.md` ("Tier paths", "Network shares are mounted by the administrator"). The spec, the macOS README and one comment in `agent.example.yml` were updated (PR 123). **No code follows the new design on any OS**, and these still describe the old one (the docs are issue 127):

- `agent/config.py`, `agent/runner.py`, `agent/cli.py`: a tier's value in `agent.yml` is the model folder itself, and `mount: true` tests that folder.
- The service: `Tier.root` is an absolute path typed in the web UI; the local agent opens it (`agent/local.py`, about 30 uses of `.root`).
- `deploy/agent/README.md` (step 4), `deploy/agent/linux/README.md` (CIFS with a credentials file, "mount each tier's own folder"), `deploy/agent/windows/README.md` (roots that end in `\models`), the SMB `autofs` section of `deploy/agent/macos/README.md`, and the Linux and Windows examples in `agent.example.yml`.
- "Copying out of the serving tier" in `docs/host-agent.md` shares the model folder and maps it as a tier path.

Open points the design leaves: how existing absolute roots are migrated, how a container gets its local root, what "mount point" and "mount source" mean on Windows (a UNC root, a mapped drive), and whether an agent on the old protocol may still connect.

## 3. Phases

Each phase ends with `uv run pytest`, `uv run ruff check` and, where the UI changes, `npm run build`. CI runs the backend tests on all three systems, so every fix below gets a test that runs on each.

### Phase 0: decisions and housekeeping (no code)

1. Decide issue 114 (keep or remove the working copy after importing a retired artifact's files).
2. Decide issue 118: a `check --write` option, or `check` says the write result is known only once the agent runs. Recommended: both, with `check` always printing read, read-only and "write not tested".
3. Decide issue 105: count use when token counters grew (recommended, as an estimate of at least one request).
4. Decide the three open points of issue 122 named in section 2 (migration, container root, Windows mount report), and whether protocol 4 agents are refused after the change.
5. Correct the test plan text (issue 92: checks 2.3, 4.4, 5.9, 6.1, 7.3, 8.1, 14.4 to 14.6) and tick the body of issue 94 from its comments.
6. Triage: issues 97 to 122 are `needs-triage`; label each for its phase.

### Phase 1: shared job and copy correctness (every OS, no protocol change)

**Built 2026-12-13, merged (pull request 132).** 945 tests pass on Windows with lint and the frontend build. Not yet run: the POSIX removal tests, PostgreSQL, a real case-insensitive volume, a real network share, the UI in a browser, a live `llama-server`. Beyond the items below: the lease-expiry path now also leaves a removal's copy `partial`; a failed import's job record goes with the entry it wrote, and its reason is kept on the found model (two new nullable columns); issue 98's cause was the import's own containment check, and Windows paths now always use the extended-length form.

1. **Issue 100.** `remove_files` reports which files it removed. A failed removal that removed nothing leaves the copy `verified`; one that removed some files marks it `partial`, never `missing` with files on disk. Retry runs the removal again. Tests: a file that cannot be deleted, on POSIX (a folder without write permission) and on Windows (an open file).
2. **Issue 113** (and the leftover entry in issue 98). A refused or failed first import of a new artifact removes the artifact row it created, or marks it so the name can be used again.
3. **Issue 103.** A failed import can be cancelled; Remove model is allowed after it; "an import".
4. **Issue 120.** A new library folder is compared without case against every folder in the registry; a clash is refused with the existing folder named. Covers local imports and source repositories.
5. **Issue 98.** Apply the extended-length prefix before the containment check, and give a path-length reason when a path still cannot be opened. Test on Windows with a path over 260 characters.
6. **Issue 105.** As decided in phase 0; keep the token counts.
7. **Issue 124.** Free-space messages show MB below 1 GB.

### Phase 2: tier folders, the tier report and `check` (protocol 5)

One protocol change carries the design and the two reporting bugs that touch the same report.

**Built 2026-12-13, merged (pull request 133).** 1009 tests pass on Windows with lint and the frontend build; the Tiers and Agents pages were looked at in a browser on a scratch backend. Decided: the migrated root is kept in the database and `local_roots` overrides it; agents below protocol 5 are refused; `check` always runs the write probe (no `--write` option). The tier marker stays in the model folder, so no file moves. Issue 125 was not reproduced. Not yet run: macOS, Linux, PostgreSQL, the POSIX mount and permission tests, a real share or mapped drive. The deploy READMEs and `agent.example.yml` still describe model folders and say `check` changes nothing (phase 3).

1. **Service model.** `Tier.folder` (default `models`); the absolute root leaves the web UI. Local roots come from the service's machine configuration (`local_roots` in `harbor.yml`, or the container's mount). Migration splits each existing root into root and folder; copy records do not change.
2. **Agent config.** A tier's value in `agent.yml` is its root; the model folder is root plus the tier's folder, which the service sends. `mount: true` tests the root.
3. **Tier report** (at `hello` and in each report): resolved folder, whether the root is a mount point, the mount's source, free space, read and write results. The service flags a tier whose agents report different folders. The Tiers page shows these as read-only, and "waiting for an agent that reports a folder" when none does.
4. **Issue 117.** When a job or scan is released because the folder or marker is missing, the agent checks that tier and sends its report at once; the service marks the tier not reached from that report.
5. **Issue 118** and the read-only gap. `check` prints, per tier: root, folder, mount state, read result, read-only (and where it is set), and the write result or that it was not tested. Add the option decided in phase 0.
6. **Issue 126.** `check` gives a hint when a drive-letter root is not there (Windows). **Issue 125.** Reproduce the missing free-space report from the macOS run and fix it here if it is real.
7. `init-tier`, the marker and "Copying out of the serving tier" follow the root-plus-folder rule.
8. Tests on each OS in CI: root plus folder, a root that is not a mount point (POSIX), a UNC root (Windows), the migration.

### Phase 3: service templates and READMEs, per OS

**Written 2026-12-13, merged (pull request 136).** Docs, templates and the Windows installer; no Python. The Windows installer was parsed, linted and run as a dry run only: nothing was run with `-Execute`, so the batch-right check against the real system, the grant and the one-off task are unverified. Nothing in the Linux README or unit has run (issue 95); on macOS the single log file and the one-account layout have not run. Decided on the way: one service account on the inference host, so issue 97 item 1 is dropped; issue 114 keeps today's behaviour.

Issue 127. All three, plus `deploy/agent/README.md` and `agent.example.yml`: roots, not model folders; shares mounted by the administrator; NFS for the model shares; the test of a correct install is `check` run as a new standard service account.

- **Windows.** Issue 116: `UV_LINK_MODE=copy` in the install block. Issue 115: the installer checks the batch logon right for the account and stops with the reason, or grants it when asked; the README names result `0x41303` and event 4625. Issue 129: replace `runas` (needs a console) with a one-off task for `check` and `init-tier`. State what Task Scheduler's End does once verified.
- **macOS.** Issue 97.1 is dropped: one service account runs the engines and the agent (decided 2026-12-13, [plan.md](plan.md), "Accounts on the inference host"), so no `Umask`, shared group or second install of `ready` is needed. Issue 128: say that output is in the stderr log, or send both streams to one file. Replace the SMB `autofs` section with the NFS steps that passed; keep SMB as postponed.
- **Linux.** Replace the CIFS section with the same NFS and root rule; `RequiresMountsFor=` names the roots; add `UMask=`. Nothing here has run: mark each step as unverified until phase 5.

### Phase 4: engines and `ready`

**Built 2026-12-13, merged (pull request 145).** Two review fixes made after the merge (commit `7b91f58`: the older revisions of a reported alias stay guarded; `ready` leaves a call to the daemon that holds it after its parent went) are not on `main` yet. 1076 tests pass on Windows with lint. Items 1 to 5 below are built; item 6 stays blocked. No live llama-swap or engine was used: whether llama-swap's `/running` gives each model's `cmd`, the bearer header for its key and its `auth` config format are unverified, and the parent watch on macOS and Linux has run nowhere but CI. Beyond the items: a `config:` key on a llama-swap engine entry (its config file, so `check` sees models that are not running), `GET /api/agent/aliases`, exit code 7 for a parent that has gone, and `ready` on Windows now passes an engine's exit code on unchanged (the -1 of issue 93 was an overflow).

1. Issue 97.2: the in-use guard for engines started through a wrapper (read the alias from `ready`'s arguments, or document the `models:` entry).
2. Issue 97.3: document and test a llama-swap key that only reads `/running` and the metrics.
3. Issue 130: show `env: MODELHARBOR_AGENT_CONFIG` beside the `cmd` example in `docs/host-agent.md`.
4. `ready` exits while waiting when its parent has gone (every OS). Test on Windows whether stopping llama-swap leaves an engine behind. Document the Windows exit code on Ctrl+Break.
5. Issue 97.5: `check` lists llama-swap models whose `ready` alias the service does not know.
6. Issue 84 (`ready --hold`) stays blocked on open question 7 in plan.md.

### Phase 5: run the checks again

Planned 2026-12-13. Nothing in phases 1 to 4 has run on a real host: every fix was unit-tested, on Windows and in CI. Phase 5 is running, not building. A check that fails gets an issue and a fix of its own; the run goes on.

The test plan is the body of issue 92, with one checklist per system in issues 93 (Windows), 94 (macOS) and 95 (Linux). Check numbers below are the plan's.

#### 5.0 Before any run (no host needed)

1. **Put the two review fixes on `main`** (commit `7b91f58`), and run every check on one commit of `main` after that. Record the commit in each run.
2. **Correct the test plan** (issue 92's body), which phases 2 to 4 made wrong in places:

   | Where | Now |
   |---|---|
   | 4.4, 7.1, 12.3, W1, W10, M7, M8, L6 | A tier stores a relative folder; each `agent.yml` names the tier's root (`local_roots` for the local agent). Check the report's `root`, `folder`, `path`, `mount` and `storage`, and the one-storage rule (a second marker is refused without `--replace`). 4.4's control is "File work by", not a checkbox. |
   | 7.1, 14.4 | `check` always writes a probe and removes it, prints a block per tier, and exits 0, 1 or 2. 14.4 is tested as first written. |
   | 14.5, 14.6 | A tier whose share is gone turns not reached within about a minute and recovers; staying `reached` is a failure. |
   | 9.3 | Name `ready`'s exit codes, 7 for a parent that has gone among them; on Windows the engine's own code is passed on. Add: `check` lists llama-swap aliases the service does not know; an engine started through a wrapper is in use. |
   | 9.4, M4, 14.7, M12 | One service account on the macOS inference host: the two-account steps go from the macOS list. 9.4 stays for Windows and Linux (L7). |
   | 14.7, M11 to M14, L6, L11 | Shares are NFS, mounted by the administrator under `/nas/<share>` (macOS) or `/mnt/<share>` (Linux). The keychain, autofs-credential and credentials-file steps go. |
   | W6, W8 | The installer's `-GrantBatchLogonRight` and `-AgentCommand`, not `runas`. `UV_LINK_MODE=copy` at install. |
   | Section 8, macOS | One log file. |
   | 2.3, 5.4, 5.9, 6.1, 7.3, 8, 11.3 | The corrections in issue 92's comments, never folded into the body. |

3. **Reword issue 64**: item 1 names protocols 3 and 4 (agents below 5 are refused); item 9 says `ready` runs "under the engine's account without the agent's token", which one account ends.
4. **Refresh the three checklists** (issues 93, 94, 95) from the corrected plan. Issue 94's boxes were never ticked; tick them from its comments first.

#### 5.1 Windows (issue 93): first, the machine is at hand

Scratch environment as before: a scratch service on loopback, local folders and a scratch share on the same machine, scratch accounts. No real NAS. The administrator part changes accounts, a user right and a scheduled task on the workstation, so it needs a go-ahead and an elevated session.

| Step | Checks | Closes |
|---|---|---|
| Fixed, never run | W2 (a path over 260 characters: scan, import, copy, remove), W5 (a file open in another process: the copy stays, the removal is retried), 5.6 (a failed import no longer blocks Remove model), 9.2 (llama-server use counted without a request counter) | 98, 105 |
| Tier folders and `check` | 7.1, 14.4 (read-only and no-access roots, the drive-letter hint), 14.6 (the share removed mid-run), W1, W10, an upgrade of a database with absolute tier paths | 117, and 125 if the free space is there for a read-only tier beside a writable one |
| Installer, elevated | 8.1, W6, W8, 14.8 with `-Execute`: the right read and granted, `check` and `init-tier` through the one-off task, Task Scheduler's End with a job running, a failing start, 14.5 (a boot with nobody logged on), W13 (wake from sleep) | 129 |
| `ready` and llama-swap | W7 with Ctrl+C; 9.3 with a real llama-swap: stop it while `ready` waits (code 7, port free) and while the engine runs (no engine left); whether `/running` gives each model's `cmd`; the bearer header; a key limited to the two endpoints | 97 items 2, 3, 5 on Windows |
| Never run | W4, W3 with two real repositories, 6.1 idle, 6.2 last copy by hand, 7.3 lease wait-out, 7.7 | |

#### 5.2 macOS (issue 94): the inference host

Needs the owner first, since each is a change to the inference host or the NAS: the move to one service account, the NFS exports and the mounts under `/nas/<share>`, and a go-ahead for each download. Until the mounts exist, only the local part can run.

| Step | Checks | Closes |
|---|---|---|
| Local, no share | M1 (folders that differ only in case), 5.9 (the kept-copy link), 5.6 (import of a retired artifact; an empty artifact is not left), 9.2, 7.4 and 7.5 (`check` says read-only; free space per tier), M7 (an external drive unplugged) | 125 |
| Service template | Section 8 on one account: the LaunchDaemon, one log file, a reboot | 97 item 1 stays dropped |
| NFS shares | 14.1 to 14.8, M8, M11 to M15, M16: `mount: true` on a root that is a mount point with the model folder below it, a read-only export, the share unmounted mid-run and at boot, a wrong user ID (a refused delete keeps the copy) | 117 on macOS |
| Engines and `ready` | 9.3 with llama-swap: in use for an engine started through a wrapper, `check` against the real config, the scoped key and its `auth` config, llama-swap stopped while `ready` waits and after the engine has replaced it (what is left behind); M9 (oMLX, LM Studio); M5 | 97 |
| Never run | 4.3, 5.12, 7.1 with a fresh marker, 7.7, M6, M10 | |

#### 5.3 Linux (issue 95): the whole run

Waiting on the owner naming the machine: systemd and a container runtime, a full host and not a container (section 8). Then the whole checklist, 1.1 to 15.2 and L1 to L13, with the rules of the Windows run (pids recorded, boxes ticked, placeholders only, clean-up checked). It is the first run of the Linux README and unit, of the parent watch outside CI, and of NFS under `/mnt/<share>`. L2 (root), L6 (a real share) and the proxy part of L5 need a go-ahead each.

#### 5.4 Close

1. Issue 64, item by item, on the real hosts: the copy out of the serving tier (item 8) and `ready` with a second ready tier (item 9) need both hosts and the NAS.
2. Close 93, 94, 95, 64, 97, 98, 105, 117, 125, 129 as their checks pass; move every "unverified" line of plan.md that a run settled.
3. Close issue 131.

**Order.** 5.0, then 5.1. 5.2's local part can run beside 5.1; its share part waits for the mounts. 5.3 whenever the machine is named. 5.4 last.

**Not in phase 5:** issue 84 (`ready --hold`, blocked), issue 134 (more than one serving tier, a design question), and the service bugs the same runs found (90, 99, 102, 104, 106, 107, 108, 112). Those bugs make checks 2.4, 4.1, 4.9, 6.4, 6.5 and 11.3 fail again unless they are fixed first.

## 4. Order and risk

- Phase 1 can start now: nothing in it waits on a decision except item 6.
- Phase 2 is the largest change and the only one with a migration and a protocol change. Agents and the service must be upgraded together unless protocol 4 is kept working.
- Phase 3 depends on phase 2 for the root rule, but the Windows fixes for issues 115 and 116 do not and can go first.
- Until phase 1 item 1 is in, a removal that fails on an NFS share leaves the catalog and the disk disagreeing, on every OS.
