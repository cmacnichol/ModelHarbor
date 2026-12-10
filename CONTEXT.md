# ModelHarbor

ModelHarbor is a local LLM model management service. It browses model sources (Hugging Face first) the way LM Studio's Discover tab does, keeps one catalog of every model artifact and every physical copy, and moves copies between storage tiers by policy. It is built for a self-hosted setup: one Apple silicon **inference host**, a **NAS** with a fast (flash) and a slow (archive) share, a **download host**, and an OpenAI-compatible **LLM gateway** in front of the inference engines.

Hostnames, addresses, share paths and account names in this repo are examples (`*.example.lan`, `192.0.2.0/24`). Real values belong in a local, gitignored `CONTEXT.local.md` and `config/harbor.yml`; see [AGENTS.md](AGENTS.md), "Local context".

## Hosts

**Inference host**:
The machine that runs the inference engines and reads models only from its local SSD. Example: `ai-01.example.lan`, a 128 GB Apple silicon Mac.

**Download host**:
The machine that downloads from sources into the NAS. Example: a workstation with `huggingface_hub` and write access to the flash share.

**Gateway host**:
The machine running the LLM gateway. Example: `gateway.example.lan`.

## Sources and catalog

**Source**:
A place models are discovered and downloaded from. Hugging Face is the only source in phase 0; ModelScope, Ollama and LM Studio Hub are candidates.

**Model browser**:
The Discover screen: search a source, read a model card, pick a variant, add it to the registry. Modelled on LM Studio's model search.

**Variant**:
One downloadable choice inside a source repository: a GGUF quantization (with all its shards), or a whole MLX/safetensors repo. A repo can hold many variants; an artifact is exactly one.

**Artifact**:
One exact, reproducible model: source repo, 40-character commit, format, quantization, file list with sizes and sha256. Q4 and Q8 of the same model, or MLX and GGUF, are different artifacts, never duplicates.
_Avoid_: "model" when the exact revision and variant matter

**Alias**:
The short name of one artifact entry in the registry (examples: `chat-small`, `coder-large`).

**Provisioning repo**:
A separate Git repo that provisions the inference host and holds the registry and lock. ModelHarbor reads it from the path in `registry.repo`.

**Registry** / **Lock**:
`storage/models.yml` in the provisioning repo (what we want: alias, repo, format, role, include filters, engines, storage policy) and `storage/models.lock.json` (each alias resolved to a commit and file list with sizes and sha256). In phase 0 ModelHarbor reads them; it does not write them.

**Model manifest**:
`manifests/<alias>.yml` and `.sha256` on the flash share: the record of one completed download.
_Avoid_: "manifest" alone

**Dependency**:
Another artifact an artifact needs to serve: a speculative-decoding draft, a vision projector (`mmproj`), a tokenizer or an adapter. Dependencies move with their artifact.

**Workload**:
A stable name a client asks for (`coding-default`, `writing-quality`, `automation-fast`) mapped to one artifact plus a serving configuration (engine, profile). Changing what a workload points to is how a model is swapped without touching clients.
_Avoid_: "alias" for this; alias names an artifact

## Storage

**Tier**:
A storage location with a rank, a host and a byte budget. Rank 0 is hottest.

| Tier | Rank | Example location | Role |
|---|---|---|---|
| `mac-ssd` | 0 | `/Users/<service-user>/AI/models` on the inference host | Inference reads here and only here |
| `nas-flash` | 1 | `\\nas.example.lan\models-flash\models` | Ready collection; source for promotion |
| `nas-archive` | 2 | `\\nas.example.lan\models-archive\models\retired` | Retention; never served from |

**Copy**:
One physical placement of an artifact on a tier, with a state: `verified`, `transferring`, `partial` or `missing`. Only a `verified` copy counts for anything.

**Promote** / **Demote**:
Promote is copying an artifact to a hotter tier; the colder copy stays. Demote is removing a hotter copy (after confirming a verified colder copy exists), or copying to a colder tier and then removing the warmer copy (archive). Promoting from `nas-flash` to `mac-ssd` is also called **stage**.
_Avoid_: "move" (hides whether the source copy survives), "staging" for promotion (that word is the NAS download folder)

**Download staging**:
`staging/hf/...` on the flash share, where a download sits until checked. Never a tier, never read by the inference host.

**Storage policy**:
Per artifact: **pinned** (always on `mac-ssd`), **cached** (promoted on demand, demoted under pressure or idleness), **nas-only** (kept on `nas-flash`, not promoted), **archived** (on `nas-archive`, promoted explicitly). Separately, **protected** marks an artifact that must keep an independent backup (fine-tunes, irreplaceable files).

**Personal-use model**:
An artifact whose licence permits only private use. Route it only to local-only gateway routes.

**Trigger**:
An event that makes the policy engine evaluate: a schedule, a tier crossing its high-water mark, a workload request for an artifact that is not on `mac-ssd`, an idle timeout, or a manual request.

**Proposal**:
The policy engine's output: an ordered list of promote/demote actions, plus blocked actions with reasons. A proposal changes nothing until approved and executed by an agent.

**Guard**:
A rule no proposal may break: never remove a loaded, transferring or pinned copy; never remove the last verified copy; never promote without budget headroom.

**Agent**:
A small process on a host (inference host, download host) that runs approved transfers locally, verifies checksums and reports copy state. Transfers run where the bytes are, not in the web service.

## Serving and LLM calls

**Engine**:
One inference server process on the inference host. Candidates: Splash, oMLX and llama.cpp `llama-server` (example ports 8000–8002). ModelHarbor reads engine state (which models are loaded) to enforce guards.

**LLM gateway**:
The OpenAI-compatible router clients use to reach the engines and any cloud providers (for example Manifest or LiteLLM). Example: `http://gateway.example.lan:4000/v1`. ModelHarbor's own LLM calls go through it as an ordinary client.

**Assistant**:
ModelHarbor's LLM features: summarize a model card, recommend a variant for the hardware, turn a plain-language search into filters, explain a proposal. The assistant only reads and suggests; it never approves or executes an action.
