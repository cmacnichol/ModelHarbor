# Local LLM Model Library — Agent Handoff

Prepared: December 10, 2026

## Purpose and scope

Research and propose a practical way to manage one local LLM collection distributed across an AI server, NAS SSD storage, and NAS HDD storage. Prefer existing software where it fits. Identify any small integration layer needed for cataloging, safe movement, and runtime discovery.

This document summarizes research and proposed architecture. No infrastructure changes, downloads, installations, or model transfers have been performed. The user requested research and this handoff; the recommendations below are not an approved implementation specification.

## Environment

The provisioning repo's pre-arrival plan records an environment of the following shape. Treat these as planning inputs, not hardware independently inspected during this research. (Public copy: environment details are generalized; the specifics are kept in the gitignored local context.)

| Component | Recorded configuration (generalized) |
|---|---|
| AI server | Apple silicon Mac with large unified memory (example: 128 GB) and a 1 TB-class SSD |
| NAS connection | 10GbE |
| NAS SSD | Roughly 1.5 TB available, shared with other applications |
| NAS HDD | Long-term storage; capacity not established |
| Infrastructure | Small virtualization cluster with container orchestration and shared storage |
| Gateway | OpenAI-compatible LLM gateway running in a container on a separate host |
| Candidate inference engines | oMLX, Splash, llama.cpp |
| Workloads | Coding, creative/RPG writing, agents, homelab automation, retrieval |
| Model artifacts | MLX, GGUF, safetensors, draft models, embeddings, rerankers, vision dependencies |

The actual NAS platform, filesystem, share paths, mount behavior, and installed runtime versions still need confirmation.

## The issue

Model collections quickly outgrow the server SSD. Multiple runtimes may create separate caches or copies, while moving files can break paths, symlinks, runtime registrations, or Hugging Face snapshot dependencies. A collection spread across three storage locations becomes difficult to inventory and maintain.

We need to know which exact model artifact exists, where every copy resides, whether it is complete and compatible, and whether it is ready for inference. Downloading, storing, loading into RAM, routing requests, and retaining inference caches are separate responsibilities.

Important distinctions:

- A model can be cataloged but archived, locally available but unloaded, or loaded and serving requests.
- A symbolic link to a NAS file does not stage its bytes locally.
- Runtime RAM eviction does not reclaim model files from the server SSD.
- oMLX/Splash KV or prefix caching is separate from model-weight placement across storage tiers.
- GGUF and MLX versions or different quantizations are distinct artifacts, not interchangeable duplicate files.
- Request routing through a gateway should not be assumed to provide model-file transfer or storage tiering. No such gateway integration was validated here.

## Desired outcome

1. One searchable catalog covering all three storage tiers and all physical copies.
2. Reproducible model identity: source repository, exact revision, format, quantization, file list, and checksums.
3. Minimal accidental duplication, with deliberate local replicas for performance.
4. Stable workload names such as `coding-default`, `writing-quality`, and `automation-fast` independent of physical paths.
5. Safe promotion to the server and demotion/archive workflows with progress reporting.
6. Explicit space budgets, pinned models, and protection against evicting loaded or transferring artifacts.
7. Verification before exposing a copied model to an inference engine or deleting another copy.
8. Runtime compatibility records and benchmark notes, including required drafts, tokenizers, projectors, and adapters.
9. Useful inventory even when the NAS is unavailable; mount failure must not silently redirect large writes to the server filesystem.
10. A modest initial solution that can later support automation or a dashboard.

## Proposed storage policy

These allocations are starting proposals, not partitions or measured requirements.

| Tier | Purpose | Starting proposal |
|---|---|---|
| Server SSD | Daily models and active working set | Approximately 350GB for weights |
| NAS SSD | Ready-to-use collection and evaluation candidates | Approximately 800GB for models plus 100GB staging |
| NAS HDD | Retained revisions, rarely used artifacts, experimental alternatives | Define after measuring capacity |
| Server SSD, separate cache directory | Disposable inference state | Explicit runtime cache quota; prior plan reserved up to 150GB |

