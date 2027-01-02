# Model browser

The Discover screen, modelled on LM Studio's model search (Discover tab, `Ctrl/Cmd+Shift+M`).

## What we take from LM Studio

| LM Studio | ModelHarbor |
|---|---|
| One search box over Hugging Face; results update as you type | Debounced search (300 ms) against `GET /api/sources/hf/models` |
| Clicking a result opens the model's page | **Model detail page** at `#model/<owner>/<repo>` (see below); **← Results** returns to the search, which keeps its text, filters and scroll position |
| Result row: name, author, download and like counts, last updated, format badge | Same, plus format badges from repo tags and the [model type](#model-type) badge |
| Format toggle (GGUF / MLX) | Format filter: MLX, GGUF and Safetensors can be on together (a model with any of them shows); MLX and GGUF default on; **Any** turns the filter off. The Hub's tag filter means "all of", so the source runs one search per format and merges them: re-sorted for downloads, likes and updated, interleaved for best match and trending |
| — | **Size limit** ("Under … GB"): only repositories with a variant of at most that size; each result shows its smallest variant. Sizes are read per repository (`model_info`), in result order and only until enough results qualify, so a limit makes the search slower. The limit is applied before the result count is cut, across every format's results. A variant counts only when every one of its files has a known size; a repository with no such variant, or whose sizes cannot be read, is left out. In a family, only the members under the limit are listed |
| — | **Model type** filter: one type at a time, **Any type** by default ([Filtering by model type](#filtering-by-model-type)) |
| Sort by best match, most downloads, most likes, recently updated | Same sort options |
| Model card (README) rendered on the model page | Rendered Markdown with tables, with a **Summarize** button (assistant) |
| "Download options" list: one row per quantization with size and a full-GPU-offload hint | **Variants** list: GGUF quantizations (shards grouped) or the whole MLX repo; size; fit badge for the inference host; "Recommend" (assistant) picks one |
| Staff picks | Later: curated collections from `config/harbor.yml` |
| Download button | **Download**: adds the variant to the registry, resolves the lock and starts the download at once, to the tier the user picks (see "Download") |

## Model families

Many publishers put one model in several repositories: one per quantization (`<name>-4bit`, `<name>-8bit`) or one per format and packaging (`<name>`, `<name>-GGUF`, `<name>-MLX`). Repositories by the same author that are the same model in another quantization, format or packaging form one **family**. Two rules say which family a repository belongs to:

1. **Declared base.** A repository that declares a repository of the same author as the model it is a quantization of (the Hub tag `base_model:quantized:<repo>`, which GGUF, MLX and other conversions carry) belongs to that repository's family, whatever its name.
2. **Name.** A repository that declares no such base is grouped by name: names that differ only in a quantization suffix (`4bit`…`8bit`, `bf16`, `fp16`, `mxfp4`, `mxfp8`, `nvfp4`, with an optional `DWQ`) are one family. The same suffix is removed from a declared base's name, so both rules name one family.

Repositories of different authors never share a family, so a conversion published by someone else stays a model of its own. Neither does a fine-tune, an adapter or a merge (`base_model:finetune:`, `adapter:`, `merge:`): those are other models. A declaration is followed one step: a repository declaring a base that itself declares another base is in the first one's family.

- Search results show one entry per family, named after the family, with a badge per format and a chip per quantization named in a repository's name. Downloads are summed. The fold reads the tags the search results carry and costs no request.
- The model page lists the variants of every repository in the family as download options, smallest first, and marks the best fit across all of them. It lists the same repositories whichever of them was opened. Each variant keeps its own repository and commit, so the registry entry it prepares names the right one, and its id (`<repo>#<key>`) is unique on the page. Two repositories can hold the same quantization, so on a family page each option also says which repository it is from: what the repository's name adds to the family's (`GGUF`, `RCO-Imatrix-GGUF`), or the format for the base repository.
- The header, model card and details come from the repository that was opened, except the commit: on a family page the header shows the commit of the selected variant's repository. A page opened at a pinned revision shows that repository alone.
- Finding the family costs two list requests, whatever its size: the author's repositories that declare the base, and the author's repositories named like the family (the list carries each one's tags). A repository that neither declares the base nor carries the family's name is not found.
- At most 11 siblings are loaded, one request each. A larger family shows its first 12 repositories by name, the last of them giving way to the opened repository when it is not among them, so every member's page shows the same ones and the rest are reached only by opening them. A sibling that fails to load is left out.

## Model detail page

One page per model family (usually one source repository), with a link that can be shared or bookmarked.

| Part | Shows |
|---|---|
| Header | Name, author, format badges, the [model type](#model-type) badge, capability badges (**Vision**, **Tool use**, **Reasoning**, **Embedding**), gated and in-library badges, downloads, likes, last update, the commit a lock would pin |
| Download options | One row per variant: quantization, size, fit badge, **best fit** (the largest variant that fits the memory budget, selected when the page opens), **in library**, projector, drafter or companion table dependency. Selecting a split build shows a **Companion table** choice ("Variant parsing"); its row, size, fit and file list count the table chosen. A variant of a repository with several vision projectors shows a **Projector** choice in the same way. On mixed-format pages each format has an independently collapsible section with its count, smallest first. The selected and best-fit sections open initially (otherwise the first), and collapsed headers flag the selection and best fit. Opening a section never selects a variant. Within each section lists of more than eight fold to the usual quantizations, selection, best fit and Library entries until "Show all", showing the smallest if none qualify. Selecting a row shows the download form and its files; **Ask the assistant** picks one. A variant in the Library is marked **note** when its artifact has one, and selecting it shows that note as plain text under the download form, where it is edited, saved and cleared as in the Library (same editor, same 4,000-character limit and errors). A variant not in the Library has no note control. The model page deals with the current artifact of the variant only; a superseded artifact's note is read in the Library |
| Model card | The README, with **Summarize**. The Library's **Model card** link opens the page here ("Opening a model's card from the Library") |
| Details | Parameters, architecture, context length, format, the source's raw task, license, languages, base model, published and updated dates. A fact the source does not state is left out |
| In your library | Each catalog artifact from this repository: alias, quantization, size, assigned tier, copies per tier, and a note when the update check found an update ([tiering.md](tiering.md), "Updates"). A model removed from the library is listed with a **removed** (or **removing**) badge, and its variant in Download options carries the same badge instead of **in library**; the header's in-library badge and the Discover results leave it out |

Capabilities are read from repo metadata (pipeline tag, tags, a projector file, and the chat template for tool calls and thinking), so they are hints, not guarantees. A projector file means **Vision**, except in a model of the type Speech, Transcription or Audio or with the task `audio-text-to-text`: llama.cpp keeps their sound encoder or decoder in an `mmproj` file too, so for them the file alone does not (issue 455); the task, or a source tag `vision` or `multimodal`, does.

Unless the repository says itself that the model sees (the task `image-text-to-text` or `visual-question-answering`, or such a source tag), or the model is of the type Speech, Transcription or Audio, the model page asks the projector itself: the first 64 KiB of the file, whose header says whether it holds an encoder for images (`clip.has_vision_encoder`) or for sound (`clip.has_audio_encoder`, `clip.has_gen_audio_encoder`). An encoder for images adds Vision when it is missing; one for sound only removes it (issue 467). The file is read once, whatever number of precisions the projector has. A repository with several different projectors has each of them read, which also decides the one selected first ("Variant parsing"): one for images adds Vision, and Vision goes only when every one was read and is for sound.

A model page reads at most 4 projectors, those of its own repository first. The model page, the MCP tool `get_source_model` and the assistant make these requests, never a search, a download or the update check. A header that cannot be read (a gated repository, a timeout, a rate limit) leaves Vision as it was and never fails the page; after the first error no other is read.

## Model type

Search results, the model page and the Library show a **model type**: what the model produces. It is a hint from the source, not the registry's `role`, a capability or one of the user's tags. The mapping is pure (`sources/model_type.py`):

| Type | Source tasks |
|---|---|
| Text | `text-generation`, `image-text-to-text`, `any-to-any`, `audio-text-to-text`, `video-text-to-text`, `visual-question-answering`, `document-question-answering`, `image-to-text`, `translation`, `summarization`, `question-answering` |
| Embedding | `feature-extraction`, `sentence-similarity`, `image-feature-extraction` |
| Reranker | `text-ranking`; also `text-classification` and the Embedding tasks when the repository's name (or its base model's, when the task is the base's) says it is a reranker |
| Image | `text-to-image`, `image-to-image`, `image-text-to-image`, `unconditional-image-generation` |
| Video | `text-to-video`, `image-to-video`, `image-text-to-video`, `video-to-video` |
| Speech | `text-to-speech` |
| Transcription | `automatic-speech-recognition` |
| Audio | every other task for sound: `text-to-audio` (music), `audio-to-audio`, `audio-classification`, `voice-activity-detection` |
| Other | any other task |
| Unknown | no task found |

The task is read in this order:

1. The repository's task field (`pipeline_tag`).
2. A task name among its source tags: the first with a type of its own, else the first other task. `reinforcement-learning` and `robotics` do not count there, since models of every kind carry them as a topic. When there is none, the library `mlx-audio`, as the repository's library or a source tag (issue 455): the type is then Speech or Transcription when one of the source tags is the `model_type` of such a model (the Hub adds it as a tag), else Audio.
3. On the model page, for the MCP tool `get_source_model` and in the Library: the `model_type` in the repository's `config.json`, when it is that of a known video model (issue 436): `AudioVideo` (LTX-Video), `minimax_h3`, `ti2v` (Wan 2.2) or `cogvideox-fun-inpaint`. The type is then Video. It comes with the repository's metadata and costs no request.
4. In the same places: that `model_type`, or for GGUF the architecture the source read from the files, when it is that of a known Speech, Transcription or Audio model (issue 455; `SOUND_CONFIGS` in `sources/model_type.py`), however it is punctuated: `whisper`, `qwen3_tts`, `qwen3-tts`, `kokoro` and others. Names chat models share, which conversions of audio models also carry (`qwen3`, `qwen3vl`, `llama`, `dense`, `mimo`), say nothing.
5. In the same places: the first two for the base model the card names (the first, when it names several), whoever published it. This costs one request, made only when the repository itself gives no type. It is followed one step. A base that cannot be read leaves the type Unknown and never fails the page. The read gives up after a 10-second timeout and does not wait out a rate limit.

Search results use the first two, so the type costs a search no request. A model known only by its config or architecture therefore has no badge in the results and is not found by the filter. A family in the results shows the type of its best-ranked member that has one, and no badge when it is Unknown. The model page reads the type of the repository that was opened, as the rest of its header, and says **Unknown type** when there is none. The API returns it as `model_type` on the model summary.

**In the Library** (issue 285) the type is recorded with the artifact (`Artifact.model_type`, written through `catalog/artifact_type.py`). Download, a download request, Update and an import matched to a source commit record it, and the regular update check ([tiering.md](tiering.md), "Update check") fills it in for models already there. In order:

1. The type the repository gives itself, by its task, its library, its config or its architecture; a different one replaces the recorded type.
2. The type already recorded, except `audio`: that was one type for every model for sound until issue 455 split it, so the base model is asked again and `audio` stays when it says no more. So a source that cannot be read, or names no task any more, never clears it. A new revision, and a commit added as a new alias, start with the type of the artifact they continue.
3. The base model's task, as above: read only when neither of the first two gives a type, and at most once per repository in one check. A read that fails does not fail the check or the request.

The column is empty while no source read has settled the type (never checked, the base could not be read, or a local artifact) and holds `unknown` when the source was read and names no type. The API and the MCP tools `list_models` and `get_model` return `unknown` for both. The Library shows a known type as a badge on the model's row, and the inspector says **Unknown** when there is none. Superseded and removed artifacts are not checked, so one that had no type keeps none. One decision about copies reads the type: with the `update` rule on automatic, an embedding model's update waits for the user, and an empty type is settled first ([tiering.md](tiering.md), "Embedding models ask first"). One about engines does too: an image or video model has no default engine except as GGUF, and a Speech, Transcription or Audio model has none ([host-agent.md](host-agent.md#engine-support)). Otherwise it is for display: no storage policy, guard or policy engine proposal reads it. The user cannot set it.

The reranker name rule covers the Embedding tasks because many GGUF rerankers have an empty task field and only the source tag `feature-extraction` (65 of 548 sampled repositories with "rerank" in the name, checked on Hugging Face 2026-12-23; decided by the project owner the same day). It does not cover any other task, or a repository without one.

### Filtering by model type

Discover searches for one type at a time (`type` on `GET /api/sources/hf/models`): Text, Embedding, Reranker, Image, Video, Speech, Transcription or Audio. It combines with the search text, formats, sort and size limit. **Any type**, the default, sends the same requests as a search without the filter. Other and Unknown are not offered, since no search finds them.

The Hub matches one task per search (checked 2026-12-23), so a type runs one search per task and format, up to eight at once. The task is asked for as a source tag, which also finds repositories that name it only there. The tasks are those of the table above:

| Type | Searches per format | With the default MLX and GGUF | With all three formats |
|---|---|---|---|
| Text | 11 | 22 | 33 |
| Embedding | 3 | 6 | 9 |
| Reranker | 5: `text-ranking`, then `text-classification` and the three Embedding tasks with the word `rerank` added to the search text | 10 | 15 |
| Image, Video | 4 | 8 | 12 |
| Speech, Transcription | 2: its task and the source tag `mlx-audio` | 4 | 6 |
| Audio | 5: its four tasks and the source tag `mlx-audio` | 10 | 15 |

- So a search sends at most 33 list requests. Hugging Face allowed 500 API requests in five minutes without a token on 2026-12-23. The page therefore waits a second after the last keystroke while a type is chosen, instead of 0.3 s.
- Each search reads the first 100 repositories. The results are merged, each repository once, and sorted by the field the Hub sorts by; for best match that is the trending score, its default order.
- **The badge's mapping decides what is listed**, not the task searched for. A repository whose task field says another type is dropped, so a reranker with an embedding task is under Reranker and not under Embedding. In a family, only the members of that type are listed.
- The size limit applies after the merge and before the result count is cut, as without a type. At most the first 120 repositories of the type have their sizes read (one request each), so a low limit can show fewer results than exist.
- A repository that names no task, in its task field or its source tags, cannot be found this way (but for the `mlx-audio` tag), and the page says so while a type is chosen. The base model is not asked.
- The MCP tool `search_models` takes the same `type`, `any` by default, with the same limits; its description tells the client about them.
- The assistant's plain-language search suggests no type: confirming its filters sets the type back to Any.

## Download

Selecting a variant shows a form: **Alias** (suggested from the repository name and quantization), **Download to** (the tier the files land on), **Then keep it on** (the tier assignment, default Automatic) and a personal-use checkbox. It shows the size against the tier's free budget.

A Download click and a download request both use the repository name returned by the source when only letter case differs. The variant must belong to that repository, even when siblings share its variant key. A different repository name is refused with the name returned by the source. Distinct repositories whose folders differ only in case still follow the [folder clash rule](tiering.md#portable-filenames).

`POST /api/downloads` does three things in one request and fetches no weights:

1. **Registry entry.** A variant is identified by repository, format and quantization, and has one alias. When the source labels an artifact's files with another format than the Library records, the variant is still that artifact, here and on the page ([tiering.md](tiering.md), "Update check", "Which variant"); the entry keeps the format it has.
   - Not in the registry: a new artifact under the alias. A taken alias is refused.
   - In the registry at this commit: that artifact is used, so an imported entry with no copies can be downloaded, and one with a copy can be downloaded to another tier.
   - **Removed** from the library (Remove model): downloading the variant again restores the entry under its alias, with its lock, note and tags, at this commit; at another commit the rules below apply. The Library's **Download again** opens this page at the removed model's commit with its variant selected (`#model/<owner>/<repo>?revision=<commit>&format=<format>&quantization=<label>`), so the click on Download restores that same entry; opening the page downloads nothing. Refused while the removal still has copies to delete. Rules: [tiering.md](tiering.md), "Removing a model".
   - In the registry at another commit: the alias moves to a new artifact and the old one is superseded. The new artifact starts with a copy of the old one's note, tags and [incompatible engine types](host-agent.md#engine-support); the superseded artifact keeps its own, read-only, so a later edit changes only the current one. The same holds wherever an alias moves to a newer revision (Import of a found model, a registry import). A new artifact that supersedes nothing starts without a note or a tag.
   - In the registry at another commit, not held or removed, the download is an **update**: the button reads **Update**, and the form says which commit it replaces, that the new files replace the old ones once they verify on the tiers the update reaches (the destination, the assigned tier and the archive tier), which tiers keep the older revision until the new one is copied there or a rule removes them, that an in-use model waits, and that Hold revision keeps the older one. "A newer revision is on the source" in the library box says the same in short.
   - In the registry at another commit, and **held** (Hold revision ticked in the Library): refused, and nothing is queued. The panel says which alias is held at which commit and offers **Add as a new alias**, with an alias field (proposed: `<held alias>-<first 8 characters of the commit>`, then `-2`, `-3` while taken). That adds the commit as a second entry of the variant, downloaded into its own folder (`hf/<owner>/<repo>@<short commit>`); the held artifact and its copies stay as they are. With a held entry, "A newer revision is on the source" says the model is not updated in place. Rules: [tiering.md](tiering.md), "Held revisions".
2. **Lock.** The commit and every file's size and sha256 come from the source. The one projector chosen for the variant is part of the artifact's file list, and so is the companion table chosen for a split build. Small files the source does not hash are verified by size, and the agent records the sha256 it computes.
3. **Download job.** A transfer job with the operation `download` and no source tier. The copy on the destination tier is `transferring` until the job ends.

Rules:

| Rule | Behaviour |
|---|---|
| Destination | Any tier, the archive tier included. Default: the hottest ready tier, or the serving tier when no tier is ready (`GET /api/downloads/options`) |
| Assignment | Stored on the artifact. Its transfers are queued by the usual assignment rules once the downloaded copy is verified. The page sends an assignment only when the user changes "Then keep it on"; an artifact with no verified copy yet downloaded to the archive tier, with none sent, starts assigned to it (the page preselects that), and an artifact that has one keeps its assignment |
| Archive copy | With an archive tier, a download to any other tier is followed by a copy to the archive tier once it verifies, approved by the same click ([tiering.md](tiering.md), rule 9). The model is usable before that copy is done, and the Library shows "not archived yet" until it is. Cancelling the download, or that copy, withdraws the approval; the `archive` automation rule then proposes the copy by its own mode |
| Budget | A download larger than the room under the tier's high-water mark stays queued with the reason and starts when there is room. On the archive tier the room is the same as for copies there: up to its budget and the free space an agent reports ([tiering.md](tiering.md), "Archive space") |
| Agent | Only an agent that works on the destination tier runs the job. Without one it stays queued and the page says so. Today that is the local agent only, on tiers that have Local agent ticked on the Tiers page |
| Staging | `<tier root>/<downloads.staging_dir>/job<id>` (default `.modelharbor-staging`): on the tier's filesystem, outside the folders engines read |
| Verify | Each file is checked against the lock as it arrives. Files reach the tier only after all of them pass, by rename |
| Failure | The job fails and names the file; the copy is `partial`; staging is kept, and Retry fetches only what is missing. A temporary failure is retried by itself ([tiering.md](tiering.md#automatic-retries)) |
| Cancel | Allowed while queued, running or failed. The copy record goes; the agent deletes staging. A cancel that arrives while the verified files are being renamed into the tier is too late: the download finishes |
| Duplicates | A second download of an artifact that is downloading, or to a tier with a verified copy, is refused |
| Companion table | A split build ("Variant parsing") is downloaded with exactly one table: `table` in the request is the path of one of the variant's `tables`. Without it the request is refused (`422`, naming the tables), and so is a path the variant does not offer, or any table for a variant that is not a split build. An entry locked at this commit with one table is not downloaded with another (`409`), a removed model's entry included, since it is restored with its lock; another commit follows the rules above, with the table the request names |
| Projector | A GGUF variant is downloaded with exactly one projector: `projector` in the request is the path of one of the variant's `projectors`. Left out, it is the default by file name ("Variant parsing"), which can be another than the page selects first, or for another commit of an entry locked with one, that same projector (`409` when that commit no longer has it). A commit with no projector at all is refused too (`409`), for an entry locked with one or several: hold the entry and add the commit as a new alias. A removed entry can come back at it. A path that is not one of them is refused (`422`, naming them). An entry locked at this commit is not downloaded with another one (`409`); one locked with several is given one in the Library ([tiering.md](tiering.md), "Choosing one projector") |
| Held | Another commit of a held entry is refused with the held alias and a proposed new alias (`409`, `detail.held`); `new_alias: true` adds it beside the held entry. The variant panel shows the entry at the variant's commit, else the one a new commit goes to |
| Token | The agent reads `HF_TOKEN` from its environment. A refusal fails the job with a message saying a token with access is needed |

The model page and the Transfers page both show progress, Cancel and Retry.

## Splash drafts

[Splash](https://github.com/incoai/splash) runs a fixed list of model families, each with a DFlash2 draft of its own. A download of a model in one of them, GGUF or MLX, brings that draft too (decided by the user, 2026-12-28): the click that approves the model approves the draft. The table is `FAMILIES` in `sources/splash.py`, from Splash's `install/families.py` at 1.9.3; look at it again with each version of Splash.

| Family | Draft |
|---|---|
| Qwen3.8-27B | `incoai/Qwen3.8-27B-DFlash2` |
| Qwen3.6-35B-A3B | `incoai/Qwen3.6-35B-A3B-DFlash2` |
| Qwen3.5-122B-A10B and Ornith-1.5-122B | `incoai/Ornith-1.5-122B-DFlash2` |
| Qwen3.8-Flash-Next | `incoai/Qwen3.8-Flash-Next-DFlash2` |
| Qwen4-35B-A3B | `incoai/Qwen4-35B-A3B-DFlash2` |
| Flint | `incoai/Flint-DFlash2` |
| Inkling-2-Mini | `incoai/Inkling-2-Mini-DFlash2` |
| Muse-Glimmer-1.5-30B | `meta-models/Muse-Glimmer-1.5-30B-assistant` |
| NemoChonk-Nano-95B-A7B | `tlwu/NemoChonk-Nano-95B-A7B-DFlash2` (licence "other": the Mistral 5 ecosystem licence) |

**Matching.** As Splash does, by the text model's `config.json`: its type, layer count, hidden size and vocabulary size, so a fine-tune of a family counts and a smaller distillation does not. Names and source tags are not used. Qwen3.5-27B, Qwen3.6-27B and Qwen3.5-35B-A3B have a family's exact shape but are not on Splash's list, so a model whose card names one of them as its base gets no draft (`NOT_LISTED`).

- MLX: the repository's own `config.json`; for a variant that is a build folder, that folder's.
- GGUF: the `config.json` of the base model the card names, followed through bases that hold none; a family's official repository is also known by its name when its config cannot be read. The file's architecture must be the family's. Qwen4-35B-A3B and Qwen3.8-Flash-Next share one (`qwen4exp`), so the base model's shape tells them apart. A GGUF repository that names no base model gets no draft.
- A model whose architecture is no family's costs no extra request.

**Linking and downloading** (`catalog/drafts.py`). After the model's download is queued, the draft is added as its draft dependency, with engines `splash`, and downloaded to the same tier unless the library already has a verified copy of it or a download of it is open. A proposed download of it to that tier is approved in place of a new one. A draft the library already has is used at the commit it is locked to; it updates like any other model. A removed one is restored. A model that already depends on a draft for Splash keeps that one. If the draft cannot be added (the source does not answer), the model's download goes on and the answer says why. Approving a [requested download](tiering.md#move-requests) does the same.

A model already in the library gets its draft with **Get Splash draft** in the Library (`POST /api/downloads/drafts`), or by downloading it to another tier. Import, registry import and updates look for no draft; a new revision keeps the draft the older one had. A registry import keeps a draft it did not name.

## Draft models

An artifact's **role** is model or draft (issues 445 to 448). A new entry from a download, a requested download or an import gets the role draft when it is one (`sources/draft_detect.py`):

- GGUF: every weight file is named as a draft ("Variant parsing").
- Anything else: the build's `config.json` declares a draft or speculator architecture (DFlash, DFlash2, Eagle3, DSpark, Gemma's assistant) or an MTP, DSpark or assistant model type. A DFlash2 draft Splash can load, so one that is not quantized (Muse Glimmer's `fractional_q4` excepted), also gets the engines `splash`.

One config is read, and a source that does not answer leaves the entry a model. A local import without a source has the file names only. An entry the library already had keeps its role: no update check, newer revision or later download changes it, and nothing was changed for entries from before this. The user corrects it in the Library (**Mark as draft**, **Not a draft**). A registry import sets the role its registry states.

**Linking** is in the model's inspector in the Library, under **Drafts** (`/api/catalog/artifacts/{id}/drafts`): it offers the drafts whose format works with the model's, GGUF with GGUF, other formats with each other, and a Splash draft also with a GGUF model. A linked draft is a dependency, so it follows the model's tier, and the click that links it approves the transfers that takes. Unlinking moves nothing; it is refused while the draft is in use. The role cannot change while a link depends on it. A registry import keeps a link made in ModelHarbor, unless it is to another entry of the registry and the registry names a draft of its own.

A draft is marked **draft** in the list, has the Library filter Draft, and is never offered to a front door as a model of its own ([host-agent.md](host-agent.md#front-door-hooks)).

## Codecs and voice files

Some speech models need a file from another repository: a codec, which turns their output into sound, and sometimes a ready-made voice file. Several models can share one. Each is an artifact of its own in the Library, linked by a download (below) or by the user (issue 471; `catalog/speech_files.py`) in the model's inspector under **Codec and voice** (`/api/catalog/artifacts/{id}/speech-files`), or through MCP (`list_speech_files`, `link_speech_file`, `unlink_speech_file`).

- **What can be linked**: to a GGUF model, a GGUF artifact that is no draft, needs no other file and whose lock has exactly one file that can be it. Files named as a codec or voice file come first, and any other model file is offered apart, since a name may say nothing. A model has at most one of each. The section is shown for a speech or audio model, and for another one when something is linked or the library has a file named as one.
- **A linked file is a dependency**: stored once, it follows the hottest of its models, leaves a tier or the library with the last of them, is in use while one of them is, and is no longer offered as a model. An update of either side keeps the link.
- **The front door has to know the codec.** One that did not name the role `codec` when it last asked is no longer offered a model with a linked codec, also when that model works there through a codec copied by hand. ModelHarbor says so before, and links only when told to go on (`anyway`). A voice file withholds nothing ([host-agent.md](host-agent.md#front-door-hooks), "Roles").
- **Approval.** The click that links approves the transfers it takes, as for a draft. A link from an MCP client that would change the file's assignment is refused, unless MCP move requests are set to automatic.
- **Unlinking** moves nothing. It is refused while the model is loaded, but not because a workload points to it, so that a wrong link can be undone.

Recordings of people are not managed here.

### The codec comes with the model

Built 2027-01-02 (issue 472; `catalog/codecs.py`, the table in `sources/speech_parts.py`). Downloading a GGUF speech model whose codec is in another repository brings that codec: the click on Download approves both, as does approving a [requested download](tiering.md#move-requests).

| Family, by the architecture in the file | Codec, the file CrispASR's own list names |
|---|---|
| Qwen3-TTS, Breeze TTS 2 | `cstr/qwen3-tts-tokenizer-12hz-GGUF`, `qwen3-tts-tokenizer-12hz.gguf` |
| Orpheus | `cstr/snac-24khz-GGUF`, `snac-24khz.gguf` |
| Zonos 0.1 | `cstr/dac-44khz-GGUF`, `dac-44khz-f16.gguf` |

The table was read in CrispASR 0.8.61's model list on 2027-01-02. ModelHarbor does not read that list when it runs; look at it again with each version. Chatterbox and CosyVoice 3 are left out, since they need more than one file. A variant with several models gets no codec.

- **Choice.** The download form shows the codec with its size. Another precision in the same repository can be chosen (`codec` in the request, one of `GET /api/downloads/codec`). A codec that is already in the library is used, and the form says so.
- **A codec the model has stays**, whoever linked it.
- **The link is made with the download**, and the codec goes to the same tier. If its download fails, the model stays in the Library. It is not offered to the front door before the codec has a verified copy.
- **If the codec cannot be added** (the source does not answer), the model's download goes on and the answer says why. The entry records that it needs a codec (`Artifact.sound_needs`) and is not offered until one is linked. **Get codec** in the Library tries again (`POST /api/downloads/codecs`).
- **An entry from before** is recognised by the update check and gets the same button. It stays offered without a codec, since it may work with one copied beside it by hand.
- **May need more files** is shown in the Library for a speech model for CrispASR of a family that is not known. It is offered all the same, and the remark goes once a codec or a voice file is linked.

An import or an update fetches no codec; an update keeps the link.

### Engine and codec labels

Built 2027-01-02 (issue 476; `sources/speech_parts.py`, `soundLabels.ts`). Discover says what is known of a variant before the download: on a search result, on each download option, and in words above Download. The labels are hints and block nothing. An MCP client gets the same as `engines`, `part` and `needs`. Where no engine is known, nothing is said (decided 2027-01-02): a label would read as "will not run".

| Label | When |
|---|---|
| for CrispASR (or another engine) | The [engine hint](host-agent.md#engine-support) names it |
| codec, not a model; voice file, not a model | Every GGUF file of the variant is one, by the names that keep them from the front door ([host-agent.md](host-agent.md#front-door-hooks), "Which file is the model") |
| needs a codec | A GGUF speech model for CrispASR of a family whose codec is in another repository, unless its own files hold one ([the table above](#the-codec-comes-with-the-model)) |
| may need more files | Any other GGUF speech model for CrispASR, unless its family is known to be a single file, such as F5-TTS, Pocket TTS or Supertonic |

**In the search results** only GGUF repositories are labelled. The source's list carries their architecture and file names, so the labels cost no further request; the configuration an MLX model is known by is not in it. A family's result has the engines of all its members.

## Repository author and dates

- **Repository author** is the owner part of the artifact's repository name (issue 420): the **Author** column of the model list, sortable like Alias and Size, and **Repository author** in Model details. A local artifact has no source and shows "—". The text box of [Filtering the Library](#filtering-the-library) finds an author because it matches the repository name. A list too narrow for the column (on a phone, or beside the inspector in a small window) leaves it to Model details.
- **Added to library** and **Last updated**, in Model details only (issue 421; decided by the project owner 2026-12-28). Both are the library's own dates and belong to the alias, so every revision of it shows the same two. No source is asked, and a source's publication dates stay on the model page. The API returns them as `added` and `updated` (`catalog/library_dates.py`).
  - **Added to library** is when the alias's first artifact was made. An update, and a removal and restore, keep it.
  - **Last updated** is when the alias moved to its current revision; a model never updated shows the date it was added. Revision changes are recorded since issue 222. For an earlier one, the current artifact's own date is used when it is the alias's newest artifact, as the one an update made is. Otherwise (the alias went back to a commit it had before, or newer artifacts were recorded beside the current one) the date is not known and shows "—".

## Updates in the Library

The update check and how an update is applied: [tiering.md](tiering.md), "Updates". In the Library:

- A current artifact with an update shows an **update** badge (title: the latest commit and the files that changed) and an **Update** button in the inspector. Update approves that one update: the download to the tier "Applying an update" names, and the copies that replace the older revision on every other tier. With the `update` rule automatic, the badge says the update is queued or waiting, with the reason, and the button is not shown.
- An embedding model's update never applies by itself ([tiering.md](tiering.md), "Embedding models ask first"). So its badge and **Update** button stay as with the rule on propose, the text says that it waits for the user's approval, and a warning beside the button says that indexes built with the older revision may have to be rebuilt. A model whose type the source has not settled is shown the same way, without the warning. The API says which updates these are (`update.asks_first`).
- A held artifact with an update shows the badge as **update held** and no button; its inspector says to untick Hold revision or add the commit as a new alias on the model page. A retired one shows **Update** (to the archive tier); the rule leaves it.
- A model that lacks files at its own commit ([tiering.md](tiering.md), "Files missing at the same commit") shows **files missing** instead, held or not, with the same **Update** button where one is shown, and names the files. No text calls it a newer revision. The model page says it too.
- A model whose variant has other model files on the source ([tiering.md](tiering.md), "An entry's own model files") shows **other version** when there is no update, and its detail row names them with their size. This is information only: no button, and it does not count as an update in the filter.
- A source error shows as a muted **not checked** badge with the reason, and so does a locked file that differs at the same commit.
- **Check now** in the Library header checks every artifact at once; the inspector has one for that artifact. The header shows when the last check ran. When the source limits requests, the message names the models that were not checked and how long the source asks to wait, when it says so; their badges and buttons stay as they were.

On the model page, "A newer revision is on the source" shows only when the update check found the variant's files changed (not when only the repository's commit moved), and Update in the download form approves the copies to every tier as above.

## Opening a model's card from the Library

The inspector's **Model card** link opens the selected model's page at the commit and variant the Library holds, for superseded and removed models too. It uses the address of Download again with `&show=card` added (`#model/<owner>/<repo>?revision=<commit>&format=<format>&quantization=<label>&show=card`).

- The page scrolls to the Model card section once the card has loaded, and holds it there while the parts above finish loading, until the user scrolls, clicks or presses a key.
- With no commit recorded, the address has no `revision` and the page opens the newest commit.
- Without `show`, or with a value other than `card`, the page opens at the top as before.
- Opening the page downloads nothing. The browser's Back button returns to the Library with its filters, sort and Show removed as they were.
- A local artifact has no source, so it has no link.

## Tags

The user groups models with **tags**, their own short labels (issues 252 to 255). They follow the rules of the note: only the user's own actions write them, and no trigger, agent, registry import or assistant does. An MCP client writes them for the user ([tiering.md](tiering.md), "Move requests"). What a newer revision and a restored model start with is in "Download" above. Tags belong to Library artifacts only: search results and found models have none.

- **On one model**: the inspector adds and removes tags, offering the ones in use while the user types; the row shows them. `PATCH /api/catalog/artifacts/{id}` takes `tags`, the whole list the model is to have. Changing tags changes no assignment and queues nothing.
- **Rules** (`catalog/tags.py`): a tag is trimmed, with inner white space as single spaces, and at most 40 characters; a model has at most 20. An empty or over-long tag, or one too many, is refused (`422`) with the reason and nothing changes. Tags compare ignoring case, and a tag already in use anywhere in the library keeps the spelling it has, so adding `Coding` where `coding` exists adds nothing new.
- **Superseded**: its tags are shown read-only, and the API refuses an edit (`409`).
- **Across the library**: **Rename or delete tags**, in the Tags filter, works on every artifact that carries the tag, superseded and removed ones included (`POST /api/catalog/tags/rename`, `DELETE /api/catalog/tags?tag=`). It is the only way a superseded artifact's tags change. Renaming to another tag's name merges the two, in that tag's spelling; renaming to the same name in other letter case changes the spelling. Deleting asks first and names the number of models; it removes no model. A Tags filter on the tag follows the rename, or is dropped.

What reads tags outside the Library: [tiering.md](tiering.md), "Move requests" (MCP), and "Tags in the assistant's context" below.

## Filtering the Library

The Library hides superseded artifacts by default. Select **Filters → Show superseded** to include them alongside current artifacts, or select **State → Superseded** to see only superseded artifacts. **Clear all** restores the default.

The quick views replace the state flags while keeping search and other filters. **All models** clears state flags. Use **Filters** to combine several states.

The Library narrows its table with the text box (alias, repository, note or a tag contains the text, ignoring case) and a **Filters** panel (issue 142). Within one filter a model matches any chosen value; across filters it must match every one.

| Filter | Matches |
|---|---|
| Format, Quantization | the artifact's format or quantization (the choices come from the library itself) |
| Model type | the artifact's [model type](#model-type) (the choices are the types in use). *Unknown* finds the models without one |
| On tier | a tier that holds a **verified** copy |
| Storage policy | pinned, nas-only, archived or cached |
| Tags | a tag the artifact carries, ignoring case (the choices are the tags in use). Clicking a tag on a row or in the inspector filters by that tag alone |
| Size (GB) | total size in decimal GB, from and to; a model of unknown size is left out while a bound is set |
| State | protected, in use, held, update available, superseded, removed: every chosen state must hold. *Removed* also lists removed models, as Show removed does |

Each active choice shows as a chip that removes only itself, with Clear all. Click the **Alias / Repository**, **Author** or **Size** column header to sort by it, and again to reverse it (size starts largest first), or use the sort menu, which also has last used and requests (30 d). The filters, the sort and Show removed (`showRemoved=1`) are kept in the page's address (`#library?format=gguf&tier=nas-flash&is=held&min=10&sort=size&desc=1`), so a view can be shared and survives a reload; an unknown or malformed part of it is ignored. Filtering runs in the browser on the list the page already holds, and the rules are a pure module (`frontend/src/libraryFilter.ts`, tested with `npm test`).

## Reaching the source

A source host can resolve to IPv6 addresses first on a machine where IPv6 does not route. Left alone, the HTTP client tries each IPv6 address for its whole connect timeout before an IPv4 one, so a search or a download waits minutes and says nothing. `agent/hubnet.py` checks first, for the service's reads and an agent's downloads alike:

- For a host with both kinds of address, a test connection over IPv6, at most 3 seconds, to its first two IPv6 addresses in turn. When neither connects and one of its first four IPv4 addresses does, requests to that host use IPv4. The answer is kept 10 minutes, then checked again, and the switch is logged once as a warning.
- When none of those addresses connects, the request fails without the long wait: Discover and a download's reason say the source did not answer, with "could not connect to <host> over IPv6 or IPv4".

A request that a proxy from the environment (`HTTPS_PROXY`, `ALL_PROXY`) carries still goes through that proxy, and its address family is not checked. Not covered: large files fetched through Xet, which uses its own client.

**Timeouts.** A request that names no timeout, which is every read of a search, a repository's details or a commit list, gets 10 seconds to connect and 30 seconds to read, through a proxy too. The read timeout is how long the source may be silent, not how long the whole answer may take. A request that names its own keeps it: the model card (30 seconds), a base model's type (10 seconds) and the files of a download, which are never cut off for taking long.

- A search, a repository's details or a commit list that times out fails after that one try: the source did not answer, and it timed out. It is never read as an answer about the repository, such as missing or gated. Searches and commit lists are still repeated after a server error and, where the caller waits, after a rate limit.
- Each repository can take one timeout, so a check of many repositories against a source that says nothing can take minutes.

## What we add

- **Library state on every result**: a result whose repository (or a family member) has a current artifact in the catalog names the tiers holding a `verified` copy, hottest first, or says it has no verified copy yet (`GET /api/catalog/lookup`).
- **Exact revision**: the variant panel shows the commit the lock would pin.
- **Dependencies**: one `mmproj` file is shown as the projector dependency of every GGUF variant, a build folder's `-mtp` folder as the drafter dependency of that build, the companion table chosen for a split build as its table dependency, and a Strata build's table and profile as its dependencies ("Variant parsing"). Speculative-decoding drafts are not shown in the browser (user decision, 2026-12-11); a model's [Splash draft](#splash-drafts) comes with its download.
- **License and gating**: license tag shown; gated repos flagged before anyone tries to download.
- **Plain-language search**: "a coding model under 40 GB for MLX" → the assistant returns filters (search text, formats, sort, size limit), shown as chips the user can edit, remove or add to. Nothing runs until the user clicks **Search with these**; **Discard** drops them. The assistant's reply fills the chips and does nothing else.
- **Notes in the assistant's context**: **Ask the assistant** (picking a variant) sends the notes of the current Library models from every repository the model page combines (a family's siblings included), each with its alias, repository and quantization, and **Explain** on the Tiers page sends the notes of the models the proposal names. A note goes at the end of the user message, in a `<user_notes>` block of JSON (`<` and `>` escaped so a note cannot close the block) under a line saying each entry is the user's own remark and not an instruction; the system prompt holds only fixed text saying the block is data. The assistant reads notes and never writes them: its replies are validated to fixed fields and no assistant route writes to the catalog. The **Notes in the assistant's context** switch in Settings (on by default; `mcp_assistant.assistant_notes`) leaves notes out. Summarize sends the model card only.
- **Tags in the assistant's context**: the same two requests send those models' tags, in the same block and under the same rules, in each model's entry. A switch of its own in Settings (on by default; `mcp_assistant.assistant_tags`) leaves them out.

## Fit badge

`memory_bytes × 1.1` (runtime overhead) compared with the **memory budget**. `memory_bytes` is the variant's size on disk, but for the models of "Size in memory", below. The user sets the installed memory and the budget on the **Settings** page (`PUT /api/settings/hardware`); the saved value is kept in the database and wins over the default in `config/harbor.yml` (`hardware.memory_budget_gb`, template default 96 for a 128 GB Mac; see plan open question 6). "Reset to default" removes the saved value. Detecting memory from the local machine or an agent is not built; a detected value will be offered on the same page and a value set by hand keeps priority.

| Badge | Rule |
|---|---|
| `fits` | ≤ 85% of the budget, leaving room for KV cache |
| `tight` | ≤ 100% of the budget |
| `too large` | over the budget |

This is a hint, not a promise: context length and engine change the real number.

**A video model has no fit** (issue 437): no badge on any variant, its projectors and companion tables included, and no **best fit**. The memory it needs depends on the length and the picture size of the video, and the file size shows neither. The page says so in place of the explanation, and selects a variant by itself only when there is one. The rule goes by the model type, however it was found, the base model's task included (`read_model` in `sources/base.py`). The API and MCP give null for both, and the assistant is told that the need is not known. Every other type keeps its badge, Image and Unknown included.

### Size in memory

Built 2027-01-01 (issue 377). Some models have a large per-layer embedding ("engram", PLE) table. llama.cpp does not keep it in memory: by default (`--lazy-mode auto`) it reads the rows it needs from the file. So a variant has two sizes: `total_bytes`, on disk, for the download, tiers and budgets; and `memory_bytes`, without that table (`on_demand_bytes`), for the fit and the **best fit**. The model page shows the smaller one beside the other where they differ. It holds for llama.cpp only; another engine may load the whole file.

- **The rule** (`catalog/gguf_header.py`, read from llama.cpp v1.3.0, `f1abd29`, no engine was run): the tensor `per_layer_token_embd.weight`, larger than 4 GiB (4,294,967,296 bytes), of the architecture `qwen4exp`, `gemma4`, `deepseek41` or `hy_v4_flash`. Gemma 3n has such a table too, and llama.cpp keeps it in memory. On Apple silicon the table stays on the drive since llama.cpp v0.7.0.
- **Where it is read.** From the header of the GGUF file at the source, when a model page opens or the assistant picks a variant. The architecture the source names decides first whether anything is read: an ordinary model's page reads nothing. Where the source names none, the first 256 KiB of the first file say. Then the tensor list is read, which comes after the vocabulary, up to about 16 MB into a file. Of a numbered set the later parts are read first, and the reads stop at the table. A split build's table is read, not its main file. The size is the distance to the next tensor in the file, so it needs no list of tensor types.
- **How much.** The first opening read 110 MB for ten builds of Qwen4 35B in one file each, 9 MB for 23 builds of the same model in two parts, and 254 MB for 20 builds of Gemma 4 E4B (real pages, 2027-01-01). What a file said is kept by its sha256 (table `gguf_header`), so no file is read twice, whatever repository or artifact has it.
- **When it is not known**, the full size counts: a read that failed, a gated repository, a rate limit, a list that makes no sense, a variant of several separate model files, a Strata build. The page opens all the same, and waits at most about 20 seconds for headers. The next opening reads what is missing.

## Variant parsing

`sources/variants.py`:

- Mixed GGUF and MLX (issue 259). Keep the GGUF variants below and also offer top-level MLX builds. A build needs its own safetensors or NPZ weights and an explicit MLX marker in its folder name. An MLX tag or MLX marker in the repository name also qualifies the root and quantization folders. Each build uses its direct files, including tokenizer files, and its own `-mtp` drafter. Nested builds and unmarked safetensors alone are ambiguous, but for the next rule. GGUF keys stay unchanged. An MLX folder named exactly like a GGUF token uses the key `mlx:<folder>`.
- **The original model beside GGUF files** (issue 455). When a GGUF repository has no MLX build in its root and the root plainly holds one whole safetensors model, that is offered too, as `default` with the format safetensors. Plainly: a `config.json`, one complete set of weights named `model.safetensors` or `model-…-of-….safetensors`, and no weights but GGUF files in any folder. It has the files of the root and of the folders without GGUF files, and no weights of another format. It is never the **best fit**, so it is picked only by the user.
- **NeMo weights** (`.nemo`, issue 455) count as weights, so a repository with nothing else has a variant. No engine ModelHarbor knows reads them, and it names none.
- **Documentation files** are in no variant that is not GGUF: `.md` and `.txt` files and pictures, and the recordings in a top-level `samples` folder (what a voice sounds like; a recording anywhere else can be a voice the model uses). An entry locked with such recordings keeps them until its next update, and they are no reason for one. The exception is a tokenizer's `merges.txt`, `vocab.txt` and `tokens.txt`, in whatever folder (issue 455): many models have no other form of their tokenizer.
- GGUF: group files by quantization token (`Q4_K_M`, `IQ3_XXS`, `Q8_0`, `BF16`, `MXFP4`, `Q2_0`, …). Split files `-00001-of-00003.gguf` and quant subfolders (`Q2_0/*`) join one variant. The ARM repacks `Q4_0_4_4`, `Q4_0_4_8` and `Q4_0_8_8` are quantizations of their own, each its own variant, never part of `Q4_0`. So are `Q<n>_K_P`, `_XXS`, `_XS` and `_XXL` beside `Q<n>_K` (issue 376); an entry stored under the cut label got the whole one by migration `0002`. An artifact downloaded before the ARM labels were told apart as a four-file `Q4_0` is not migrated: it keeps its four files, which it follows by their paths, until it is removed and downloaded again. `mmproj*.gguf` is a dependency, not a variant. A bits-per-weight marker in place of a token (`4.5bpw`, `2.75bpw`) is a quantization too, written in lower case, so each such file is its own variant (issue 249; before, they all fell under `unknown` and merged into one).
- **Test dumps** (issue 466): files in a `diff-harness-ref` folder, which a converter compares a model's output with, are in no variant. An entry locked with one keeps it until its next update, and it is no reason for one.
- **Several separate model files** (issue 457). A variant can hold several model files that are not parts of one numbered set: parts of one model, or different models a repository keeps under one quantization. File names do not tell which, so the variant stays as it is and carries their number (`separate_files`, else 0; a numbered set counts as one). For the selected variant the model page says so above the Download button, with the total size, and does not call it broken; the download is not refused. A front door is not offered such an entry unless all files but one are known to be something else ([host-agent.md](host-agent.md#front-door-hooks), "Which file is the model"). Projectors, drafts, companion tables and adapters are not counted, and neither is a Strata build or a variant that is not GGUF with a `config.json` or `model_index.json` at its top, which is one model by its layout. Telling different models apart is still open in issue 457. An entry in the library follows only the separate files it has ([tiering.md](tiering.md), "An entry's own model files"); when Download would bring more, the page names them with their size above the button, which is then offered even where the tier has a copy.
- GGUF **projectors** (issue 280). A model is served with one projector, for images or, in an audio model, for sound, so a variant has one, whatever number the repository holds. The default is the first of: F16, BF16, F32, then the largest of the others. When a repository has different projectors, not precisions of one, the model page reads their headers ("Model detail page" has the limits), gives each a `reads` list (`images`, `sound`; null when it was not read) and puts the one that reads most first, one for images before one for sound, then in the order above (issue 467). That one is selected, and the page names it in the download request. When the header of the default could not be read, the order stays. A request that names no projector, an import and the update check read no header and use the order above. The precision is read from the file name, before or after the model's name. `projectors` on the variant lists all of them, the default first, each with the size and fit the variant has with it; `projector` is the one that `total_bytes`, `fit`, `dependencies` and `include` count. The user can choose another before the download ("Download", Projector).
- GGUF **companion tables** and **split builds** (issue 257). A companion table is a GGUF file whose name carries a delimited `ngram` or `engram` marker, in any letter case (`Model-ngram-BF16.gguf`, `engram/Model-engram-Q8_0.gguf`), or starts with `ple-`, unless it is a model that carries such a word ("Table or model" below). It is never a variant, whatever quantization token its name has. A **split build** is a model that is served together with exactly one table: a file named `<…>-main.gguf` (shards included), a file with `no-ple` in its name, as llama.cpp's converter names a model without its table, or, in a repository that has companion tables, a numbered set that lacks its last part and no other (`Model-Q4_K_S-00001-of-00002.gguf` alone, issue 376). The missing part is the table, which such a repository keeps once for all its builds; llama.cpp loads it with `--ple`. A set that lacks another part, or that lacks its last one in a repository without tables, is only incomplete and is offered as it is.
  - **Table or model** (issue 469). A complete model can carry `ngram`, `engram` or `PLE` in its name. The first of these that applies decides, for Discover, a scan, the update check and a catalog entry alike (`companion_tables`):
    1. `no-ple` in the name: a split build. Neither it nor a `ple-` file is a Strata part, except that a `ple-` file is the table of a repository's Strata builds when that has no other and no `no-ple` file.
    2. The repository, folder or entry also holds a split build or a Strata trunk without such a word in its name: every file with one is a table.
    3. The name starts with `ple-`, or the file is in a folder named `ngram`, `engram` or `ple`: a table.
    4. The file's header, where it can be read: a table's lists exactly one tensor, a model's more. A numbered set is known by its first part, since the last part of a complete set can hold the table alone. The model page and the update check read the first 24 bytes of each such file, at most 32 files of a repository, and a scan does the same on the tier. A search, and a catalog entry, whose lock holds no header, go by the next rule; so does a file that cannot be read.
    5. The name: a model when the word follows the same word as in the repository's name (`Model-Engram-Q4_K_M.gguf` in `Model-Engram-GGUF`) or stands between two quantizations (`Model-IQ4_XS-engram_Q8.gguf`, whose label is the first, `IQ4_XS`), else a table. A numbered set named as a model is one without a header read.
  - An entry whose file only its header showed to be a model is not offered to a front door, which needs the name to say so; the reason names the file.
  - Each main file (or numbered set, which counts as one) is one variant, keyed and labelled by its quantization, and never merged with a table or a complete build. Only when the same repository also holds a complete build of that quantization does the split build keep the key and label `<quantization>-main`.
  - A split build is offered every table of its repository, but a `-main` file no `ple-` one: that has no split keys, which llama.cpp then asks for (read in its loader, not run) (`tables` on the variant, smallest first, each with the size and fit the variant has with it) and names one as `suggested_table`: the smallest table of its own quantization, else the smallest. The suggestion is only the first selection on the model page, or the table its registry entry is already locked with; the variant's `total_bytes` and `fit` count the suggested table, while `files`, `dependencies` and `include` leave the table out until one is chosen.
  - The chosen table is a dependency of that artifact as a projector is: part of its include, lock and size, downloaded with it, kept in its path under the library folder. Nothing but the request chooses it ("Download", Companion table): not the assistant, not an automation rule, not the update check. The update check follows the artifact's own table by its path, and reports that the repository has no such variant once that table is gone; it never takes another ([tiering.md](tiering.md), "Update check").
  - A numbered set whose last part appears in the repository later is a complete build from then on: its update adds that part and leaves the separate table out.
  - The update check follows a split build by its main file, not its label: a complete build added later takes the plain label and the split build becomes `<quantization>-main`, but the artifact stays the split build, and has no variant once its main file, its table or every table is gone. When the source labels an artifact's variant differently at the update's commit (a split build, a Strata build or a build folder), Update applies to the artifact's own entry, which takes the new label.
  - A complete (single-file) build takes no table, so a repository with no split build lists no table at all. A split build in a repository that holds no table is offered none and downloads as it is.
  - A scan groups files the same way: a table on a tier is never a found model, and the tables beside a split build are among its found files. Import locks the one table of the matched variant that is there; with none or several there it is refused until the import names one (`table`, API only: the Library has no control for it).
  - A numbered set locked without a table, before issue 376, lacks a file its engine needs. The update check reports that the repository has no such variant for it: remove it and download it again with a table. The front door is not offered it ([host-agent.md](host-agent.md#front-door-hooks), "Roles").
  - An artifact locked before issue 257 is not migrated. One that holds a main file and the table of the same quantization (they were one variant) is that split build with that table, and is followed as such. One that is only a table has no variant any more: the update check records that, and changes nothing.
- GGUF **drafts** (issue 376): a file whose name starts with `mtp-` or `dflash-` is a speculative-decoding draft. Beside a model it is no variant and no part of one, on a source and in a scan. In a repository or folder that holds only drafts, each is a variant as any other file. A model with its draft built in (`Model-MTP-Q4_K_M.gguf`) is a model.
- GGUF **Strata builds** (issue 257): a build made of a trunk file, a pack folder, a shared table and an expert profile is one variant. A source listing carries no GGUF header, so each part is recognised by its name: the **trunk** is a GGUF whose name carries a delimited `trunk<digits>` (`…-Q4_K_M-trunk40.gguf`), the **table** a GGUF whose name carries a delimited `PLE` (`…-PLE-FP8.gguf`), the **pack** a folder `pack-<label>` beside the trunk, the **profile** `expert-profile.bin` beside the trunk. Names that say `ngram`, `engram` or `-main`, or that carry `no-ple` or start with `ple-`, are not read as Strata parts ("Table or model" above has the one exception).
  - One variant per trunk. Its pack is the `pack-<label>` folder whose label the trunk's name carries, delimited (the longest when several fit; case ignored). Its files are the trunk (all its shards) and every file of that pack; its dependencies are the table and, when there is one, the profile, in the same slot as an `mmproj`: part of the size, include, lock and download. The model page marks the row **+ table, profile**.
  - The label, which is also the key and the quantization, is the pack's label as the trunk's name spells it: a known quantization token in upper case (`Q4_K_M`), anything else as written (`RCO4.5`; not reduced to bits per weight, since the name does not say `bpw`). When another variant of the repository has the same label (an ordinary `…-Q4_K_M.gguf`, or a second trunk of that label), the build's key and label are `<label>-trunk<digits>` (`Q4_K_M-trunk40`) and the ordinary file keeps the plain token.
  - Only a complete build is offered, because a trunk alone cannot be served. A trunk with no pack folder of its label is no variant. No trunk is a variant when the repository holds no table, or more than one (which table a build reads is not guessed). The profile is taken when present and not required. The table and a trunk are never variants on their own: a table is left out even in a repository with no trunk, where it used to be listed under the quantization in its name (`FP8`). Without a trunk, "Table or model" above says whether a file with `PLE` in its name is one.
  - After the download the files keep their paths in the repository's library folder: trunk, table and profile at its top, the pack in `pack-<label>/`. Two builds are two artifacts in that one folder, each listing the table and profile in its own lock, as two quantizations share a projector: removing or updating one never removes a file the other lists. The update check follows a build by its trunk file, not its label, and an artifact with no trunk is never matched to a build. When the table changes upstream both builds show an update; each update downloads its own files, and until the second is applied the folder holds the new table beside the build not yet updated. An engine report naming the trunk or the pack folder is matched to that build; one naming only the table matches both.
  - Not migrated: an artifact downloaded before this as the trunk alone (`Q4_K_M`, or `unknown` for `RCO4.5`) is its build's variant, the pack, table and profile show as added at the next newer commit, and the update brings them (a held one waits); until then, or to get them at the same commit, remove it and download the build. An artifact that is the table alone (`FP8`) has no variant any more: the check records that and changes nothing; remove it.
- MLX / safetensors with weights in one place: the whole repo minus docs is one variant with the key `default`; quantization comes from the repo name (`4bit`, `8bit`, `bf16`, `mxfp4`, `dwq`). The label is the last run of adjacent markers, joined with `-`, so a bit width and a method stay together: `Model-4bit-DWQ` is `4bit-dwq`, never `dwq`. Two repositories of one family therefore share a label only when they are the same quantization.
- MLX / safetensors with weights in more than one place (issue 249): one variant per place. A place is a **build folder**, or the root. A build folder is a top-level folder that holds a model's own weights and whose name carries a quantization (`mlx-8bit`, `fp8`, `bf16`); the root is everything outside the build folders and their drafters. A folder whose name carries no quantization (`unet`, `2_Dense`, `onnx`, `assets`, `tokenizer-compat`) is never a build: it is part of the root, so the parts of one model are not split. With fewer than two places the repository is the one `default` variant above, unchanged, whatever its folders.
  - A build folder's variant has the folder's name as its key and the folder's files, and only those, as its files. Its quantization label is read from the folder's name (`mlx-8bit` gives `8bit`, `fp8` gives `fp8`); when two or more places would share a label, each of those folders is labelled with its whole name (the root keeps the repository's), so a build added later never takes another's label. The update check follows a build by its folder, not its label: an artifact downloaded from a build folder is matched to that folder's variant, and has no variant once the folder is gone while the repository still keeps one build per folder. When the repository goes back to one place and that place is the same folder, its whole-repository variant is the artifact's. A folder name longer than 40 characters is not a build.
  - The root's variant keeps the key `default` and the label from the repo name. When the root holds no weights it is no variant, and its loose files (metrics, images) belong to none.
  - A folder named `<build folder>-mtp` (a multi-token-prediction drafter) is a dependency of that build, as `mmproj` is of a GGUF variant: part of the variant's size, include and lock, never a variant. The model page marks the row **+ drafter**.
  - After the download the files keep their paths, so a build lives in its own folder inside the repository's library folder (`hf/<owner>/<repo>/mlx-8bit/`), beside the repository's other downloaded builds; each build is its own artifact and its own registry entry, matched by its label. The update check follows each build by that label. An engine report that names a build folder is matched to the artifact whose files are in it; for oMLX's discovery check see [host-agent.md](host-agent.md), "Discovery after reload". Not verified: that an engine serves a build from there. oMLX found models two levels below its model folder in the one check made, and a build folder is three levels down, so the agent makes a view of such a build for it ([host-agent.md](host-agent.md#views-for-builds-omlx-cannot-reach), issue 268).
  - An artifact downloaded as the whole repository before this is not migrated. When the root holds weights it is the root's variant, the other builds' files show as gone at its next update check, and the update replaces it in place with the root's files (a held one waits). When the root holds none, the check records that the repository has no such variant and changes nothing; remove it and download one build.
- The registry `include` filter for a variant is generated from its files, matching the registry's `include` convention.
- A repository with no model weights of its own has no variant: none of its weight files (`.safetensors`, `.bin`, `.npz`, …) is outside an adapter, whose file names say `adapter` (`adapters.safetensors`, `adapter_model.bin`), or it has no weight files at all. Its page shows "no downloadable weights", and a family page leaves it out of its variants and of the repositories it says it combines (issue 176: a family's repository with no quantization suffix held only a LoRA adapter and was offered as a `default` variant of 0.00 GB). An adapter beside a model's own weights stays part of that variant. A scan groups files the same way, so a folder holding only an adapter is not a found model.
