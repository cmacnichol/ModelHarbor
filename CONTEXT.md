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
A place models are discovered and downloaded from, such as Hugging Face.

**Model browser**:
The Discover screen: search a source, read a model card, pick a variant, add it to the registry. Modelled on LM Studio's model search.

**Variant**:
One downloadable choice inside a source repository: a GGUF quantization (with all its shards), a whole MLX/safetensors repo, or, when such a repo keeps weights in more than one place, one build folder of it or its root. A repo can hold many variants; an artifact is exactly one.

**Companion table**:
A lookup table shipped as a file of its own beside a model's weights. It is never a variant.

**Split build**:
A variant whose weights need exactly one companion table to serve. The user chooses the table when downloading; it is then that artifact's dependency.

**Model family**:
Source repositories by one author that hold the same model in another quantization, format or packaging. A fine-tune, and another author's conversion, are other models. The model browser shows a family as one model; each of its variants still belongs to exactly one repository.

**Model type**:
What a model produces: Text, Embedding, Reranker, Image, Video, Speech (text to speech), Transcription (speech to text), Audio (any other sound: music, sound to sound, voice detection), Other (any other task) or Unknown (no task found). A chat model that also reads images is Text. A hint read from the source's task, not a guarantee.
_Avoid_: "type" for a capability (what a model can do, such as Vision), a registry entry's role, or a tag

**Memory budget**:
How much of the inference host's memory (VRAM or unified memory) weights and KV cache may use together. The user sets it; it decides whether a variant fits.

**Artifact**:
One exact, reproducible model: source repo, 40-character commit, format, quantization, file list with sizes and sha256. Q4 and Q8 of the same model, or MLX and GGUF, are different artifacts, never duplicates.
_Avoid_: "model" when the exact revision and variant matter

**Superseded**:
An artifact whose alias has moved to a newer revision of the same variant. It keeps its copies until the newer artifact replaces it in place or the user retires it.

**Update**:
A newer commit of a current artifact's variant whose files differ from the lock: a file added, gone, or changed in size or content. Of a GGUF variant only the artifact's own separate model files count. Another one the source has in the same variant (another version of the model, or a part it needs) is an **other model file**: no update, and only a Download adds it. A newer commit with the same files is not an update, and neither is adding **missing files**: files the source's variant has at the artifact's own commit and its lock lacks, other model files excepted. Applying an update supersedes the artifact and replaces the older revision in place on every tier that holds it. The **update check** looks for them on the source, daily by default.
_Avoid_: "new version" for a commit whose files did not change

**Held**:
An artifact fixed at a commit by the user (directly or through an MCP client) or by a registry import that restores a superseded revision. A different commit requires releasing the hold or adding a new alias through Download or Import. Missing files are added all the same, since the commit stays.
_Avoid_: "pinned" for this (pinned is a storage policy), "locked" (the lock is the resolved commit and files)

**Alias**:
The short name of one artifact entry in the registry (examples: `chat-small`, `coder-large`).

**Registry**:
The set of artifacts we want, each under an alias with its source repo, format, role, include filters, engines and storage policy. ModelHarbor owns it.

**Lock**:
Each alias in the registry resolved to an exact commit and file list with sizes and sha256. Downloads use the lock and nothing else.
_Avoid_: pin file

**Provisioning repo**:
A separate Git repo that provisions the inference host. Its registry and lock can supply a registry import.

**Registry import**:
A user-initiated, repeatable reading of the provisioning repo’s registry and lock into ModelHarbor. ModelHarbor owns the resulting registry and never synchronizes automatically or writes back.

**Unknown loaded model**:
A model an engine reports as loaded that ModelHarbor cannot match to an artifact.

**Scan**:
An agent reads a tier's folders and reports the model files it finds, with what each GGUF file's header says it is (a hint for the match, never proof). It reads no weight content: names, sizes and, per GGUF variant, the header's metadata plus at most 24 bytes per tensor of the tensor list that follows it (names and shapes, never tensor data), within a fixed bound. A scan changes no file.

**Found model**:
One variant's files on a tier that no copy record covers, as a scan reported them. It waits until the user imports or ignores it.

**Match**:
Which source repository, variant and commit a found model is. Likely: file names and sizes agree with one commit. Repository only: the repository is known, but no commit checked fits or several fit equally well. Hashes agree: after an import's hashes disagreed with the commit matched, another commit's sha256 agree with what the import read. The match is proven when the import hashes the files.