Keep headroom for the OS, transfers, runtime files, and shared NAS applications. Do not allocate the entire reported free space to models.

Suggested policies:

- **Pinned:** Keep a verified local copy of daily automation and preferred coding/writing models.
- **Cached:** Stage locally on demand; eligible for local eviction under space pressure.
- **Archived:** Keep on HDD and explicitly prepare before inference.
- **Protected:** Independently back up custom fine-tunes, adapters, or difficult-to-replace artifacts.

Track copy placement separately from retention. A verified NAS replica is a prerequisite for safely evicting a retained local artifact; having two copies is not automatically a complete backup strategy.

## Potential solutions

The capabilities below were checked against linked documentation or project descriptions. They were not tested on the user's equipment. Recheck the selected released versions before implementation; GitHub main may differ from an installed release.

| Solution | Relevant capabilities | Limitations and fit |
|---|---|---|
| Hugging Face CLI | Selected-file/revision downloads, cache inspection/pruning, checksum verification, explicit download directories | Recommended acquisition foundation; does not itself provide the complete three-tier placement workflow |
| oMLX | Model administration, downloads, discovery, loading; current source supports multiple model directories | Strong candidate for Mac runtime management; multi-directory discovery is not automatic staging or disk eviction |
| modelmap | Inventory and disk visualization across common local model stores; metadata and removal commands | Trial as an audit tool; validate explicit NAS scanning and cross-host aggregation rather than assuming support |
| lmm | MLX/GGUF/safetensors management, canonical HF cache, symlink-based runtime adapters, adoption and cleanup | Promising for reducing runtime duplication; validate adapters, NAS behavior, and cache ownership before relying on cleanup |
| mdl | Library inventory, runtime registrations, HF/GGUF stores, NAS paths and mount checks | Useful candidate for mixed Windows/macOS/Linux environments; not demonstrated as a complete three-tier controller |
| LLMover | Moves models to external storage and preserves LM Studio access using symlinks | Narrower external-drive/LM Studio focus; not the preferred foundation for this environment |
| Lightweight custom catalog and transfer commands | Exact placement policies, verified copies, runtime adapters, progress and logs | Most direct gap-filler, but adds code to maintain; reuse download/runtime tools rather than rebuilding them |

No turnkey tool was verified during this research as satisfying cross-machine inventory, three-tier policy, safe eviction, and automatic pre-inference staging together. This is a research limitation, not proof that none exists.

## Recommended starting approach

Use Hugging Face CLI for acquisition and verification, the chosen inference engine for runtime management, and a small Git-managed YAML catalog plus explicit transfer operations. Trial modelmap for visibility. Evaluate lmm or mdl before writing functionality they already cover.

Keep weights outside Git. Start with explicit “prepare this model” actions rather than transferring tens of gigabytes within a synchronous chat request. Add automatic promotion and eviction only after measuring transfer speeds and real model-switch frequency.

Use ordinary self-contained directories for NAS artifacts where feasible. Preserve complete configs, tokenizers, all required shards, indexes, and dependencies. A possible archival identity is `publisher/repository/revision/format/quantization`; this is a logical scheme, not a guaranteed runtime-compatible directory layout.

Expose runtime-compatible directories or paths separately. oMLX documents model subdirectories and two-level organization/model folders; do not assume it recursively discovers an arbitrarily deep archive structure.

For runtime-managed HF caches, preserve their supported structure and cleanup semantics. HF snapshots can contain links into blob stores. Copying only a snapshot directory may leave dangling links. Decide explicitly whether to transfer a self-contained materialized artifact or a complete supported cache structure.

Splash documents use of the HF cache, target/draft downloads, and revision pinning. Validate its local-directory options and dependency handling before integrating a generic transfer workflow. Do not manually rearrange its cache internals.

## Catalog requirements

Separate artifact metadata from physical-copy records.

