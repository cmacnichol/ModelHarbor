# Model browser

The Discover screen, modelled on LM Studio's model search (Discover tab, `Ctrl/Cmd+Shift+M`).

## What we take from LM Studio

| LM Studio | ModelHarbor |
|---|---|
| One search box over Hugging Face; results update as you type | Debounced search (300 ms) against `GET /api/sources/hf/models` |
| Results list on the left, details on the right | Same two-pane layout; the right pane keeps the last selection while you search |
| Result row: name, author, download and like counts, last updated, format badge | Same, plus format and pipeline badges from repo tags |
| Format toggle (GGUF / MLX) | Format filter: `mlx`, `gguf`, `safetensors`, any; MLX and GGUF default on |
| Sort by best match, most downloads, most likes, recently updated | Same sort options |
| Model card (README) rendered in the details pane | Rendered Markdown, with an **Summarize** button (assistant) |
| "Download options" list: one row per quantization with size and a full-GPU-offload hint | **Variants** list: GGUF quantizations (shards grouped) or the whole MLX repo; size; fit badge for the inference host; "Recommend" (assistant) picks one |
| Staff picks | Later: curated collections from `config/harbor.yml` |
| Download button | **Download** (phase 2): adds the variant to the registry, resolves the lock and starts the download at once. Until then the panel shows the YAML entry to paste into the registry (`storage/models.yml`). |

## What we add

- **Library state on every result**: a badge when the repo is already in the catalog, with which tiers hold a verified copy.
- **Exact revision**: the variant panel shows the commit the lock would pin.
- **Dependencies**: `mmproj` files are shown as projector dependencies of every GGUF variant; MLX repos with a known Splash draft show the draft.
- **License and gating**: license tag shown; gated repos flagged before anyone tries to download.
- **Plain-language search**: "a coding model under 40 GB for MLX" → the assistant returns filters, the UI shows them as editable chips before running the search.

## Fit badge

`variant_bytes × 1.1` (runtime overhead) compared with the memory budget from `config/harbor.yml` (`hardware.memory_budget_gb`, template default 96 for a 128 GB Mac; see plan open question 6):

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