**Import**:
To add a found model to the registry and make its files a copy on the tier they are on. An agent hashes the files where they are and, when every hash agrees with the lock, moves them into the library folder on that tier. Clicking Import approves that one import.
_Avoid_: "import" alone for reading the provisioning repo's registry (say "registry import")

**Local artifact**:
An artifact with no source to download it from again: found on a tier and matched to nothing. Its lock is the sha256 of the files as found.

**Model manifest**:
`manifests/<alias>.yml` and `.sha256` on the flash share: the record of one completed download.
_Avoid_: "manifest" alone

**Draft**:
An artifact whose role is draft: a speculative-decoding draft, served only with a model that depends on it, never on its own. Every other artifact has the role model (`target` in the API and the registry). ModelHarbor marks a new entry it can tell is one; the user corrects it.

**Dependency**:
Another artifact an artifact needs to serve: a speculative-decoding draft (a model Splash runs gets its DFlash2 draft with its download), a projector for images or sound (`mmproj`), a companion table, a tokenizer, an adapter, or a **codec**: whatever turns a speech model's output into sound (a vocoder too; a speech model of a known family gets its codec with its download). A ready-made **voice file** is a dependency as well, the only one its model is served without. Dependencies move with their artifact: a dependency has no tier of its own and takes the hottest assignment of the artifacts that use it.