| Record | Required fields |
|---|---|
| Artifact | Stable ID, source URL/repository, commit revision, format, quantization, license reference |
| Files | Relative paths, byte sizes, checksums, required versus optional files |
| Dependencies | Exact draft, adapter, tokenizer, projector, or other artifact references |
| Compatibility | Tested runtime and version, load settings, validation status, benchmark notes |
| Copies | Host/tier/path, verified status/date, size, transfer status |
| Policy | Pinning, retention, preferred tier, protection flags |
| Usage | Last successful inference use, rather than filesystem access time |
| Aliases | Workload name mapped to an approved artifact and serving configuration |

A dashboard could later show: model, quantization, size, server copy, NAS SSD copy, HDD copy, verification, loaded state, last use, and available actions.

## Safe lifecycle

1. Resolve and pin a source revision; estimate size and required free space.
2. Download into staging. For GGUF, select the desired quantization and every required shard instead of the entire repository.
3. Verify completeness and checksums; register the artifact and dependencies.
4. Promote by copying to a temporary destination on the target filesystem.
5. Verify the destination, then rename into its final location on that same filesystem. Cross-filesystem moves are not atomic.
6. Refresh runtime discovery or registration, load-test, and only then update the workload alias.
7. Before local eviction, check pinning, active runtime use, transfer locks, retention policy, and another verified retained copy.
8. For archive demotion, confirm the HDD copy before removing the NAS SSD copy.

Use one owner for mutations to an artifact and avoid competing cache garbage collectors. Transfers should be resumable where practical, report failures, and recover without exposing partial model directories.

## Performance considerations

Prefer local staging for routine inference. Direct NAS SSD loading is an optional benchmark case; HDD should primarily provide retention.

A 50GB transfer over 10GbE has a theoretical network-only minimum of roughly 40 seconds. At an illustrative effective 800MB/s it takes about 63 seconds, excluding verification and model loading. These are calculations, not measurements. HDD speed, NAS contention, protocol behavior, and runtime access patterns can dominate.

Do not assume all engines read weights only at startup. Benchmark model load time, time to first token, generation speed, and NAS interruption behavior for the selected runtime and model. Keep inference caches separate from the model collection and budget them independently.

## Work for the next agent

1. Confirm actual hardware, NAS platform/filesystem, capacities, share paths, mount protocol, permissions, and runtime versions.
2. Inventory existing models and cache roots without modifying or deleting anything.
3. Evaluate candidate tools against the requirements above, prioritizing current release support and maintained integrations.
4. Recommend either an existing tool stack or a narrowly scoped custom catalog/transfer layer; explain remaining gaps.
5. Define exact directory layouts, catalog schema, ownership, mount validation, checksums, locks, and rollback behavior.
6. Benchmark a small representative model and one large model across local SSD, NAS SSD, and HDD staging.
7. Produce a concrete implementation plan with acceptance checks before production changes.

Acceptance checks should include interrupted transfer recovery, missing NAS mount, insufficient space, duplicate revisions, broken snapshot links, dependency completeness, prevention of loaded/pinned model eviction, verified archive recovery, and stable alias behavior after promotion.

## Sources

Research reviewed December 10, 2026. These links support the candidate capabilities; the three-tier design and operating policies are recommendations.

- [Hugging Face CLI](https://huggingface.co/docs/huggingface_hub/en/guides/cli)
- [Hugging Face download behavior](https://huggingface.co/docs/huggingface_hub/en/guides/download)
- [Hugging Face cache structure and management](https://huggingface.co/docs/huggingface_hub/en/guides/manage-cache)
- [oMLX project and runtime documentation](https://github.com/jundot/omlx)
- [oMLX settings source — multiple model directories](https://github.com/jundot/omlx/blob/main/omlx/settings.py)
- [Splash server and model storage documentation](https://github.com/incoai/splash/blob/main/docs/server.md)
- [modelmap](https://pypi.org/project/modelmap/)
- [lmm](https://github.com/holotherapper/lmm)
- [mdl](https://github.com/trickyfalcon/mdl)
- [LLMover](https://github.com/Nembus/LLMover)
- [LM Studio import options](https://lmstudio.ai/docs/cli/local-models/import)

