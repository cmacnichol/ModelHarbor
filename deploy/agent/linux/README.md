# Host agent on Linux (systemd)

Runs `modelharbor-agent run --execute` at boot as the service account and restarts it on failure. Design: [docs/host-agent.md](../../../docs/host-agent.md), step 13. Common steps for every OS: [../README.md](../README.md).

Placeholders: `<service-user>` and `<service-group>` are the service account; `nas.example.lan` is the NAS; `<nas-user>` is the NAS account.

## Install

1. **Service account**, if there is none yet:

   ```sh
   sudo useradd --system --create-home --shell /usr/sbin/nologin <service-user>
   ```

   It must be able to read and write every tier path in `agent.yml`; ModelHarbor sets no permissions.

2. **Install the command** as the service account (it lands in `~/.local/bin` of that account):

   ```sh
   sudo -u <service-user> -H uv tool install <path-to-checkout>/backend
   # or: ... uv tool install "git+https://github.com/<owner>/ModelHarbor#subdirectory=backend"
   ```

   If the home is not `/home/<service-user>`, change `ExecStart=` in the unit. Upgrade later with `sudo -u <service-user> -H uv tool upgrade modelharbor` and `sudo systemctl restart modelharbor-agent`.

3. **Write `agent.env`**, owned by the service account, mode 600. Create it empty first, then fill it in with an editor, so the token is never on a command line:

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

4. **Write `/etc/modelharbor/agent.yml`** from the Linux example in [`../agent.example.yml`](../agent.example.yml).

5. **Mount the NAS shares** (next section).

6. **Check and write markers** (section after that).

7. **Install and start the unit**:

   ```sh
   sudo cp modelharbor-agent.service /etc/systemd/system/
   sudo systemd-analyze verify /etc/systemd/system/modelharbor-agent.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now modelharbor-agent
   systemctl status modelharbor-agent
   journalctl -u modelharbor-agent -f          # logs
   ```

   `sudo systemctl stop modelharbor-agent` sends SIGTERM; the agent releases its job between chunks, and systemd sends SIGKILL after `TimeoutStopSec` (60 s).

## NAS shares (`/etc/fstab`, CIFS)

Mount each tier's own folder, so the tier path in `agent.yml` is itself the mount point (`mount: true` checks it), and list each mount point in the unit's `RequiresMountsFor=`.

Credentials file, root only (`sudo install -m 600 /dev/null /etc/modelharbor/nas.cred`, then edit):

```text
username=<nas-user>
password=<nas-password>
```

`/etc/fstab` (needs `cifs-utils`):

```text
//nas.example.lan/models-flash/models    /mnt/models-flash    cifs  credentials=/etc/modelharbor/nas.cred,uid=<service-user>,gid=<service-group>,file_mode=0640,dir_mode=0750,vers=3.1.1,_netdev,nofail  0  0
//nas.example.lan/models-archive/models/retired  /mnt/models-archive  cifs  credentials=/etc/modelharbor/nas.cred,uid=<service-user>,gid=<service-group>,file_mode=0640,dir_mode=0750,vers=3.1.1,_netdev,nofail  0  0
```

```sh
sudo mkdir -p /mnt/models-flash /mnt/models-archive
sudo systemctl daemon-reload && sudo mount -a
findmnt /mnt/models-flash
```

`uid`/`gid` make the files appear owned by the service account, which is what lets it write. `nofail` lets the host boot without the NAS; the agent unit then does not start (its `RequiresMountsFor=` fails) until the share is mounted and the unit is started again. systemd mount units work as well as fstab.

## Check and write markers

Run as the service account, with the unit's environment:

```sh
sudo -u <service-user> -H env \
  MODELHARBOR_AGENT_CONFIG=/etc/modelharbor/agent.yml \
  MODELHARBOR_AGENT_TOKEN_FILE=/etc/modelharbor/agent.env \
  /home/<service-user>/.local/bin/modelharbor-agent check
```

`check` changes nothing. It reports each tier as present or not and reached or not, free space, where the token came from and whether `agent.env` is too open, and whether the service answers.

Write the marker of each tier that is present but not yet reached, dry-run first:

```sh
sudo -u <service-user> -H env MODELHARBOR_AGENT_TOKEN_FILE=/etc/modelharbor/agent.env \
  /home/<service-user>/.local/bin/modelharbor-agent init-tier nas-flash
# then the same with --execute
```
