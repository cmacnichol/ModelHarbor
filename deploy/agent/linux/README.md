# Host agent on Linux (systemd)

> [Linux acceptance](https://github.com/cmacnichol/ModelHarbor/issues/95) covers the systemd service and a tool upgrade on Ubuntu 24.04.5. Check the issue for individual results and open steps.

Runs `modelharbor-agent run --execute` at boot as the service account and restarts it on failure. Design: [docs/host-agent.md](../../../docs/host-agent.md), step 13. Common steps for every OS: [../README.md](../README.md).

Placeholders: `<service-user>` is the service account and `<service-group>` its own group (`useradd --system` normally makes one of the same name); `nas.example.lan` is the NAS; `192.0.2.30` is this host's address.

## Roots, not model folders

Each tier's value in `agent.yml` is the tier's **root** on this machine: a local folder, or the mount point of a share. The service adds the tier's folder (`models` by default, shown on the Tiers page), so the **model folder** is, for example, `/mnt/models-flash/models`. The agent writes only below the model folder: the tier marker, the write probe, download staging and the library folders. The root need only exist; the model folder is what the service account must be able to write. When the model folder is not there yet, `init-tier --execute` makes it, which needs write access to the root; without it, `init-tier` refuses and names the folder and the reason. Then make the model folder yourself and give it to the service account.

## One account

One service account runs the agent (and the engines, if this host has any) and owns the local tier folders, so what the agent writes the engines can read, and no shared group is needed. For engines under another account, see "Engines under another account" below.

## Install

1. **Service account**, if there is none yet:

   ```sh
   sudo useradd --system --create-home --shell /usr/sbin/nologin <service-user>
   ```

   For NFS, its numeric user ID must be the one the NAS gives write access to (see "NAS shares"): add `--uid <uid>` here if needed.

2. **Install the command** as the service account. The account needs read access to the checkout. Use the absolute path to `uv` throughout this guide (shown as `/usr/local/bin/uv`) because sudo may omit it from PATH. Commands land in the account’s `~/.local/bin`.

   ```sh
   sudo -u <service-user> -H /usr/local/bin/uv tool install <path-to-checkout>/backend
   # or: ... /usr/local/bin/uv tool install "git+https://github.com/<owner>/ModelHarbor#subdirectory=backend"
   sudo -u <service-user> -H /home/<service-user>/.local/bin/modelharbor-agent --help
   ```

   The command lives in the service account's own home, so that account can change its own executable. That is accepted: the same account already holds the agent token and writes the models. If the home is not `/home/<service-user>`, change `ExecStart=` in the unit and the paths below.

3. **Local tier folder**, if this host has a local tier. A system folder outside every home, for example root `/opt/ai` with the models in `/opt/ai/models`:

   ```sh
   sudo install -d -m 755 /opt/ai
   sudo install -d -m 755 -o <service-user> -g <service-group> /opt/ai/models
   ```

4. **Mount the NAS shares** (next section), and test access as the service account.

5. **Write `agent.env`**, owned by the service account, mode 600. Create it empty first, then fill it in with an editor, so the token is never on a command line:

   ```sh
   sudo install -d -m 755 /etc/modelharbor
   sudo install -m 600 -o <service-user> -g <service-group> /dev/null /etc/modelharbor/agent.env
   sudo -u <service-user> -H "${EDITOR:-vi}" /etc/modelharbor/agent.env
   ```

   ```text
   MODELHARBOR_AGENT_TOKEN=<token shown once on the Agents page>
   HF_TOKEN=<Hugging Face token, for gated repositories>
   ```

   (`sudoedit` would leave the file owned by root; the agent then cannot read it.)

6. **Write `/etc/modelharbor/agent.yml`** from the Linux example in [`../agent.example.yml`](../agent.example.yml): each tier's root, with `mount: true` for a share.

7. **Check, then write markers** (section "Check").

8. **Install and start the unit.** Edit [`modelharbor-agent.service`](modelharbor-agent.service) first: the account, the group and `RequiresMountsFor=` (the share roots).

   ```sh
   sudo cp modelharbor-agent.service /etc/systemd/system/
   sudo systemd-analyze verify /etc/systemd/system/modelharbor-agent.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now modelharbor-agent
   systemctl status modelharbor-agent
   journalctl -u modelharbor-agent -f          # logs
   ```

   `sudo systemctl stop modelharbor-agent` sends SIGTERM; the agent releases its job between chunks, and systemd sends SIGKILL after `TimeoutStopSec` (60 s).

## NAS shares (NFS, mounted by the administrator)

The agent never mounts a share ([docs/host-agent.md](../../../docs/host-agent.md), "Network shares are mounted by the administrator, not by the agent"). The administrator mounts each share for the whole system under `/mnt/<share>`, and that mount point is the tier's root.

The model shares are NFS with system authentication: no password on the host. SMB/CIFS with a user and password is postponed for every host: it puts a NAS password on the host, and on macOS a root mount could neither use the credential nor give the mount to the service account ([docs/host-agent.md](../../../docs/host-agent.md), "Postponed: SMB with a user and password").

1. Install the NFS client (`nfs-common` on Debian and Ubuntu, `nfs-utils` on Fedora and RHEL) and list the exports: `showmount -e nas.example.lan`.

2. On the NAS: export each share to this host's address only (`192.0.2.30`), and give the service account's user ID write access. NFS sends the account's numeric user ID, and the NAS decides by that ID and the export's squash setting.

3. `/etc/fstab`, one line per share, with the export path the NAS lists:

   ```text
   nas.example.lan:/volume1/models-flash    /mnt/models-flash    nfs  rw,soft,vers=3,_netdev,nofail  0  0
   nas.example.lan:/volume1/models-archive  /mnt/models-archive  nfs  rw,soft,vers=3,_netdev,nofail  0  0
   ```

   ```sh
   sudo mkdir -p /mnt/models-flash /mnt/models-archive
   sudo systemctl daemon-reload && sudo mount -a
   findmnt /mnt/models-flash
   ```

   - `soft` makes calls fail in the end when the NAS is gone, but not soon. With these lines on Ubuntu 24.04, a copy reading the share failed after 9 minutes. One writing it can hang for as long as the share is away: Linux reports the lost data only when the file is finished, so in the test it hung for the whole outage of 30 minutes and failed once the share was back. The agent shows the tier as not reached after about a minute, while the copy still shows as running. Once the call fails, a copy whose files are still being staged goes back to the queue and runs again when the tier is reached. A shorter `timeo` ends the wait of a read sooner but makes write errors more likely on a slow NAS; it has not been tested on a real one. `vers=3` is what passed on macOS; use what the NAS offers.
   - `nofail` lets the host boot without the NAS. The unit's `RequiresMountsFor=` then fails, so the agent does not start; once the share is back, `sudo systemctl start modelharbor-agent`. A mount the administrator stops while the unit runs stops the agent too.
   - `x-systemd.automount` is not used: the automount point counts as a mount point before the share is mounted, which weakens the `mount: true` check. systemd mount units instead of fstab lines are fine.

4. **Model folder.** Make `models` on each share, owned on the NAS by the service account's user ID, or let `init-tier --execute` make it on a tier with no copies (that needs write access to the share root).

5. **Test access as the service account**, not as root (a NAS can refuse an account whose user ID it does not know while root's tests pass):

   ```sh
   sudo -u <service-user> test -w /mnt/models-flash/models && echo writable
   ```

In `agent.yml` the roots are `/mnt/models-flash` and `/mnt/models-archive`, each with `mount: true`. With `mount: true`, a root that is not a mount point is reported as not there ("the root /mnt/models-flash is not a mount point: the share is not mounted there"), never as an empty tier.

## Check

The test of a correct install is `check` run as the service account, with the unit's environment, exiting 0. The account has no login shell, so run it through `sudo -u` (or `runuser -u <service-user> --` as root):

```sh
sudo -u <service-user> -H env \
  MODELHARBOR_AGENT_CONFIG=/etc/modelharbor/agent.yml \
  MODELHARBOR_AGENT_TOKEN_FILE=/etc/modelharbor/agent.env \
  /home/<service-user>/.local/bin/modelharbor-agent check; echo "exit $?"
```

`check` prints the config, the token's source, whether the service answers, then one block per tier: root, folder, model folder, mount, state, free, read, read-only and write ([docs/host-agent.md](../../../docs/host-agent.md), step 5, has the exact output). It **writes**: on each reached tier that is not read-only it creates and deletes one file, `.modelharbor-probe-<agent name>`, in the model folder. It exits 1 on any failure (a tier not reached, a failed read or write, no answer from the service, a token file that is too open).

For each tier whose state is `no marker`, write its marker, dry run first:

```sh
sudo -u <service-user> -H env \
  MODELHARBOR_AGENT_CONFIG=/etc/modelharbor/agent.yml \
  MODELHARBOR_AGENT_TOKEN_FILE=/etc/modelharbor/agent.env \
  /home/<service-user>/.local/bin/modelharbor-agent init-tier nas-flash
# then the same with --execute, and run check again until it exits 0
```

`init-tier` refuses to write a second marker for a tier whose marker the service already has (a wrong root, an unmounted share, or other storage, which needs its own tier); `--replace` writes it anyway, for storage that was replaced.

## Engines under another account

Only if an engine runs under another account than the agent: that account must read what the agent writes. Then give both accounts a shared group, make the model folders that group's with the setgid bit (`chmod g+s`), uncomment `UMask=0002` in the unit, and install the command for the engine account too if it runs `modelharbor-agent ready`. Not needed with one account.

## Upgrading

The service refuses agents below protocol 5, so upgrade the service and its agents together. When upgrading from a checkout, update that checkout first.

```sh
sudo -u <service-user> -H /usr/local/bin/uv tool upgrade modelharbor
```

In the Linux test, uv 0.13.15 printed “Nothing to upgrade” even though `modelharbor-agent ready --help` gained `--hold`. After restart, the agents API reported protocol 5. The browser display was not checked in this run. Verify the installed command and check the protocol on the Agents page after restarting.

Then change each tier's value in `agent.yml` to its root (drop the trailing `/models`; until then the agent reports the tier not there and says why), mount each share's root rather than its `models` folder at `/mnt/<share>`, set `RequiresMountsFor=` to those roots, and `sudo systemctl daemon-reload && sudo systemctl restart modelharbor-agent`. Run `check` again.
