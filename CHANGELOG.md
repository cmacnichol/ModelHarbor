# Changelog

What each release of ModelHarbor contains, for the people who use it. Terms are used as [CONTEXT.md](CONTEXT.md) defines them. Decisions and the full history are in [docs/plan.md](docs/plan.md). How a release is made: [docs/releasing.md](docs/releasing.md).

## Unreleased

This will be 1.0.0, the first release. Versions 1.0.0rc1, 1.0.0rc2, 1.0.0rc3, 1.0.0rc4, 1.0.0rc5, 1.0.0rc6 and 1.0.0rc7 are candidates for it, tagged to be tried first. ModelHarbor is meant for one person running local models on a self-hosted setup: one inference host, optional network storage, and any number of machines that hold model files.

### Find and download models

- Search Hugging Face by text, format (MLX, GGUF, Safetensors), model type and size, and sort the results. Repositories of one author that hold the same model in another quantization or format show as one model.
- Read the model card and see each variant with its size and whether it fits the memory of your inference host. A video model gets no such verdict, because its size does not show the memory it needs.
- Models for sound show as **Speech** (text to speech), **Transcription** (speech to text) or **Audio** (music and the rest), also most of those whose repository names no task, and can be searched for by each type. The update check corrects models already in the library.
- Search results and the model page say which engine a speech or transcription model is made for, such as CrispASR, when one is known. They also say when a speech model needs a codec or may need more files, and when a repository holds only a codec or voice file and no model.
- When a GGUF repository also holds the original safetensors model, that can be picked too. It is never the one suggested.
- Download a variant to the tier you choose. It is locked to an exact commit, every file is checked before it is used, and a failed download goes on from what it already has.
- When a download would fetch several separate model files, the model page says so first, with their number and total size. They can be parts of one model or different models that share a quantization.
- Download says which model files it adds to a model you already have, and can add them at the same commit.
- Complete models whose names contain PLE or engram are shown, and so are models published without their table (`no-ple-…`), with the tables to choose from.
- Models with a large per-layer embedding (engram) table, such as Qwen4, show their size in memory beside the size on disk. The fit and the best fit go by it, for llama.cpp.
- For models with projectors or companion tables, choose the one to download with them.
- The model page reads a projector's header to decide on **Vision**: audio-only models do not show it, and audio models that also see do. When a repository has different projectors, the picker says whether each is for images or sound and starts on the one that reads most, images before sound.
- A model [Splash](https://github.com/incoai/splash) has a DFlash2 draft for gets that draft downloaded with it, and the front door can use it. **Get Splash draft** in the Library adds it to a model you already have.
- Downloading a Qwen3-TTS, Breeze TTS 2, Orpheus or Zonos model for CrispASR brings the codec it needs and links it, in one click. The form shows the codec with its size, and a codec the library has is used again. **Get codec** in the Library does the same for a model that is already there. A model whose codec is missing is not offered to the front door.
- Link a codec or a voice file to the GGUF speech models that use it, in the Library or through MCP. It is stored once, moves with them, and is no longer a model of its own. A model with a codec is offered only to a front door that knows codecs; the page says so before you link.
- See which models are drafts and correct that mark. Link a draft to the model it belongs to, or unlink it. A draft is not offered to the front door as a model of its own.

### Keep a library

- See every model with its exact revision, its copies on every tier, its usage, and what it needs to serve (drafts, projectors).
- Filter and sort the list. Add your own notes and tags.
- See who published each model in a sortable **Author** column, and in Model details when the model was added to the library and last updated.
- Set for each model which engine types are **Allowed** or **Denied**, or leave them **Not set**. The page says how the front door picks between several allowed ones.
- Image models for MLX, and the video models `mlx-serve` can read (LTX-Video and MiniMax-H3), name `mlx-serve` as their engine. Other MLX video models name none, instead of oMLX, which makes no videos. The update check corrects models added earlier.
- Models for speech, transcription and audio name an engine only when that engine knows the model's family, instead of always oMLX or llama-server. The update check corrects models added earlier, and an engine type you set stays.
- CrispASR is an engine type. GGUF speech and transcription models made for it name it by themselves. Ming-3.0-tts and Nemotron 3 Diarization name the engines that know them.
- See why a model is not offered to the front door, and select several models to set them to **Automatic** in one step, after a preview of what that would copy and remove.
- Follow one model's transfers in the Library's side panel, or all of them.
- Scan a tier for model files that are already there, match them to their source, and import them without downloading again.
- See when the source has a newer revision and update to it. An update replaces the older files on every tier that holds them. **Hold revision** keeps a model at its commit.
- Updates of a GGUF model follow the model files it has, also when one is renamed on the source. Another model file the source adds under the same quantization is not downloaded by itself; the Library and the model page name it with its size. A file that is gone from the source is reported, and its copies stay.
- Files an earlier version left out of a model, such as a tokenizer's `merges.txt`, are found by the update check and added to every copy by the update rule. Only those files are transferred, and the model stays available meanwhile.
- Remove a model with all its copies, after a preview and after typing its name. It stays listed as removed, so it can be downloaded again under the same name. **Protected** marks a model that cannot be downloaded again and blocks its removal.

### Move models between storage tiers

- Define up to ten tiers, from the fast disk the engines read to an archive, each with a role, a budget and an agent that does its file work.
- Assign a model to a tier and the copies follow in the background, or leave it automatic. Assigned to a colder tier, its hotter copies go only after the new copy is verified. A model moved off the serving tier takes its draft along when no other model there needs it.
- With an archive tier, every model is meant to keep a copy there: a download makes one, and for other models it is proposed.
- ModelHarbor does not remove or replace a copy on the serving tier while a listed engine uses it, and the last verified copy goes only when you remove the model, with one exception: an older revision's copy that no update will replace is removed once the newer revision is verified on the archive tier, unless you hold or protect the older one. An engine you do not list is not seen, and the pages warn when none is.
- An update of a draft, projector or codec waits while an engine that does not report its dependencies has a model using it loaded.
- Follow, cancel and retry transfers, and see how many were done, how large they were and how fast.
- See the measured free space of every tier, with a warning on every page when a drive is nearly full.
- A transfer that fails for a temporary reason (the network, a timeout, a busy source or an agent that stops reporting) is tried again by itself, up to 3 times with longer waits. Transfers says when, and you can retry at once or cancel.

### Decide what happens on its own

- Five automation rules: bring a model that is used often to the serving tier, take one off that is idle or that is in the way when space runs short, make missing archive copies, and apply updates. Each is off, proposes, or runs automatically.
- All of them start by proposing, except updates, which are **applied automatically** unless you hold the model or turn the rule down in Settings. An embedding model's update always waits for your approval, because a new revision can make existing indexes useless.
- Limit automatic housekeeping to a time window.

### Run agents on your machines

- A host agent for macOS, Windows and Linux does the file work on the machine that holds the files and reports free space, access and engines. It only connects out to the service. Service definitions for all three systems are included, and the Agents page lists the models each has loaded and shows how to install one.
- On macOS and Linux, an agent measures once by itself how fast the drive under each tier reads, while nothing else uses the host. For that it writes a test file of 4 GB and deletes it again. The Agents page and the HTTP API show the figure, or why there is none, such as for a network share.
- The service has a built-in local agent for its own machine, so one installation without host agents is enough to start.
- A tier has a marker file, so a share that is not mounted is not mistaken for an empty tier.
- When a tier's drive or share was replaced or erased, **Storage replaced** on the Tiers page shows which models have no other copy and what will be copied back, then marks the lost copies missing so the models are put back. It deletes no file.
- Host agents have to speak protocol 5: [which agents work with which service](docs/releasing.md#which-agents-work-with-which-service).

### See what the engines use

- Agents read which models `llama-server`, llama-swap, LM Studio, oMLX, Splash, Basalt and mlx-serve have loaded or are set up to serve, and count how much each is used. Prompts and responses are never recorded.
- The Engines page says when oMLX has not listed a new copy after looking again. It does not wait for a model oMLX cannot list, one with no `config.json` at the top, such as some image models.
- [Berth](https://github.com/cmacnichol/Berth), a separate front door for model requests, can ask which models exist, with the context length and model type each states, and have one brought to the serving tier. ModelHarbor guards the models its workloads point to and, with a Berth that counts its requests, records them as that model's use. A request for a model that is being updated waits for the update, with a Berth that supports it, instead of being refused. An MLX model in a folder of its repository is offered too, before it is on the serving tier, when the agent there can make it visible to oMLX.
- The engines a Berth runs are read through Berth (1.0.0rc2 or later), and the Engines page lists them under it. Each request is counted once, from Berth's counts; requests sent straight to such an engine are not counted. A model loaded past Berth is still protected, and while Berth cannot say what an engine has loaded, changes on the serving tier wait. This needs a new agent and service.
- The front door is told how much memory each token of context takes, where the model's architecture is known, and how much of a model llama.cpp reads from the drive instead of keeping it in memory.
- The front door is never given a codec, voice file, companion table or test file as the model. A GGUF model with several separate model files, such as two builds of one quantization, or with a numbered part missing, is not offered, and the Library says why. Entries keep their files.
- Split builds (a GGUF model with its companion table in a file of its own) are offered to a Berth that knows the role `ple`. Until then the Library says why they are not listed.
- With llama-swap, `modelharbor-agent ready` brings a model to the serving tier before its engine starts.
- With [ModelKnots](https://github.com/cmacnichol/ModelKnots), a separate program that measures models, a model's page shows the latest measured speeds, and the requests of its tests do not count as use.
- The Engines page shows the address clients use as you typed it in an engine's settings. For an engine behind Berth it shows Berth's.

### Use it from other programs

- An HTTP API for everything the pages do, described at `/docs` of the running service.
- An MCP server (`modelharbor-mcp`) that lets a model read the library, the tier and agent warnings, the automation modes and what Evaluate would propose, and ask for a move, automatic placement or a download. A move or automatic placement waits for your approval by default and a download always does. It can withdraw a request of its own that still waits. It can set which engine types a model works with, write notes and tags, set Hold revision and Protected (never clear them) and check for updates, all applied at once. It has no tool that removes a model or approves a transfer.
- An optional assistant that uses your own OpenAI-compatible provider to summarize model cards, recommend a variant, turn plain language into a search and explain a proposal. It only suggests. Your notes and tags can be kept from it, and from MCP clients, in Settings.

### Install and run it

- One Python package with the service, the agent and the MCP server, and a Dockerfile for one image with all three. SQLite by default, PostgreSQL as an option. The image's health check does not fail while the database is away, so an orchestrator does not restart the service for it.
- An upgrade brings the database up to date at the first start, or changes nothing and says why. A database that a newer version has used is refused instead of misread. Upgrades from every earlier build are covered except the first two of 2026-12-10.
- A [guide](docs/guides/backup.md) to back up and restore the database and to go back to an earlier build, and a command that copies an SQLite database to PostgreSQL.
- ModelHarbor has its own icon, a harbor wall around a model, in the browser tab and the sidebar.
- The service listens on the local machine only by default, and refuses any other address unless an admin token is set or a reverse proxy with single sign-on is declared. It answers only to host names you list in `allowed_hosts`, and refuses changes that another website sends through your browser ([README](README.md#security)). Each agent has its own token, which you can replace or revoke.
- People can sign in with an OpenID Connect provider, such as Authentik, instead of typing the admin token. Members of one group you name may change things; programs keep using the token ([README](README.md#sign-in)).
- The service, the agent and the MCP server say which version and commit they were built from: with `--version`, in `GET /api/health` and on the Agents page.
- The sidebar shows the version the service runs and a link to the repository on every page. With **Release check** switched on in Settings (off by default), the service looks once a week for a newer ModelHarbor and shows its version and a link there. It only tells you, and never installs anything.

### Known limits

- One inference host and one serving tier.
- No user accounts or roles. With neither an admin token nor sign-in, whoever reaches the service can use all of it. Reads stay open even with them.
- Hugging Face is the only source, and gated repositories are untested.
- An update transfers only the files that changed, and needs room only for those. This was tested on local folders, not yet on a network share; an older agent still transfers every file.
- Free space is measured and shown, but the rule that makes room on the serving tier counts the budget you set, not the drive.
- The read speed of a drive is measured on Linux and macOS. On Windows there is none.
- On macOS, recovery from a network share that stops answering during a transfer is not verified. On Linux it is, but a copy that was writing can stay stuck until the share is back, and then starts over by itself.
- The Berth connection was tested with real engines on macOS, and with a stand-in engine on Windows. The adapter for Basalt was tested with version 0.24.0 on macOS, without an API key, and the one for mlx-serve with image generation, not with an image edit or an embedding request.
- Sign-in was tested with Authentik only, and not yet behind a reverse proxy with https.

What is verified on which system: [docs/plan.md](docs/plan.md), "Phases" and "Still unverified".