**Note**:
The user's own free text about one artifact, written in the Library. Only the user writes or clears it, directly or through an MCP client; a superseded artifact's note is read-only.
_Avoid_: "notes" for this (the registry entry's `notes` field is the provisioning repo's remark, not the user's)

**Tag**:
A short label the user puts on an artifact in the Library, to group and find models. An artifact can have several; tags compare ignoring case, and the library holds one spelling of each. Only the user writes one, directly or through an MCP client; a superseded artifact's tags are read-only, except that renaming or deleting a tag reaches every artifact that carries it.
_Avoid_: "tag" for a source's own labels on a repository (say "source tag"), "category"

**Workload**:
A stable name a client asks for (`coding-default`, `writing-quality`, `automation-fast`) mapped to one artifact plus an engine and an engine profile. Workloads belong to the front door, which reports them; ModelHarbor does not edit them. Changing what a workload points to is how a model is swapped without touching clients.
_Avoid_: "alias" for this; alias names an artifact

## Storage

**Tier**:
A storage location with a name, a level, a role, a host, a folder and a byte budget. The folder is relative and the same on every machine; each machine names the tier's root, and the model folder is the root joined with the folder. A tier is one storage location: several agents may map it only when it is the same share, and a disk of its own on another host is another tier. The user adds, removes, renames and re-levels tiers. Levels run from Tier 1 (hottest) to Tier 10 (coldest), one tier per level; gaps are allowed.

**Serving tier**:
The one tier whose role is serving. Inference reads from it and only from it. It must be the hottest tier.

**Ready tier**:
A tier whose role is ready: it holds ready copies and is a source for promotion. Any number may exist.

**Archive tier**:
The tier whose role is archive, if there is one. Every current artifact keeps a verified copy on it, and the other tiers hold working copies; nothing is served from it, and nothing is removed from it except by removing a model. Its folders are laid out like any other tier's: no level for retired models. It must be the coldest tier ([ADR 0004](docs/adr/0004-archive-keeps-every-artifact.md)).

The default tiers:

| Tier | Level | Example location | Role |
|---|---|---|---|
| `mac-ssd` | 1 | `/opt/ai/models` on the inference host | Inference reads here and only here |
| `nas-flash` | 2 | `\\nas.example.lan\models-flash\models` | Ready collection; source for promotion |
| `nas-archive` | 3 | `\\nas.example.lan\models-archive\models` | A copy of every artifact; never served from |

**Copy**:
One physical placement of an artifact on a tier, with a state: `verified`, `transferring`, `partial` or `missing`. Only a `verified` copy counts for anything.

**Promote** / **Demote**:
Promote is copying an artifact to a hotter tier; the colder copy stays. Demote is removing a hotter copy after confirming a verified colder copy exists; an automatic artifact leaving the serving tier is first copied to a ready tier, so only a retired artifact lives on the archive alone. Promoting from `nas-flash` to `mac-ssd` is also called **stage**.
_Avoid_: "move" (hides whether the source copy survives), "staging" for promotion (that word is the NAS download folder)

**Retire**:
To assign an artifact to the archive tier: its working copies are removed once its archive copy is verified (made first if it is missing). Only the user retires an artifact; no trigger does.
_Avoid_: "archive" as a verb

**Remove model**:
To delete every copy of an artifact, its archive copy included (last), with transfer jobs that confirming Remove model in the Library approves. The artifact is kept, marked removed, with its lock, note and tags, and its alias stays reserved, so a later download or import of the same variant restores it. Only the user removes a model; it is refused while the artifact is protected, in use (unless only the front door has it loaded, which then unloads it first), pointed to by a workload or being transferred, and a dependency goes with the last artifact in the library that uses it. While copies remain the model is **removing**; once none does, **removed**.
_Avoid_: "delete" for removing one copy (say which copy)

**View**:
A folder of links to the files of one MLX build on the serving tier, made by the agent where oMLX can find it because the build itself is stored deeper than oMLX looks. It holds no file, so it is never a copy, a found model or part of a tier's usage.
_Avoid_: "copy", "link folder"

**Download staging**:
A folder on the destination tier's filesystem where a download sits until every file is checked (example: `staging/hf/...` on the flash share). Never a tier, never read by the inference host.

**Assign**:
To give an artifact a tier to live on, or set it to automatic. The assignment is the user's approval for moving that one artifact: the transfers it needs run in the background, without a further approval, once no guard blocks them. Assigned hotter, colder copies stay; assigned colder, hotter copies are removed after the new copy is verified.
_Avoid_: "move" for this (say which copies stay)

**Storage policy**:
Per artifact, and set only by assigning: **pinned** (assigned to the serving tier; always there), **nas-only** (assigned to a ready tier; kept there, not promoted), **archived** (assigned to the archive tier; promoted only explicitly), **cached** (automatic: promoted on demand, demoted under pressure or idleness). Separately, **protected** marks an artifact that cannot be downloaded again (our own conversions and fine-tunes): it cannot be removed from the library until the user clears the mark.

**Personal-use model**:
An artifact whose licence permits only private use. Route it only to local-only gateway routes.

**Trigger**:
An event that makes the policy engine evaluate: a worker pass (every `jobs.interval_s`; there is no cron schedule), a tier crossing its high-water mark, a workload request for an artifact that is not on `mac-ssd`, an idle timeout, or a manual request.

**Proposal**:
The policy engine's output: an ordered list of promote/demote actions, plus blocked actions with reasons. A proposal changes nothing until approved and executed by an agent. The actions a tier assignment calls for are approved by the assignment itself, and those of an automation rule set to automatic by that setting; every other action waits for the user, and so does a download from the source in place of a copy no agent can make, whatever approved the copy it replaces.

**Automation rule**:
A rule the policy engine may act on without a tier assignment: demand, idle, pressure, archive (which copies any artifact without an archive copy to the archive tier) or update (which applies updates and adds missing files). The user sets each to off, propose or automatic; each starts in propose, except update, which starts automatic. Automatic is the user's approval for that rule's actions, with one exception: the update of an embedding model, or of one whose model type the source has not settled, is still only proposed and waits for the user.

**Move request**:
A request, from the user, an API client, an agent, the front door or an MCP client, to move one artifact to one tier (once, or as an assignment) or to set it back to automatic placement. The user decides per kind of requester whether a request is approved at once or waits for them.
_Avoid_: "move" alone for what happens to the copies (say which copies stay)

**Transfer job**:
One approved action queued for an agent: copy an artifact to a tier, remove a copy, remove the projector files a copy has beyond its lock, add the missing files of its lock to a copy, download an artifact from its source to a tier, or import a found model on the tier it is on. Clicking Download approves that one download, clicking Import that one import, confirming Remove model the removal of that model's copies, and confirming the choice of one projector the removal of that model's other projector files. States: proposed (an automation rule, or a download in place of a copy no agent can make, proposes it and it waits for the user), queued, running, done, failed (the user retries it), cancelled. A job that failed for a temporary reason goes back to queued by itself, at most 3 times, before it stays failed. An action a guard blocks is not a job; it is **waiting** and is queued when the guard clears.
_Avoid_: "task"

**In use**:
An artifact an engine reports as loaded or is configured to serve, or one a workload points to, together with its dependencies and the draft it is served with. Being out of memory does not make an artifact idle: an engine may free memory and reload on the next request.
_Avoid_: "loaded" for this (loaded is only the part an engine reports)

**Guard**:
A rule no proposal may break: never remove an in-use, transferring or pinned copy; never remove the last verified copy or an archive copy except by removing the model; never promote without budget headroom. One exception to the last copy: a superseded revision, neither held nor protected, loses a copy it had when the newer revision took over, and that the newer one will never replace (it is retired, or assigned to a colder ready tier) once the newer one's archive copy is verified.

**Agent**:
A small process on a host (inference host, download host) that runs approved transfers locally, verifies checksums, and reports copy state, loaded models, what each engine is configured to serve, and usage. It only connects out to ModelHarbor; ModelHarbor never connects in to it. Transfers run where the bytes are, not in the web service.

**Local agent**:
The agent built into the ModelHarbor service, working on the service's own machine and mounted volumes. The user enables it per tier, with the Local agent checkbox on the Tiers page: the service then does that tier's file work itself and opens the tier's model folder on its own machine (its root from `local_roots` in `harbor.yml`), whatever host the tier names. It runs a scan or a transfer job only when every tier it touches has it enabled, which is what lets a standalone install scan, download and transfer files. A tier without it waits for an agent on its host, and with no tier enabled the service reads and writes no tier folder.

**Engine endpoint**:
How one engine is reached and read: its engine type, local URL, and where its activity comes from (an API or a log file). An agent watches the engine endpoints of its host; the local agent watches those of the service's own machine. The service itself never polls an engine endpoint.
_Avoid_: "endpoint profile" (a profile says what an engine serves; see Engine profile)

**Client address**:
Where clients may send requests to an engine, as the user wrote it in the engine's entry. An engine endpoint that answers its agent says nothing about it.
_Avoid_: "endpoint" or "URL" alone for this

## Serving and LLM calls

**Engine**:
One configured inference server on the inference host, such as oMLX or llama.cpp `llama-server`. Candidates: Splash, oMLX and llama.cpp `llama-server` (example ports 8000–8002), and Basalt for Apple silicon (goodmai/basalt; the CUDA engine of the same name is another one). A multi-model engine holds several loaded models in one engine instance; a one-model engine has one engine instance per loaded model. ModelHarbor reads engine state (which models are loaded) to enforce guards.
_Avoid_: "engine" for one running process (that is an engine instance)

**Engine instance**:
One running process of an engine.

**Engine support**:
Whether an artifact works with an engine type, in one of four states. **Incompatible**: the user set the type to Denied, and nothing else does. **Verified**: an engine of that type reported this exact artifact loaded. **Compatible**: the user set the type to Allowed, or its registry entry names it or, when that names none, the type is its format's default. **Unknown**: nothing is known, which does not mean unusable. The first that applies wins.
A linked DFlash2 draft makes a model compatible with Splash, and Splash is never verified or compatible for one without it.
An engine a model is made for, such as Basalt, is recorded here.
_Avoid_: a tag or a model type for the engine a model is made for, "supported" for one of the states, "verified" alone here (a copy is verified by its hashes)

**Engine profile**:
The load settings the front door uses for one model on one engine, such as context length, whether drafting is on and how many requests run at once. Kept in the front door, by a workload or as a model's default. ModelHarbor only says which drafts match.
_Avoid_: "engine profile" for what an engine is set up to serve on its own (say the engine is configured to serve the artifact)

**Resident**:
A mark in an engine profile: the front door keeps the model loaded and never unloads it to make room or for idleness.
_Avoid_: "pinned" for this (pinned is a storage policy: the copy stays on the serving tier, loaded or not)

**Front door**:
The service on the inference host that receives model requests, picks the engine, has the model made ready, loads it and forwards the request. It owns the workloads and decides which loaded models leave memory. A separate project from ModelHarbor, which it can ask which models exist and to make an artifact ready.
_Avoid_: "gateway" for this (the LLM gateway routes between the front door and cloud providers), "proxy"

**ModelKnots**:
The app that measures how fast the models are and keeps the results. A separate project from ModelHarbor, which only reads from it. A request of its tests is not a use of the model.
_Avoid_: "benchmark" for a model's use, or for ModelHarbor's own records (it has none)

**LLM gateway**:
The OpenAI-compatible router clients use to reach the engines and any cloud providers (for example Manifest or LiteLLM). Example: `http://gateway.example.lan:4000/v1`. ModelHarbor's own LLM calls go through it as an ordinary client.

**Assistant**:
ModelHarbor's LLM features: summarize a model card, recommend a variant for the hardware, turn a plain-language search into filters, explain a proposal. The assistant only reads and suggests; it never approves or executes an action.

**Playground**:
A chat screen in ModelHarbor for trying a model on the inference host before a workload points to it.
_Avoid_: "chat" alone (clients chat through workloads, not the playground)
