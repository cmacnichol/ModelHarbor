# Back up, restore, and move to PostgreSQL

The database is the only place that holds the registry, the lock, your notes and tags, the assignments and the record of every copy. Without it, every model has to be scanned, imported and hashed again. This guide backs it up, restores it, takes it from SQLite to PostgreSQL, and goes back to the build before an upgrade.

The commands work as written in PowerShell and in bash. They start in the service's home folder, the one that holds `config/` and `data/` ([README](../../README.md), "Installed package"; the repository root in a checkout). `python` is any Python 3.12 or later. Replace the dates, `db.example.lan` and the names with yours.

## What to back up

| What | Where |
|---|---|
| The database | SQLite: `data/modelharbor.db` under the home folder. PostgreSQL: the database `database_url` names |
| The service's configuration | `config/harbor.yml`, if you have one: a plain file to copy. It holds no password (the service refuses one there), but it names your hosts and paths |
| Each host agent's configuration | `agent.yml` on that host ([locations](../../deploy/agent/README.md#steps-on-every-os)) |

**Secrets stay out of the backup.** They live in the environment, so keep them in your secret manager: `MODELHARBOR_ADMIN_TOKEN`, `MODELHARBOR_OIDC_CLIENT_SECRET`, `MODELHARBOR_LLM_API_KEY`, `MODELHARBOR_MCP_TOKEN`, `HF_TOKEN`, `PGPASSWORD`, a `MODELHARBOR_DATABASE_URL` that holds a password, and each agent's `agent.env`. A lost agent token needs no backup: **Agents → Replace token** makes a new one.

**Not in the backup, and not needed**: download staging, the views folder, the tier markers (written again with **Write marker** or `init-tier`), caches and logs.

**The backup holds no model file.** A model can be downloaded again from its source; a [protected](../../CONTEXT.md) or local artifact cannot. Its copies are all there is, so back up those files yourself, for example from the archive tier.

### Protect the backup

Treat a backup of the database as private, and store it where only you can read or change it:

- It holds the sha256 of each agent's token, never the token. A token ModelHarbor made cannot be worked out from that; a weak one you chose yourself can be guessed.
- It holds host names, share paths, engine addresses as each `agent.yml` gives them (so also a key someone wrote into such an address), the assistant provider's address, your notes and tags, and when each model was used.
- Whoever can change a backup that you later restore can add an agent of their own, or approve the removal of your models.

## Back up SQLite

Safe while the service runs: SQLite writes a complete copy as of one moment, and the service's own writes wait the moment that takes. Do not copy the file itself while the service runs.

```sh
python -c "import sqlite3, sys; sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True).execute('VACUUM INTO ?', (sys.argv[2],))" data/modelharbor.db modelharbor-2026-12-25.db
```

It refuses to write over an existing backup. Check the new file; it prints `ok` and the number of models:

```sh
python -c "import sqlite3, sys; d = sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True); print(d.execute('PRAGMA integrity_check').fetchone()[0], d.execute('SELECT count(*) FROM artifact').fetchone()[0], 'models')" modelharbor-2026-12-25.db
```

