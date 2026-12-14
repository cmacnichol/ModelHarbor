# Host agent on macOS (LaunchDaemon)

Runs `modelharbor-agent run --execute` at boot as the service account, with nobody logged in, and starts it again when it exits. Design: [docs/host-agent.md](../../../docs/host-agent.md), step 8. Common steps for every OS: [../README.md](../README.md).

Placeholders: `<service-user>` is the one service account (it runs the engines and the agent); `nas.example.lan` is the NAS; `com.example.modelharbor-agent` is the daemon label.

## Where the real plist lives

[`com.example.modelharbor-agent.plist`](com.example.modelharbor-agent.plist) is a template. The real plist for the inference host is kept in the provisioning repo and written from this template. It holds no secret, so it can be kept in a repository: it sets only `MODELHARBOR_AGENT_CONFIG` and `MODELHARBOR_AGENT_TOKEN_FILE`. The tokens live in `agent.env` on the host, which is never in any repository.

## Install

1. **Install the command** as the service account (it lands in that account's `~/.local/bin`):

   ```sh
   sudo -u <service-user> -H /opt/homebrew/bin/uv tool install <path-to-checkout>/backend
   # or: ... uv tool install "git+https://github.com/<owner>/ModelHarbor#subdirectory=backend"
   sudo -u <service-user> -H /Users/<service-user>/.local/bin/modelharbor-agent --help
   ```

   Upgrade later with `sudo -u <service-user> -H uv tool upgrade modelharbor`, then restart the daemon (below).

2. **Create the folders**:

   ```sh
   sudo mkdir -p "/Library/Application Support/ModelHarbor" /Library/Logs/ModelHarbor
   sudo chown <service-user> /Library/Logs/ModelHarbor
   ```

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

4. **Write `agent.yml`** in the same folder, from the macOS example in [`../agent.example.yml`](../agent.example.yml). It holds no secret; mode 644 is fine.

5. **Mount the NAS shares for the daemon** (next section), then **check and write markers** (section after that).

6. **Install and start the daemon**:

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

7. **Logs**: `/Library/Logs/ModelHarbor/agent.log` and `agent.err.log` (`tail -f`). They are not rotated by the agent; add an entry under `/etc/newsyslog.d/` if they grow.

## NAS shares for the daemon

Current decision (see `docs/host-agent.md`, "Network shares are mounted by the administrator, not by the agent"): model shares are NFS, which needs no password on the Mac. SMB with a user and password is postponed. The agent never mounts a share; the steps below are done by the administrator. The tier's `root` in `agent.yml` is the mount point, and the model folder is that root plus the tier's folder (for example `models`).

A volume mounted in a desktop login (Finder, or `open smb://...`, under `/Volumes/...`) belongs to that login session: a LaunchDaemon does not see it, and it goes away at logout. The NAS tiers must be mounted for the system at boot, and the tier paths in `agent.yml` are those mount points, never `/Volumes/...`.

Mount the shares outside every user's home, under `/nas` (decided 2026-12-13): `/nas/models-flash` and `/nas/models-archive`. Since macOS 10.15 the root volume is read-only, so `/nas` is made by an `/etc/synthetic.conf` entry and an `autofs` map mounts each share below it on first access.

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

- **Tier roots.** In `agent.yml` the roots are `/nas/models-flash` and `/nas/models-archive`, each with `mount: true`; the tier's folder (for example `models`) is added to the root.
- **Access is decided on the NAS.** NFS with system authentication sends the user ID of the account, and the NAS decides by that ID and the export's squash setting. Export the shares to the host's address only, and give the service account's user ID write access. Check as the service account: `sudo -u <service-user> test -w /nas/models-flash`.
- `resvport` is needed when the NAS accepts only reserved ports, which is why the mount is made by root. `vers=3` with `resvport` mounted on the inference host (2026-12-13); another NAS may need another version.
- `soft` makes calls fail instead of hanging when the NAS is gone; the agent then sees the tier as not present or not reached and holds its job.
- Not run yet on the inference host: a write by the service account through the mount. A NAS can show every file as open to all and still refuse an account whose user ID it does not know, so test as the service account, not as root.

## Full Disk Access

Not needed for a tier in a system folder (for example `/opt/ai/models`) or for network mounts. If a tier is placed under a protected location (another account's home, `~/Desktop`, `~/Documents`, `~/Downloads`, removable volumes), grant Full Disk Access to the `modelharbor-agent` executable and the Python it runs (System Settings, Privacy & Security, Full Disk Access) or, better, move the tier.

## Check and write markers

Run as the service account, with the daemon's environment, so the test sees exactly what the daemon will:

```sh
sudo -u <service-user> -H env \
  MODELHARBOR_AGENT_CONFIG="/Library/Application Support/ModelHarbor/agent.yml" \
  MODELHARBOR_AGENT_TOKEN_FILE="/Library/Application Support/ModelHarbor/agent.env" \
  /Users/<service-user>/.local/bin/modelharbor-agent check
```

`check` changes nothing. It reports each tier as present or not and reached or not, free space, where the token came from and whether `agent.env` is too open, and whether the service answers.

For each tier that is present but not yet reached, write its marker (dry-run first, then `--execute`):

```sh
sudo -u <service-user> -H env MODELHARBOR_AGENT_CONFIG=... MODELHARBOR_AGENT_TOKEN_FILE=... \
  /Users/<service-user>/.local/bin/modelharbor-agent init-tier mac-ssd
# same command with --execute when the dry run says what you expect
```
