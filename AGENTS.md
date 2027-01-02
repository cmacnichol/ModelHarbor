# ModelHarbor repository guidelines

ModelHarbor is a model browser, catalog and storage-tier manager for a self-hosted inference host. Use the vocabulary in [CONTEXT.md](CONTEXT.md) exactly. In particular: **alias** names an artifact, **workload** names what clients ask for and belongs to the front door, not to ModelHarbor; **promote/demote** say which copy survives; "download staging" is the NAS folder, never a tier; "LLM gateway" and "model manifest" are different things.

## Local context (private)

This repo is public. Real hostnames, IP addresses, domains, share paths, account names, secret-manager item names, related private repos and the homelab layout live only in two gitignored files:

| File | Holds |
|---|---|
| `CONTEXT.local.md` | Placeholder → real value mapping and homelab facts. Read it first when it exists. |
| `config/harbor.yml` | Real runtime configuration (template: `config/harbor.example.yml`) |

Rules:

- Tracked files use placeholders: `*.example.lan` hostnames, `192.0.2.0/24` addresses (RFC 5737), `<service-user>`-style tokens, and generic role names (inference host, download host, gateway host, NAS, LLM gateway, provisioning repo).
- When a task needs a real value, read it from the local files; never write it into a tracked file, commit message, test or code default.
- When you learn a new private fact, add it to `CONTEXT.local.md`, and add only the generic concept to the public docs.
- Before committing, search the diff for real values listed in `CONTEXT.local.md`.

## Where things stand

[docs/plan.md](docs/plan.md) is the source of truth for decisions, phases, open questions and what is unverified. Read it before starting, and update it in the same change when a task finishes or a fact is confirmed. Specs: [architecture](docs/architecture.md), [model browser](docs/model-browser.md), [tiering](docs/tiering.md), [host agent](docs/host-agent.md). Background research: [docs/research/](docs/research/).

ModelHarbor owns the registry and lock. It reads the provisioning repo's registry and lock only on an explicit, repeatable registry import, and never writes them ([ADR 0003](docs/adr/0003-no-registry-export.md)).

## Layout

```text
backend/    Python service (uv): src/modelharbor/{sources,catalog,tiers,agent,llm,api}, tests/
frontend/   React + TypeScript + Vite UI
config/     harbor.example.yml (copy to harbor.yml, which is ignored)
deploy/     host agent service templates (macOS, Windows, Linux)
docs/       plan, specs, research
```

## Commands

```powershell
cd backend; uv sync; uv run pytest -n auto; uv run ruff check; uv run modelharbor   # API on :8765
cd frontend; npm ci; npm run dev                                            # UI on :5173, proxies /api
```

## Guardrails

- **Ask before any action that changes shared infrastructure**: NAS shares or permissions, the LLM gateway, container orchestration, reverse proxy, the inference host. Reading state is fine.
- **Model files are downloaded, copied, moved or removed only by agents (`modelharbor/agent/`) running approved transfer jobs.** No request handler fetches, copies or deletes weights. A tier assignment approves the transfers for that one artifact, clicking Download approves that one download and, for a model Splash runs, the download of its DFlash2 draft, as Get Splash draft in the Library does, and for a speech model whose codec is in another repository the download of that codec, as Get codec in the Library does (Update also approves the copies that replace the older revision on every tier), clicking Import approves that one import of a found model, confirming Remove model in the Library approves deleting that model's copies, confirming the choice of one vision projector in the Library approves removing that model's other projector files from every tier, and an automation rule the user set to automatic approves that rule's actions; every other proposed action, and every move request from an MCP client by default, needs the user's approval. An automation rule proposes by default (each starts in propose mode, except `update`, which starts automatic: decided 2026-12-13, so updates apply unless the user holds the model or turns the rule down; that rule also covers adding the files an entry lacks at its own commit, for a held model too, since its commit stays: decided 2026-12-31; the update of an embedding model, or of one whose model type the source has not settled, is still only proposed: decided 2026-12-23 and 2026-12-24), Evaluate on the Tiers page only shows a proposal and changes nothing, and the local agent works only on the tiers the user ticks Local agent for.
- **The assistant (LLM calls) suggests only.** Never let a model's output approve, execute or delete anything.
- **Downloads** start as soon as the user clicks Download; ModelHarbor does not check which internet link is active (decided 2026-12-10, plan "Downloads"). The provisioning repo's own download script keeps its primary-link rule.
- **Secrets** come from environment variables, never command-line arguments or committed files.
- **Weights, databases, `config/harbor.yml` and `CONTEXT.local.md`** stay out of Git.
- **Commit** only when the user asks.

## Conventions

- Python 3.12+, typed, `ruff` clean. The policy engine stays pure (no I/O) so it is fully unit-tested.
- Before reporting a change as done: `uv run pytest -n auto` (a worker per CPU; leave `-n` out for a few files, `-n 8` keeps a busy machine usable) and `uv run ruff check` for the backend; `npm test` and `npm run build` (includes `tsc`) for the frontend.
- A change to a table in `catalog/models.py` needs a migration ([architecture](docs/architecture.md#schema-version)); a test fails without one.
- LF line endings (`.gitattributes`); check files written on Windows.
- Docs: one fact, one place. Update the owner of a fact rather than repeating it.

## Agent skills

### Issue tracker

GitHub Issues in `cmacnichol/ModelHarbor`, through the `gh` CLI; issues are public, so use placeholders, never real environment values. See `docs/agents/issue-tracker.md`.

### Triage labels

The five default labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: root `CONTEXT.md` (plus the gitignored `CONTEXT.local.md`) and `docs/adr/`. See `docs/agents/domain.md`.

### Installed skills

Skills are stored in `.agents/skills/` and copied to `.claude/skills/`. Before adding, changing or updating one, read [docs/agents/skills.md](docs/agents/skills.md).
