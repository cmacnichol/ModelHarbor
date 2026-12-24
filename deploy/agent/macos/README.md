# Host agent on macOS (LaunchDaemon)

Runs `modelharbor-agent run --execute` at boot as the service account, with nobody logged in, and starts it again when it exits. Design: [docs/host-agent.md](../../../docs/host-agent.md), step 8. Common steps for every OS: [../README.md](../README.md).

Placeholders: `<service-user>` is the one service account on the inference host: it runs the engines and the agent, and owns the serving tier's folder (decided 2026-12-13, [plan.md](../../../docs/plan.md), "Accounts on the inference host"). It is a standard account, not an administrator. `nas.example.lan` is the NAS; `com.example.modelharbor-agent` is the daemon label.

## Where the real plist lives

[`com.example.modelharbor-agent.plist`](com.example.modelharbor-agent.plist) is a template. The real plist for the inference host is kept in the provisioning repo and written from this template. It holds no secret, so it can be kept in a repository: it sets only `MODELHARBOR_AGENT_CONFIG` and `MODELHARBOR_AGENT_TOKEN_FILE`. The tokens live in `agent.env` on the host, which is never in any repository.

## Install

1. **Install the command** as the service account (it lands in that account's `~/.local/bin`):

   ```sh
   sudo -u <service-user> -H /opt/homebrew/bin/uv tool install <path-to-checkout>/backend
   # or: ... uv tool install "git+https://github.com/<owner>/ModelHarbor#subdirectory=backend"
   sudo -u <service-user> -H /Users/<service-user>/.local/bin/modelharbor-agent --help
   ```

   The command is in the service account's own home, so that account can change its own executable. With one account that also runs the engines this is accepted; install it elsewhere if that matters to you.

2. **Create the folders**: the serving tier (root `/opt/ai`, models in `/opt/ai/models`), the configuration folder and the log folder.

   ```sh
   sudo mkdir -p /opt/ai/models "/Library/Application Support/ModelHarbor" /Library/Logs/ModelHarbor
   sudo chown -R <service-user> /opt/ai /Library/Logs/ModelHarbor
   ```

   Engines are set up to read models from `/opt/ai/models` and nowhere else (plan, "Engines read the local models folder"). If the download host is to copy out of the serving tier, share `/opt/ai` read-only to it (`docs/host-agent.md`, "Copying out of the serving tier").

3. **Write `agent.env`**, owned by the service account, mode 600. Create it empty with the right mode first, then fill it in with an editor (by hand or from the secret manager), so the token never appears on a command line or in shell history:

   ```sh
   F="/Library/Application Support/ModelHarbor/agent.env"
   sudo install -m 600 -o <service-user> /dev/null "$F"
   sudo -u <service-user> -H vi "$F"
   ```

   ```text
   MODELHARBOR_AGENT_TOKEN=<token shown once on the Agents page>
   HF_TOKEN=<Hugging Face token, for gated repositories>
   OMLX_ADMIN_KEY=<engine admin key, named by key_env in agent.yml>
   ```

4. **Write `agent.yml`** in the same folder, from the macOS example in [`../agent.example.yml`](../agent.example.yml): roots `/opt/ai`, `/nas/models-flash` and `/nas/models-archive`, the two shares with `mount: true`. It holds no secret; mode 644 is fine.

5. **Mount the NAS shares** (next section).

6. **Check and write markers** (section after that).

7. **Install and start the daemon**:

   ```sh
   sudo cp com.example.modelharbor-agent.plist /Library/LaunchDaemons/
   sudo chown root:wheel /Library/LaunchDaemons/com.example.modelharbor-agent.plist
   sudo chmod 644 /Library/LaunchDaemons/com.example.modelharbor-agent.plist
   plutil -lint /Library/LaunchDaemons/com.example.modelharbor-agent.plist
   sudo launchctl bootstrap system /Library/LaunchDaemons/com.example.modelharbor-agent.plist
   sudo launchctl kickstart -k system/com.example.modelharbor-agent    # start, or restart
   sudo launchctl print system/com.example.modelharbor-agent           # state, last exit code
   ```

   Stop and remove: `sudo launchctl bootout system/com.example.modelharbor-agent`. A stop sends SIGTERM; the agent releases its job between chunks, and launchd sends SIGKILL after `ExitTimeOut` (60 s).

8. **Logs**: `/Library/Logs/ModelHarbor/agent.log` (`tail -f`). The agent logs to standard error; the plist sends standard output and standard error to this one file. It is not rotated by the agent; add an entry under `/etc/newsyslog.d/` if it grows.

## NAS shares

The model shares are NFS, which needs no password on the Mac (see `docs/host-agent.md`, "Network shares are mounted by the administrator, not by the agent"). SMB with a user and password is postponed. The agent never mounts a share: the administrator mounts each one for the whole system, and its mount point is the tier's root in `agent.yml`.

A volume mounted in a desktop login (Finder, under `/Volumes/...`) belongs to that login: a LaunchDaemon does not see it, and it goes away at logout. Mount the shares under `/nas` instead: `/nas/models-flash` and `/nas/models-archive`. The root volume is read-only, so `/nas` is made by an `/etc/synthetic.conf` entry, and an `autofs` map mounts each share below it on first access.

1. `/etc/synthetic.conf` (a tab between the two fields; restart once so `/nas` exists):

   ```text
   nas	System/Volumes/Data/nas
   ```

2. `/etc/auto_master`, add a line:

   ```text
   /System/Volumes/Data/nas    auto_nas    -nosuid,nodev
   ```

3. `/etc/auto_nas` (root:wheel, mode 644; it holds no secret). One line per share, with the export path the NAS lists (`showmount -e nas.example.lan`):

   ```text
   models-flash      -fstype=nfs,rw,soft,resvport,vers=3,nobrowse    nas.example.lan:/volume1/models-flash
   models-archive    -fstype=nfs,rw,soft,resvport,vers=3,nobrowse    nas.example.lan:/volume1/models-archive
   ```

4. `sudo automount -cv`, then `ls /nas/models-flash` to trigger the mount.

- **Access is decided on the NAS.** NFS with system authentication sends the account's user ID, and the NAS decides by that ID and the export's squash setting. Export the shares to the host's address only, and give the service account the user ID the NAS gives write access. Then only that account on the host can write the shares; the `check` below is the test.
- `resvport` is needed when the NAS accepts only reserved ports, which is why the mount is made by root. Another NAS may need another NFS version than `vers=3`.
- `soft` makes calls fail in the end when the NAS is gone, which can take minutes; how long has not been measured on macOS. The agent shows the tier as not reached after about a minute, while a job there can still show as running. Once the call fails, a copy whose files are still being staged goes back to the queue and runs again when the tier is reached.

## Check and write markers

Run as the service account, with the daemon's environment, so the test sees exactly what the daemon will:

```sh
sudo -u <service-user> -H env \
  MODELHARBOR_AGENT_CONFIG="/Library/Application Support/ModelHarbor/agent.yml" \
  MODELHARBOR_AGENT_TOKEN_FILE="/Library/Application Support/ModelHarbor/agent.env" \
  /Users/<service-user>/.local/bin/modelharbor-agent check
```

`check` prints where the token came from (and whether `agent.env` is too open), whether the service answers, and one block per tier: root, folder, model folder, mount, state, free space, read, read-only and write (output: `docs/host-agent.md`, step 5). On every reached tier that is not read-only it creates and deletes the probe `.modelharbor-probe-<agent name>` in the model folder; it changes nothing else. Exit code 0 means the checks passed in this shell. Exit code 1 means a check failed. Verify [daemon access](#full-disk-access) separately.

For each tier whose state is `no marker`, write its marker (dry run first, then `--execute`), then run `check` again:

```sh
sudo -u <service-user> -H env MODELHARBOR_AGENT_CONFIG=... MODELHARBOR_AGENT_TOKEN_FILE=... \
  /Users/<service-user>/.local/bin/modelharbor-agent init-tier mac-ssd
# same command with --execute when the dry run says what you expect
```

## Upgrading

Upgrade the service and the agent together ([../README.md](../README.md), "Upgrading"):

```sh
sudo -u <service-user> -H /opt/homebrew/bin/uv tool upgrade modelharbor
sudo launchctl kickstart -k system/com.example.modelharbor-agent
```

After the restart, follow the [Full Disk Access checks](#full-disk-access) for each network or external tier. A successful SSH check alone cannot confirm daemon access.

From an agent before protocol 5, change each tier in `agent.yml` to its root first (`/opt/ai`, not `/opt/ai/models`), then run `check`.

## Full Disk Access

**Needed for every tier on a network share or an external drive.** macOS refuses a LaunchDaemon access to network volumes and removable volumes until a grant is made: the agent starts, reaches the service, and reports each such tier not reached ("Operation not permitted"), while `check` run through `sudo` from a terminal passes, because the terminal's own grant covers it. An engine daemon that reads a share needs its own grant. No grant is needed for a tier in a system folder such as `/opt/ai`.

1. Resolve the interpreter that runs the installed agent under the service account.

   ```sh
   readlink -f "$(sudo -u <service-user> -H /opt/homebrew/bin/uv tool dir)/modelharbor/bin/python"
   ```

2. At the Mac console, open System Settings → Privacy & Security → Full Disk Access. Add or enable the resolved Python executable. Selecting the `modelharbor-agent` script does not grant access to the interpreter. A managed privacy profile is another option.
3. After changing the grant, restart the daemon with `sudo launchctl kickstart -k system/com.example.modelharbor-agent`.
4. On the Agents page, wait for a fresh report from the restarted daemon. Check that each expected tier is reached and readable, and that the write probe passes on writable tiers. If the daemon reports `Operation not permitted`, resolve the interpreter again and check its grant at the console.

**Repeat the verification after upgrades and reinstalls.** In [issue 182](https://github.com/cmacnichol/ModelHarbor/issues/182), an initial upgrade passed. On retest, the agent write probe passed on both shares with the granted interpreter, while a byte-identical Python 3.15.3 installed at a different path was denied.

Other protected locations include another account’s home, `~/Desktop`, `~/Documents` and `~/Downloads`. Prefer a system folder for local tiers.

## A tier on an external drive

macOS mounts an external volume when someone logs in at the console, not at boot. On a host that restarts with nobody logged in, the tier stays not reached ("the root /Volumes/<name> is not there") until the volume is mounted; no copy is marked missing meanwhile. To have it at boot the administrator mounts it for the whole system, for example with an `/etc/fstab` entry by volume UUID (`sudo vifs`); that entry has not been run here.

## What has been run on a real Mac

- **Run** (issue 94, commit `9b3192c`, before protocol 5, with a scratch configuration and an existing service account): this daemon installed from the template; `check` and `init-tier` as the service account; `bootstrap` and `kickstart`; launchd starting it again after a kill; `bootout` leaving no process; and the daemon running after a restart with nobody logged in. All output was in the standard error file, which is why both streams now go to one file.
- **Run** on the inference host (2026-12-13): the NFS mounts at `/nas/models-flash` and `/nas/models-archive` (`vers=3`, `resvport`) both mount, and an account with the NAS account's user ID could read and write both (an access check only, under the earlier two-account setup).
- **Run** on the inference host (issue 94, second run, commit `1f58af4`, 2026-12-14, scratch tiers, one service account with the NAS user ID): this template with one log file, installed as written; `check` with its write probe and `init-tier` as the service account; the daemon refused both NFS shares until Full Disk Access was granted to its Python (issue 182), and reading and writing them afterwards; copy jobs to and from a share and scans, run by the daemon and verified; after a restart with nobody logged in, both shares read and written 21 seconds after boot with no login; a share unmounted mid-run (not reached within a minute, reached again after, no copy marked missing); a tier on an external drive, which was not mounted after the restart until `diskutil mount`.
- [Retest on `8c20e5f`](https://github.com/cmacnichol/ModelHarbor/issues/94#issuecomment-7794678213). After upgrading on the granted interpreter, the daemon reported both shares readable and writable about 17 seconds after unattended boot. The same agent process resumed heartbeats after sleep and wake. Stopping an isolated NFS server during a copy coincided with a kernel panic. Follow the [platform warning](../../../docs/plan.md#phases).
- **Not run**: a network change or a restart of the deployment NAS; a read-only NFS export; an `/etc/fstab` entry for an external drive. The earlier run saw stale tier state when packets were dropped (#117). The fix still needs that specific test on macOS.
