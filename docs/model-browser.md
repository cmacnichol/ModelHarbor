# Model browser

The Discover screen, modelled on LM Studio's model search (Discover tab, `Ctrl/Cmd+Shift+M`).

## What we take from LM Studio

| LM Studio | ModelHarbor |
|---|---|
| One search box over Hugging Face; results update as you type | Debounced search (300 ms) against `GET /api/sources/hf/models` |
| Clicking a result opens the model's page | **Model detail page** at `#model/<owner>/<repo>` (see below); **← Results** returns to the search, which keeps its text, filters and scroll position |
| Result row: name, author, download and like counts, last updated, format badge | Same, plus format and pipeline badges from repo tags |
| Format toggle (GGUF / MLX) | Format filter: `mlx`, `gguf`, `safetensors`, any; MLX and GGUF default on |
| Sort by best match, most downloads, most likes, recently updated | Same sort options |
| Model card (README) rendered on the model page | Rendered Markdown with tables, with a **Summarize** button (assistant) |
| "Download options" list: one row per quantization with size and a full-GPU-offload hint | **Variants** list: GGUF quantizations (shards grouped) or the whole MLX repo; size; fit badge for the inference host; "Recommend" (assistant) picks one |
| Staff picks | Later: curated collections from `config/harbor.yml` |
| Download button | **Download** (phase 2): adds the variant to the registry, resolves the lock and starts the download at once. Until then the panel shows the YAML entry to paste into the registry (`storage/models.yml`). |

## Model families

Many publishers put each quantization in its own repository (`<name>-4bit`, `<name>-8bit`). Repositories by the same author whose names differ only in a quantization suffix (`4bit`…`8bit`, `bf16`, `fp16`, `mxfp4`, with an optional `DWQ`) form one **family**:

- Search results show one entry per family, named without the suffix, with a chip per quantization. Downloads are summed.
- The model page lists the variants of every repository in the family as download options, smallest first, and marks the best fit across all of them. Each variant keeps its own repository and commit, so the registry entry it prepares names the right one.
- The header, model card and details come from the repository that was opened. A page opened at a pinned revision shows that repository alone.
- Grouping is by name only. Sibling repositories that fail to load are left out; at most 11 siblings are loaded.

## Model detail page

One page per model family (usually one source repository), with a link that can be shared or bookmarked.

| Part | Shows |
|---|---|
| Header | Name, author, format badges, capability badges (**Vision**, **Tool use**, **Reasoning**, **Embedding**), gated and in-library badges, downloads, likes, last update, the commit a lock would pin |
| Download options | One row per variant: quantization, size, fit badge, **best fit** (the largest variant that fits the memory budget, selected when the page opens), **in library**, projector dependency. Lists of more than eight fold to the usual quantizations until "Show all". Selecting a row shows its files and the registry entry; **Ask the assistant** picks one |
| Model card | The README, with **Summarize** |
| Details | Parameters, architecture, context length, format, task, license, languages, base model, published and updated dates. A fact the source does not state is left out |
| In your library | Each catalog artifact from this repository: alias, quantization, size, assigned tier, copies per tier, and a note when the source has a newer revision than the lock |

Capabilities are read from repo metadata (pipeline tag, tags, a projector file, and the chat template for tool calls and thinking), so they are hints, not guarantees.

## What we add

- **Library state on every result**: a badge when the repo is already in the catalog, with which tiers hold a verified copy.
- **Exact revision**: the variant panel shows the commit the lock would pin.
- **Dependencies**: `mmproj` files are shown as projector dependencies of every GGUF variant; MLX repos with a known Splash draft show the draft.
- **License and gating**: license tag shown; gated repos flagged before anyone tries to download.
- **Plain-language search**: "a coding model under 40 GB for MLX" → the assistant returns filters, the UI shows them as editable chips before running the search.

## Fit badge

`variant_bytes × 1.1` (runtime overhead) compared with the **memory budget**. The user sets the installed memory and the budget on the **Settings** page (`PUT /api/settings/hardware`); the saved value is kept in the database and wins over the default in `config/harbor.yml` (`hardware.memory_budget_gb`, template default 96 for a 128 GB Mac; see plan open question 6). "Reset to default" removes the saved value. Detecting memory from the local machine or an agent is not built; a detected value will be offered on the same page and a value set by hand keeps priority.

| Badge | Rule |
|---|---|
| `fits` | ≤ 85% of the budget, leaving room for KV cache |
| `tight` | ≤ 100% of the budget |
| `too large` | over the budget |

This is a hint, not a promise: context length and engine change the real number.

## Variant parsing

`sources/variants.py`:

- GGUF: group files by quantization token (`Q4_K_M`, `IQ3_XXS`, `Q8_0`, `BF16`, `MXFP4`, `Q2_0`, …). Split files `-00001-of-00003.gguf` and quant subfolders (`Q2_0/*`) join one variant. `mmproj*.gguf` is a dependency, not a variant.
- MLX / safetensors: the whole repo minus docs is one variant; quantization comes from the repo name (`4bit`, `8bit`, `bf16`, `mxfp4`, `dwq`).
- The registry `include` filter for a GGUF variant is generated from its files, matching the registry's `include` convention.