In Docker, with the container and volume names of the [README](../../README.md#run-with-docker), make the copy inside the container and take it out:

```sh
docker exec modelharbor python -c "import sqlite3, sys; sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True).execute('VACUUM INTO ?', (sys.argv[2],))" /var/lib/modelharbor/data/modelharbor.db /tmp/backup.db
docker cp modelharbor:/tmp/backup.db modelharbor-2026-12-25.db
docker exec modelharbor rm /tmp/backup.db
```

## Back up PostgreSQL

Also safe while the service runs. Set `PGPASSWORD` in the environment first, never on the command line:

```sh
pg_dump -h db.example.lan -U modelharbor -d modelharbor -Fc -f modelharbor-2026-12-25.dump
```

`pg_dump` must be at least as new as the server. Without the client tools, use the ones in the server's image; `createdb`, `pg_restore` and `psql` below work the same way. `createdb` needs an account that may create databases, `postgres` here, with that account's password in `PGPASSWORD` for that command.

```sh
docker run --rm -e PGPASSWORD -v "${PWD}:/backup" postgres:18 pg_dump -h db.example.lan -U modelharbor -d modelharbor -Fc -f /backup/modelharbor-2026-12-25.dump
```

## Restore

A restored database says what was true at the backup, and the service acts on it at once: it makes the copies and removals its assignments call for. So first bring it back with all file work off, then compare it with the tiers, then let the agents work.

1. **Stop the service and every host agent.** Use the build that made the backup, or a newer one.
2. **Put the database in place.**
   - SQLite: move the present file aside rather than overwrite it, and `data/modelharbor.db-journal` with it if there is one: SQLite would apply it to the restored file.

     ```sh
     mv data/modelharbor.db data/modelharbor-before-restore.db
     cp modelharbor-2026-12-25.db data/modelharbor.db
     ```

   - SQLite in Docker: the same in the volume. `docker cp` leaves the file owned by root, so give it to the user the container runs as.

     ```sh
     docker stop modelharbor
     docker run --rm -v modelharbor-data:/var/lib/modelharbor modelharbor mv /var/lib/modelharbor/data/modelharbor.db /var/lib/modelharbor/data/before-restore.db
     docker cp modelharbor-2026-12-25.db modelharbor:/var/lib/modelharbor/data/modelharbor.db
     docker run --rm --user 0 -v modelharbor-data:/var/lib/modelharbor modelharbor chown 10001:10001 /var/lib/modelharbor/data/modelharbor.db
     ```

   - PostgreSQL: restore into a new, empty database as the service's user, and set `database_url` (or `MODELHARBOR_DATABASE_URL`) to it. The old database stays as it is until you drop it.

     ```sh
     createdb -h db.example.lan -U postgres -O modelharbor modelharbor_restored
     pg_restore -h db.example.lan -U modelharbor -d modelharbor_restored --no-owner --single-transaction --exit-on-error modelharbor-2026-12-25.dump
     ```

3. **Turn the local agent off on every tier**, so nothing is copied or deleted yet. The command prints the tiers that had it; note them for step 6.
   - SQLite (in Docker: `docker run --rm -v modelharbor-data:/var/lib/modelharbor modelharbor` before the command, and the path in the volume):

     ```sh
     python -c "import sqlite3, sys; d = sqlite3.connect(sys.argv[1]); print('Local agent was on for:', d.execute('SELECT name FROM tier WHERE local_agent').fetchall()); d.execute('UPDATE tier SET local_agent = 0'); d.commit()" data/modelharbor.db
     ```

   - PostgreSQL:

     ```sh
     psql -h db.example.lan -U modelharbor -d modelharbor_restored -c "SELECT name FROM tier WHERE local_agent" -c "UPDATE tier SET local_agent = false"
     ```

4. **Start the service** and open `/api/health`: `ok` is true, and `foreign_key_violations` is 0.
5. **Check** jobs, copies and agents, as below.
6. **Let the agents work again**: on the Tiers page, set **File work by** (or the fallback box) back for the tiers from step 3, and start the host agents.

### What to check after a restore

**Jobs that were open at the backup** (Transfers):

- One that was running is now failed: "interrupted: the service stopped while this job was running" for the local agent, "the agent stopped reporting" for a host agent. A copy it was making or replacing may show as `partial`. **Retry** it if you still want it; a host agent's copy or download that had placed nothing is queued again by itself first.
- Queued jobs, proposed jobs and pending move requests wait as they did then, also those you have since cancelled or dismissed. Cancel what you no longer want.

**Copies that changed since the backup.** Nothing looks for these by itself, and it matters: removing a copy from a hotter tier relies on the colder copy the catalog calls verified. For each tier, on a machine that sees it, this prints every file a verified copy should have that is missing or has another size. It only reads. Give it the service's address, the tier's name and the tier's root:

```sh
python -c "import json, os, sys, urllib.request as u; s, t, r = sys.argv[1:]; [print(a['label'], p) for a in json.load(u.urlopen(s + '/api/catalog/artifacts')) for c in a['copies'] if (c['tier'], c['state']) == (t, 'verified') for f in a['files'] for p in [os.path.join(r, c['path'], f['path'])] if not os.path.isfile(p) or os.path.getsize(p) != f['size']]" http://127.0.0.1:8765 nas-flash /mnt/models-flash
```

A file changed without a change of size is not found this way. A transfer job that copies such a file compares its sha256, fails and places nothing.

| You find | It happened since the backup | Do |
|---|---|---|
| A model's files are gone from every tier | You removed the model | **Remove model** again. Its jobs find no file and end |
| Its files are gone from a hotter tier only | That copy was removed | Assign the model to the colder tier that has it. When the removal job is done, assign it back if you want it there |
| A whole tier is empty, or most of its files are gone, and you did not remove them | Its storage was replaced or erased | **Storage replaced** on that tier's card on the Tiers page: it marks **every** copy on the tier missing and puts the models back. Then write the tier marker again ([tiering.md](../tiering.md#storage-that-was-replaced)). Where files are left, **Scan** the tier afterwards to import them |
| Its files have other sizes | An update was applied | **Check now**, then **Update** in the Library: it downloads the newer revision again and replaces the files on every tier |
| Files no copy covers | You downloaded or imported a model | **Scan** the tier in the Library and import what it finds ([tiering.md](../tiering.md#importing-models-already-on-a-tier)). Notes and tags written since are lost |
| The Library says **removing** for a model you have brought back | You downloaded or imported it again | Before any agent runs, move its folder out of the tier's folder: the files would be deleted. When the removal jobs are done, move it back, scan and import |
| A tier is missing | You added it | Add it again. Its folder holds the marker of the tier that is gone: check that it is the right folder, delete `.modelharbor-tier` there, and write a new marker ([host-agent.md](../host-agent.md#tier-marker)) |

**Agents** (Agents page). A token you replaced or revoked since the backup works again: replace or revoke it again first. The newer token of an agent whose token you replaced, and an agent added since, are not known: give each a new token in its `agent.env`. Every other agent connects with the token it has.

Assignments and the values saved on the Settings page are also those of the backup.

## From SQLite to PostgreSQL

`modelharbor-to-postgres` copies every row of every table into an empty database, sets the sequences that give new rows their ids, and compares the row counts of every table at the end. It only reads the SQLite file. When a row is refused or a count differs, it says which, keeps nothing, and the target stays empty.

1. **Start the current build on the SQLite database once**, then stop the service and the host agents. The first start brings an older database to this build's [schema version](../architecture.md#schema-version), and the command refuses any other.
2. **Install the `postgres` extra** if the service does not have it (`uv sync --extra postgres`, or `uv tool install "modelharbor[postgres]"`). The Docker image has it.
3. **Make an empty database** that the service's user owns:

   ```sh
   createdb -h db.example.lan -U postgres -O modelharbor modelharbor
   ```

4. **Point the service at it**: `MODELHARBOR_DATABASE_URL` in the environment, or `database_url` in `harbor.yml`, as `postgresql://modelharbor@db.example.lan:5432/modelharbor`, and the password in `PGPASSWORD`. Do not start the service yet: it would write its first rows there, and the command refuses a database that is not empty.
5. **Copy**, in the same environment:

   ```sh
   modelharbor-to-postgres data/modelharbor.db
   ```

   In a checkout: `uv run modelharbor-to-postgres ../data/modelharbor.db` in `backend/`. In Docker:

   ```sh
   docker run --rm -e MODELHARBOR_DATABASE_URL -e PGPASSWORD -v modelharbor-data:/var/lib/modelharbor modelharbor modelharbor-to-postgres /var/lib/modelharbor/data/modelharbor.db
   ```

   It prints one line per table with both counts, then `copied ... row(s) in ... tables`, and exits 0.
6. **Start the service** and the agents. `/api/health` now says `"dialect": "postgresql"`. Nothing changed on the tiers, so there is nothing to compare.

Keep the SQLite file as a backup. To go back, stop the service and set the old URL again; what was written to PostgreSQL meanwhile stays behind.

PostgreSQL is stricter than SQLite, so a database that has been in use for long can hold a row it refuses, such as one that refers to a missing row (the service logs those it finds at each start, and `foreign_key_violations` in `/api/health` counts them). The command names the table and the id. Correct that row in the SQLite database, after a backup, and run the command again. A table this version does not know is refused only when it has rows ([the old workload table](../architecture.md#the-old-workload-table)).

## Go back to the build before an upgrade

An upgrade changes the database when the new build first starts: it brings it to the build's [schema version](../architecture.md#schema-version), and now and then rewrites values. Nothing undoes that. An older build refuses a database with a newer schema version and says so. A build from before 2026-12-26 cannot tell: it may start on the upgraded database without a complaint and read it wrong, for example tiers with no path. So going back needs the database from before the upgrade.

If the upgrade of the database itself fails, the new build does not start, says why, and leaves the database as it was. Then no restore is needed: install the earlier build and start it.

**Before each upgrade**, back up the database as above, and keep what you run now: the wheel, the image under a tag of its own (`docker build --build-arg COMMIT="$(git rev-parse HEAD)" -t modelharbor:<commit> .`), or the commit of the checkout. `modelharbor --version` and the Agents page name the commit a build was made from ([architecture.md](../architecture.md#version-and-commit)); the version number alone does not tell two builds apart.

**To go back:**

1. Stop the service and the host agents.
2. Install the earlier build.
   - Package: `uv tool install "<folder>/modelharbor-<version>-py3-none-any.whl[postgres]"`. It replaces the installed build.
   - Checkout: `git checkout <commit>`, then `uv sync --locked` in `backend/` (with `--extra postgres` for PostgreSQL), and `npm ci` and `npm run build` in `frontend/` if this checkout serves the UI.
   - Docker: `docker rm` the stopped container, and `docker create` one from the earlier image with the options you gave `docker run`. The volume stays.
3. Restore the backup from before the upgrade: "Restore", from step 2 on. Everything written since the upgrade is lost, so do its checks as well.
4. Go back on the agents too if you upgraded them: the service and its agents are upgraded together ([deploy/agent/README.md](../../deploy/agent/README.md#upgrading)).
