# ModelHarbor plan

Source of truth for decisions, status and open questions. Update it in the same change that finishes a task or confirms a fact. Environment-specific facts (hosts, paths, accounts) are kept out of this file; see `CONTEXT.local.md` (gitignored) and [AGENTS.md](../AGENTS.md), "Local context".

Inputs: the [research handoff (2026-12-10)](research/2026-12-10-model-library-handoff.md) and the provisioning repo (its registry, lock, download and staging scripts, and storage budgets). Nothing in this repo has run against the inference host yet.

## Goal

One interface to:

1. **Discover** models on Hugging Face (and later other sources) with an LM Studio–style browser: search, model card, variant list with sizes and a fits-in-memory hint. See [model-browser.md](model-browser.md).
2. **Catalog** every artifact and every copy across the inference host's SSD and the NAS flash and archive shares, with exact revisions and checksums.
3. **Tier** artifacts: promote and demote by storage policy, triggers and guards, with proposals reviewed before execution. See [tiering.md](tiering.md).
4. **Assist** with LLM calls through the LLM gateway: card summaries, variant advice, natural-language search, proposal explanations.

## Decisions

| Topic | Decision | Why |
|---|---|---|
| Build vs adopt | Build a narrow service; reuse `huggingface_hub` for acquisition and engines for loading | The handoff found no tool covering cross-host inventory, three-tier policy and safe eviction together. lmm/mdl/modelmap stay candidates to evaluate before duplicating their features. |
| Backend | Python 3.12+, FastAPI, SQLAlchemy 2, SQLite | Matches the provisioning repo's tooling (`huggingface_hub`); one-file database is enough for a few hundred artifacts |
| Frontend | React + TypeScript + Vite, served by the backend in production | Familiar, fast to iterate; no SSR needed |
| Package managers | `uv` (backend), `npm` (frontend) | |
| Relationship to the provisioning repo | Phases 0–1 read its registry, lock and NAS model manifests; they stay authoritative. Write-back is an open question. | One desired state; avoid two registries drifting |
| Tier names | `mac-ssd`, `nas-flash`, `nas-archive` | Names say where, not how hot |
| Execution model | Policy engine is pure and only proposes; agents on each host execute approved actions | Transfers run where the bytes are; a web request never copies 50 GB; dry-run first |
| Atomicity | Copy to a temp dir on the destination filesystem, verify sha256, then rename | Cross-filesystem moves are not atomic (handoff, Safe lifecycle) |
| LLM calls | OpenAI-compatible client to the LLM gateway; key from env, never args | Single gateway for all clients |
| Assistant authority | Read and suggest only | A model must not approve deletions or transfers |
| Public repo | Real environment values only in gitignored `CONTEXT.local.md` and `config/harbor.yml`; tracked files use `example.lan` placeholders | The repo is public |

## Phases

| Phase | Scope | Status |
|---|---|---|
| 0. Scaffold | Docs, backend skeleton, HF browser API, catalog schema, policy engine with tests, LLM client, frontend Discover screen | **Done (2026-12-10)** |
| 1. Read-only inventory | Import the registry + lock; scan the flash share's `manifests/` and the archive share; Library screen with the copy matrix; engine `/v1/models` polling for loaded state | Not started |
| 2. Downloads | "Add to registry" from the browser writes a proposed registry entry; download jobs on the download host replace the provisioning repo's download script (primary-link confirmation kept) | Not started |
| 3. Agents and tiering | `harbor-agent` on the inference host (promote/demote with verify, replaces the staging script) and on the download host (NAS-side archive); proposal approval UI; job progress | Not started |
| 4. Triggers and workloads | Scheduled and watermark triggers, demand promotion from workload requests, workload → engine profile switching, benchmark records | Not started |

## Phase 0 checklist

- [x] Repo initialized; research handoff filed under `docs/research/`
- [x] `CONTEXT.md`, `AGENTS.md`, this plan, architecture, browser and tiering specs
- [x] Backend: config, database, catalog models, HF source, quant parser, policy engine, LLM client, API
- [x] Frontend: Discover screen (search, results, card, variants), Library and Tiers screens
- [x] Backend tests and lint pass (`uv run pytest`, `uv run ruff check`) — 2026-12-10
- [x] Frontend builds (`npm run build`) — 2026-12-10
- [x] Smoke test in a browser: live Hugging Face search and detail, registry import (14 artifacts, drafts linked as dependencies), schedule evaluation (pinned promotions blocked: no verified source copy yet) — 2026-12-10
- [x] Published as a public GitHub repo — 2026-12-10
- [x] Environment details moved to gitignored local files; public files use placeholders — 2026-12-10

## Open questions

1. **Where does ModelHarbor run?** A workstation for development. Production candidates: a container behind the reverse proxy with SSO, or the inference host itself.
2. **Registry write-back.** Should the browser's "add" write `models.yml` in the provisioning repo (as a Git change for review), or should ModelHarbor's database become the registry and the provisioning repo keep only provisioning?
3. **Does an existing tool cover inventory?** Trial modelmap, lmm and mdl against the catalog requirements before building phase 1 scanners.
4. **Archive tier policy.** Archive capacity is not measured. Is `nas-archive` a demotion target or only for retired models?
5. **Loaded-state source.** oMLX and llama-server expose `/v1/models`; confirm what Splash reports and whether it distinguishes loaded from available.
6. **Fit threshold.** The GPU wired-memory limit set on the inference host (`iogpu.wired_limit_mb`) decides the browser's "fits" hint (`hardware.memory_budget_gb`).
7. **Gateway route for the assistant.** Which workload/route should ModelHarbor's own calls use? Prefer a local route so catalog contents stay on the LAN.

## Still unverified

- `sources/huggingface.py` was checked live against `huggingface_hub` 2.6.0 only (search with `expand`, `model_info(files_metadata=True)`, README fetch). `mlx-community/Qwen3-8B-4bit` resolved to 4.62 GB, matching the provisioning repo's lock. Gated repos are untested.
- GGUF repos with several projectors (for example F16 and Q8_0 `mmproj`) attach all of them to every variant, which overstates size; pick one projector per variant later.
- Transfer speeds between tiers (handoff numbers are calculations, not measurements).
- Assistant tasks are tested against a mocked gateway only.

## What changed

| Date | Change |
|---|---|
| 2026-12-10 | Project initialized from the research handoff and the provisioning repo. Introduced Workload (vs Alias), Variant, Copy, Promote/Demote, Proposal and Guard. |
| 2026-12-10 | Public-repo hygiene: real environment values moved to `CONTEXT.local.md` and `config/harbor.yml` (gitignored). Registry import config is `registry.repo`; the endpoint is now `POST /api/catalog/import/registry`. |
