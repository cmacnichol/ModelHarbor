# Release checklist

How a version of ModelHarbor is released, and which agents work with which service. Choosing the version number and pushing the tag are the owner's steps, and the tag publishes the image: an agent prepares the rest and stops there.

What a build says about itself (version, commit, `--version`) is described in [architecture.md](architecture.md#version-and-commit).

## Which agents work with which service

The protocol number decides, not the version. The Agents page shows the version, commit and protocol of each host agent. Builds from before 1.0.0rc1 say 0.1.0, and builds of `main` between two tags say the version set last, so among those only the commit tells two builds apart.

| Agent | With this service |
|---|---|
| It speaks protocol 5, as this service does | Accepted, whichever of the two is newer. Fields one side does not know are ignored, and an agent is given only the kinds of job it listed |
| It is below protocol 5 (built before 2026-12-13) | Refused. The Agents page says **needs upgrade**, and its tiers' jobs go to the local agent where that is allowed, or wait |

- The service checks only the minimum. When a release raises the protocol, upgrade the service and its agents together.
- `agents.min_protocol` in `harbor.yml` can raise the minimum, never lower it.
- With the same protocol, an agent older than the service keeps working but lacks what was added to agents since, some guard checks included. So upgrade the agents with the service all the same. What each protocol and each optional field added: [host-agent.md](host-agent.md), "Scans and imports" and the sections it links to.
- The local agent is part of the service and always has its version.

A test compares these numbers with the code (`PROTOCOL` and `MIN_PROTOCOL` in `backend/src/modelharbor/agent/spec.py`). When the protocol changes, update this table and say in the changelog that agents have to be upgraded.

## Release candidate

A candidate, version `X.Y.ZrcN` such as `1.0.0rc1`, is tagged before the release when the image is needed to try it, as for the first deployment ([#346](https://github.com/cmacnichol/ModelHarbor/issues/346)). It needs only part of this checklist:

- [ ] Section 2, the tests
- [ ] Section 4, with the candidate's version. **Unreleased** stays as it is in the changelog
- [ ] Section 5, the tag
- [ ] Section 6, when the wheel is needed too, as for host agents and a service outside a container

Then install the candidate by sections 7 and 8, and do the platform checks of section 3 with it. A published tag is never moved: a fix that has to be tried gets the next candidate. The release is a version and a tag of its own and goes through the whole checklist, because the version is part of the commit.

## Before the release

### 1. Scope

- [ ] No issue of the release's milestone is open, or the owner moved it to a later one
- [ ] The owner's decisions are made; for the first release they are in [plan.md](plan.md), "Decisions", "Release" ([#345](https://github.com/cmacnichol/ModelHarbor/issues/345))
- [ ] "Still unverified" and "Known gaps" in [plan.md](plan.md) are current, and the changelog names those that affect users

### 2. Tests

- [ ] CI passed on the commit to release: backend on macOS and Linux, the suite on PostgreSQL, the frontend, the browser checks, and the image, which is built and started
- [ ] The backend tests passed on a Windows machine on the same commit (`uv run pytest -n auto`): CI does not run them on Windows for now

### 3. Platform checks

The checks are listed in the [test plan (#92)](https://github.com/cmacnichol/ModelHarbor/issues/92), with a checklist and the results for each system in [#93 (Windows)](https://github.com/cmacnichol/ModelHarbor/issues/93), [#94 (macOS)](https://github.com/cmacnichol/ModelHarbor/issues/94) and [#95 (Linux)](https://github.com/cmacnichol/ModelHarbor/issues/95).

- [ ] For each system, the checks for what changed since its last run were done again on the commit to release, and the results are in its issue
- [ ] Each check that did not pass or was not run has a reason there, and an issue when it is a defect
- [ ] An upgrade from the previous build was tried on a copy of a real database (check 3.6), and its rows are all there

Check 14.6, a share that goes away during a job, is never run against a macOS host that others use: [plan.md](plan.md), "Platform checks", says why.

### 4. Version and changelog

- [ ] The owner chose the version number
- [ ] In `backend/`, `uv version <X.Y.Z>` sets it in `pyproject.toml` and `uv.lock`, the only places that hold it
- [ ] `uv run python scripts/gen_reference.py` writes it into the generated reference
- [ ] In [CHANGELOG.md](../CHANGELOG.md), **Unreleased** becomes the version and the date. Entries are written for users, by what they can do, and say what has to be done at the upgrade
- [ ] The change is merged to `main` and CI passed on the merge commit, which is the one to tag

## The release

### 5. Tag (owner)

- [ ] `git tag -a v<X.Y.Z> -m "ModelHarbor <X.Y.Z>" <commit>`, then `git push origin v<X.Y.Z>`

Pushing the tag starts `.github/workflows/release-image.yml`. It stops when the tag does not fit the version in `pyproject.toml`, the commit is not on `main`, or CI has not passed on it. Otherwise it builds the image from the commit and publishes `ghcr.io/cmacnichol/modelharbor:<X.Y.Z>`, for amd64 only. There is no `latest`: a new version changes the database when it starts, so an upgrade needs a backup first.

- [ ] The workflow passed, and its summary names the image and its digest
- [ ] `docker pull ghcr.io/cmacnichol/modelharbor:<X.Y.Z>` works without a sign-in: the package is public. GitHub created it so with the first tag, and does not let a public package become private again

When the step **Publish** fails with `denied` after every layer was pushed, re-run the failed job before looking further. That happened on the first upload, which also creates the package, and the re-run published the same image.

### 6. Wheel and image

Build the wheel, and an image to check it against, from a clean checkout of the tag, with the UI built from the same commit:

```sh
git switch --detach v<X.Y.Z>
git status --short        # must print nothing
cd frontend
npm ci
npm run build
cd ../backend
uv build --wheel
cd ..
docker build --build-arg COMMIT="$(git rev-parse HEAD)" -t modelharbor:<X.Y.Z> .
```

- [ ] Installed from the wheel, `modelharbor --version` gives the version and the tag's commit, with no "uncommitted changes"
- [ ] `docker run --rm modelharbor:<X.Y.Z> modelharbor --version` gives the same
- [ ] The installed service opens the UI, so the wheel holds it
- [ ] The published image, `docker run --rm ghcr.io/cmacnichol/modelharbor:<X.Y.Z> modelharbor --version`, gives the same too
- [ ] The owner publishes the wheel. The tag publishes only the image

### 7. Upgrade an installation

- [ ] Note what runs now: the version and commit of the service and of each agent, from the Agents page
- [ ] Wait until no transfer is running
- [ ] Stop the service and back up its database and `config/harbor.yml` ([guide](guides/backup.md)). The first start changes the database to its [schema version](architecture.md#schema-version), so this copy is the way back
- [ ] Install the new wheel or image and start the service
- [ ] Upgrade each host agent and restart it: [deploy/agent/README.md](../deploy/agent/README.md), "Upgrading", and the page of its system
- [ ] Point the install links on the Agents page at the release: `agents.release_tag: v<X.Y.Z>` in `harbor.yml`

`uv tool install` leaves an installed version as it is. Use `uv tool upgrade modelharbor`, or `--force` with the new wheel.

### 8. After the upgrade

- [ ] `GET /api/health` answers `"ok": true` with the new version and commit, and `foreign_key_violations` is what it was before
- [ ] When the database was changed, the service's log says `the database is at schema version ...`, and it has no error
- [ ] On the Agents page every agent is active and shows the new version and commit, none says **needs upgrade**, and each of its tiers is reached with the access it should have
- [ ] On macOS, tiers on network shares and external drives are still reached after the agent's restart: a new Python needs its own [Full Disk Access](../deploy/agent/macos/README.md#full-disk-access)
- [ ] On the Engines page every engine is `reachable` with a recent report, and a model that is loaded is marked in use in the Library
- [ ] The Library lists as many models as before, with the same copies
- [ ] One small transfer, for example a one-time move of a small model to a ready tier, ends as done

**Going back.** Stop the service, put back the database copy, and start the earlier build: [the steps](guides/backup.md#go-back-to-the-build-before-an-upgrade). Do not start an earlier build on the upgraded database; one from before 2026-12-26 does not refuse it. Agents that were upgraded can stay when the protocol is the same.
