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

Optional environment: `HF_TOKEN` (gated repos), `MODELHARBOR_LLM_API_KEY` (LLM gateway), `MODELHARBOR_CONFIG` (config path).

## Documentation

| Doc | Contents |
|---|---|
| [CONTEXT.md](CONTEXT.md) | Vocabulary |
| [docs/plan.md](docs/plan.md) | Decisions, phases, open questions |
| [docs/architecture.md](docs/architecture.md) | Components and data flow |
| [docs/model-browser.md](docs/model-browser.md) | Discover screen spec |
| [docs/tiering.md](docs/tiering.md) | Policies, triggers, guards |
