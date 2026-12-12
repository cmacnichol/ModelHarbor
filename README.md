# ModelHarbor

Browse, catalog and tier local LLMs for a self-hosted inference server.

- **Discover**: an LM Studio–style browser over Hugging Face: search, model cards, quantization variants with size and a fits-in-memory hint.
- **Catalog**: every artifact (exact repo, commit, format, quantization, checksums) and every copy across local SSD, NAS flash and NAS archive.
- **Tiering**: pinned / cached / nas-only / archived policies, triggers and guards; the policy engine proposes promotions and demotions for review.
- **Assistant**: LLM calls through an OpenAI-compatible gateway to summarize cards, recommend variants, parse plain-language searches and explain proposals.

Status: early scaffold. See [docs/plan.md](docs/plan.md).

## Quick start

Requires Python 3.12+ with [uv](https://docs.astral.sh/uv/) and Node.js 20+.

```powershell
copy config\harbor.example.yml config\harbor.yml   # then edit hosts, paths and gateway URL
cd backend
uv sync
uv run modelharbor
```

```powershell
cd frontend
npm install
npm run dev
```

Open http://localhost:5173. The API listens on http://localhost:8765 (`/docs` for OpenAPI).

Optional environment: `HF_TOKEN` (gated repos), `MODELHARBOR_ADMIN_TOKEN` (when set, every API call that changes something needs it, and the UI asks for it once; [plan](docs/plan.md), "Known gaps", "Access control"), `MODELHARBOR_LLM_API_KEY` (LLM gateway), `MODELHARBOR_CONFIG` (config path), `MODELHARBOR_DATABASE_URL` (a database URL that overrides `database_url`), `PGPASSWORD` (the PostgreSQL password).

The database is SQLite by default. To use PostgreSQL instead, install the `postgres` extra (`uv sync --extra postgres`, or `uv tool install "modelharbor[postgres]"`) and set `database_url` to `postgresql://<user>@<host>:5432/<database>`; the password comes only from the environment, never the config file ([ADR 0002](docs/adr/0002-sqlite-default-postgres-in-the-homelab.md)). To run the tests against PostgreSQL, set `MODELHARBOR_TEST_DATABASE_URL` to a database whose name contains `test`: each test gets its own schema there, dropped when it ends.

## Documentation

| Doc | Contents |
|---|---|
| [CONTEXT.md](CONTEXT.md) | Vocabulary |
| [docs/plan.md](docs/plan.md) | Decisions, phases, open questions |
| [docs/architecture.md](docs/architecture.md) | Components and data flow |
| [docs/model-browser.md](docs/model-browser.md) | Discover screen spec |
| [docs/tiering.md](docs/tiering.md) | Policies, triggers, guards |
