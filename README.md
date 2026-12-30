# ModelHarbor

Browse, catalog and tier local LLMs for a self-hosted inference server.

- **Discover**: an LM Studio–style browser over Hugging Face: search, model cards, quantization variants with size and a fits-in-memory hint.
- **Catalog**: every artifact (exact repo, commit, format, quantization, checksums) and every copy across local SSD, NAS flash and NAS archive.
- **Tiering**: pinned / cached / nas-only / archived policies, triggers and guards; the policy engine proposes promotions and demotions for review.
- **Assistant**: LLM calls through an OpenAI-compatible gateway to summarize cards, recommend variants, parse plain-language searches and explain proposals.

See the [project plan](docs/plan.md) for implementation status and outstanding checks.

## Quick start

Requires Python 3.12+ with [uv](https://docs.astral.sh/uv/) and Node.js 20+. The commands work as written in PowerShell and in bash.

```sh
cp config/harbor.example.yml config/harbor.yml   # then edit hosts, paths and gateway URL
cd backend
uv sync
uv run modelharbor
```

```sh
cd frontend
npm ci
npm run dev
```

`npm ci` installs exactly what `package-lock.json` says and never rewrites it. Run `npm install` only to change dependencies, and then with npm 10 (the npm of Node.js 22 LTS, which CI uses): npm 11 writes `libc` fields for the packages it resolves, and npm 10 removes them again.

Open http://localhost:5173. The API listens on http://localhost:8765 (`/docs` for OpenAPI).

Optional environment: `HF_TOKEN` (gated repos), `MODELHARBOR_ADMIN_TOKEN` (when set, every API call that changes something needs it, and the UI asks for it once; [plan](docs/plan.md), "Known gaps", "Access control"), `MODELHARBOR_LLM_API_KEY` (LLM gateway), `MODELHARBOR_MODELKNOTS_TOKEN` (reading measured speeds from [ModelKnots](https://github.com/cmacnichol/ModelKnots)), `MODELHARBOR_CONFIG` (config path), `MODELHARBOR_HOME` (the folder holding `config/harbor.yml` and the SQLite database under `data/`), `MODELHARBOR_DATABASE_URL` (a database URL that overrides `database_url`), `PGPASSWORD` (the PostgreSQL password), `MODELHARBOR_HOST` and `MODELHARBOR_PORT` (listen address and port, also `--host` and `--port`), `MODELHARBOR_LOG_LEVEL` (`debug`, `info`, `warning`, `error` or `critical`; the level of ModelHarbor's own log lines on stderr, default `info`, also `--log-level`; uvicorn's lines keep their own level). Every variable the package reads: [docs/reference/environment.md](docs/reference/environment.md); the `harbor.yml` keys: [docs/reference/config.md](docs/reference/config.md).

### Security

The service listens on `127.0.0.1` by default. It refuses to start on any other address unless `MODELHARBOR_ADMIN_TOKEN` is set (the UI then asks for it), [sign-in](#sign-in) is configured, or `MODELHARBOR_BEHIND_SSO_PROXY=true` says a reverse proxy with single sign-on is the only way to reach it; with the proxy setting and no token every route is open to whoever reaches the port.

A browser reaches the service on behalf of every page you open, so two more checks apply, with or without a token. Both answer `403` and name the setting:

- **Host names.** The service answers only to names it knows: `localhost`, the loopback addresses, and those in `allowed_hosts` in `harbor.yml` (or `MODELHARBOR_ALLOWED_HOSTS`, comma-separated). List every name and address that browsers, host agents, other clients and the reverse proxy use for it, without scheme or port. While the list is empty, a service that listens on the network, or has `MODELHARBOR_BEHIND_SSO_PROXY=true`, answers to every name and warns at each start. A service on `127.0.0.1` behind a reverse proxy on the same machine needs the list (or the proxy setting).
- **Other pages.** A browser may change something only from ModelHarbor's own page. A reverse proxy should pass on the original `Host`, port included. When it does not and the UI is opened over plain http, put the UI's address in `allowed_origins` (or `MODELHARBOR_ALLOWED_ORIGINS`), for example `http://harbor.example.lan:8080`. Programs that send no `Origin`, such as host agents, the MCP server and `curl`, are not affected.

#### Sign-in

With an OpenID Connect provider, such as Authentik or Keycloak, people sign in instead of typing the admin token. A signed-in browser may change things for 8 hours by default; everybody else can look. Programs keep using the admin token. Why it works this way: [ADR 0008](docs/adr/0008-the-service-signs-people-in.md).

1. At the provider, create a confidential client with the redirect address `https://<your address>/api/auth/callback`. It must sign its tokens with a key pair (in Authentik: choose a **Signing Key**).
2. Put the people who may change things in one group, and make sure the provider sends the `groups` claim.
3. Fill in `oidc` in `harbor.yml` ([template](config/harbor.example.yml), [every key](docs/reference/config.md#oidc)) and set `MODELHARBOR_OIDC_CLIENT_SECRET` in the environment.
4. Restart the service. **Sign in** is at the end of the navigation.

The service itself must reach the provider's address, not only the browser. When a sign-in fails, the service's log says why.

To report a security problem, see [SECURITY.md](SECURITY.md).

### Installed package

`uv build --wheel` in `backend/` puts the built UI into the wheel when `npm run build` has run in `frontend/` first (a build hook, `backend/hatch_build.py`; built files are never committed). Installed with `uv tool install <wheel>` or `pip install <wheel>`, `modelharbor` serves the UI and reads `MODELHARBOR_CONFIG`, else `<home>/config/harbor.yml`, where home is `MODELHARBOR_HOME` or `~/.modelharbor`; with no config file it starts with the defaults and you add tiers on the Tiers page. Its first log line names the locations it checked and the file it read, or says it uses the defaults. `modelharbor --version` says which version and commit it was built from ([architecture](docs/architecture.md#version-and-commit)). A relative SQLite path lands under the same home folder. In a checkout, home is the repository root.

### Browser checks

`backend/tests/browser_*.py` open the built UI in a headless Chromium and reach no outside service. `uv run pytest` leaves them out; CI runs every file with that name. Build the UI first:

```powershell
cd frontend; npm ci; npm run build
cd backend; uv run --group browser playwright install --only-shell chromium   # once per Playwright version
cd backend; uv run --group browser pytest -q -o "python_files=browser_*.py"   # or the path of one file
```

On Linux the browser also needs system libraries, which the second line does not install. On Debian and Ubuntu, run these in its place; both install system packages and ask for `sudo`. A bare server has no `libatomic1`, and without it Playwright does not start at all:

```sh
sudo apt-get install -y libatomic1
cd backend; uv run --group browser playwright install --with-deps --only-shell chromium
```

`BROWSER_CHANNEL=msedge` in the environment uses an installed Edge, and then the second line is not needed.

## Install and configure an agent

**On the service machine**, the local agent runs inside ModelHarbor. Set a tier root under `local_roots` in `config/harbor.yml`, restart the service, then open **Tiers → Edit → File work by → Local agent** and save. See [local setup and troubleshooting](docs/host-agent.md#configure-the-local-agent) for path examples and fallback behavior.

**On a separate machine**, install a host agent under the account that will access the storage.

1. Under **Agents → Add agent**, register a name. Save the token shown once in a private `agent.env` as `MODELHARBOR_AGENT_TOKEN`. Copy the starter configuration to `agent.yml`.
2. From a matching checkout run `uv tool install ./backend` as that account. Set `MODELHARBOR_AGENT_CONFIG` and `MODELHARBOR_AGENT_TOKEN_FILE` to the absolute paths of the two files. Use a reachable HTTPS service URL or a private tunnel. The service listens on loopback by default.
3. Map each tier by its exact name. For a tier whose folder is `models`, the following configuration opens `/srv/inference/models`.

   ```yaml
   name: inference
   service: https://harbor.example.lan
   tiers:
     serving: /srv/inference
   ```

4. Run `modelharbor-agent check`. If the marker is missing, verify the path and mount, then run `modelharbor-agent init-tier serving --execute` once on the writable host. Run `check` again and confirm the write probe passes. Stop on a mismatched marker.
5. Run `modelharbor-agent run` for a dry run. Confirm the agent is active on **Agents**, stop the dry run, then install the service with `run --execute` for approved jobs. In **Tiers → Edit**, select the agent under **File work by**. Verify reported access before requesting a transfer.

Use the [macOS](deploy/agent/macos/README.md), [Windows](deploy/agent/windows/README.md) or [Linux](deploy/agent/linux/README.md) instructions for account permissions, mounts, file locations and unattended startup.

### Mac: keep models out of Time Machine snapshots

Model files are large and change often. On a Mac that uses Time Machine, keep them on an APFS volume of their own and exclude that volume from Time Machine.

- **Why:** Time Machine takes local snapshots of the volumes it backs up, and they can hold model files for up to 24 hours after you remove or demote them. The disk then stays fuller than ModelHarbor's totals suggest, and copies that need the room have to wait.
- **A folder exclusion is not enough.** It keeps the folder out of the backup, but the files are still captured in the volume's snapshots.
- **Engine caches** that write to disk fill snapshots in the same way, so consider putting them on that volume too.

To see whether snapshots exist:

```sh
tmutil listlocalsnapshots /System/Volumes/Data
```

## Integration with Berth

[Berth](https://github.com/cmacnichol/Berth) is a front door for the inference engines on one host: it receives model requests, has ModelHarbor make the model's files ready, loads it and forwards the request. The host agent on that machine is what connects the two, over loopback. To set it up: [Integration with Berth](docs/guides/berth.md).

## Run with Docker

One image runs the service (`modelharbor`, the default command) and carries the host agent (`modelharbor-agent`). It runs standalone on SQLite with one volume, or against PostgreSQL (the `postgres` extra is installed) with `MODELHARBOR_DATABASE_URL` and `PGPASSWORD` in the environment.

### Install a release

Each release is published as the image `ghcr.io/cmacnichol/modelharbor:<version>`, with the version of its tag without the `v` (`1.0.0rc5`). There is no `latest`: a new version changes the database when it starts, so [back it up](docs/guides/backup.md) before an upgrade.

```sh
docker pull ghcr.io/cmacnichol/modelharbor:<version>
```

Run it as below, with that name in place of `modelharbor` and without the `docker build` line, which is only for building from a checkout.

```sh
docker build --build-arg COMMIT="$(git rev-parse HEAD)" -t modelharbor .
# The admin token comes from your environment or an env file you keep out of Git.
docker run -d --name modelharbor -p 127.0.0.1:8765:8765 \
  -e MODELHARBOR_ADMIN_TOKEN \
  -v modelharbor-data:/var/lib/modelharbor \
  -v /path/to/models:/tiers/flash \
  modelharbor
```

- The container listens on all interfaces, so it starts only with `MODELHARBOR_ADMIN_TOKEN`, [sign-in](#sign-in) or `MODELHARBOR_BEHIND_SSO_PROXY=true`. Set `MODELHARBOR_ALLOWED_HOSTS` when it is reached by a name or address of the machine ([Security](#security)). Pass secrets with `-e NAME` from your environment or `--env-file`, never as build arguments.
- `/var/lib/modelharbor` holds `config/harbor.yml` (optional) and the SQLite database (`data/modelharbor.db`). Mount each local tier root under `/tiers`, enter its container path in `local_roots` and select **Local agent** under **File work by** on the Tiers page.
- It runs as user `10001:10001`. To match the owner of mounted folders, run it as another user with `--user <uid>:<gid>` (compose and Swarm: `user:`); the data and tier mount points are writable by any user id, and a bind-mounted folder must be writable by the one you choose.
- `docker run --rm modelharbor modelharbor-agent --help` runs the host agent instead. The health check calls `GET /api/live`, which does not depend on the database ([architecture](docs/architecture.md#deployment)).

The database is SQLite by default. To use PostgreSQL instead, install the `postgres` extra (`uv sync --extra postgres`, or `uv tool install "modelharbor[postgres]"`) and set `database_url` to `postgresql://<user>@<host>:5432/<database>`; the password comes only from the environment, never the config file ([ADR 0002](docs/adr/0002-sqlite-default-postgres-in-the-homelab.md)). [Back up, restore, and move to PostgreSQL](docs/guides/backup.md) has the backup commands for both, and copies an existing SQLite database to PostgreSQL. To run the tests against PostgreSQL, set `MODELHARBOR_TEST_DATABASE_URL` to a database whose name contains `test`: each test gets its own schema there, dropped when it ends. With `-n`, each worker makes and keeps a database of its own beside it (`<name>_gw0` and so on), so the user must be allowed to create databases.

## Documentation

| Doc | Contents |
|---|---|
| [docs/guides/](docs/guides/README.md) | How to use it: each page, supported engines, llama-swap, backup and restore |
| [docs/reference/](docs/reference/README.md) | Generated from the code: configuration keys, environment variables, HTTP API, MCP tools, command line |
| [CONTEXT.md](CONTEXT.md) | Vocabulary |
| [docs/plan.md](docs/plan.md) | Decisions, phases, open questions |
| [docs/architecture.md](docs/architecture.md) | Components and data flow |
| [docs/model-browser.md](docs/model-browser.md) | Discover screen spec |
| [docs/tiering.md](docs/tiering.md) | Policies, triggers, guards |
| [CHANGELOG.md](CHANGELOG.md) | What each release contains |
| [docs/releasing.md](docs/releasing.md) | Release checklist, and which agents work with which service |
| [SECURITY.md](SECURITY.md) | How to report a security problem |

## Licence

[MIT](LICENSE)
