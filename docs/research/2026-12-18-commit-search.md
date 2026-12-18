# Missing SHA-256 values in Hugging Face commit searches

On 2026-12-18, 3 of 1,139 ModelHarbor variants (0.26%) at the tips of 326 public repositories had a weight file without a source SHA-256. All three files were GGUF files smaller than 100,000 bytes. Keep the SHA-256-only search from [issue 63](https://github.com/cmacnichol/ModelHarbor/issues/63). Reconsider a second hash if users encounter blocked imports on otherwise complete variants.

## Sample

| Selection | Repositories | With variants | Variants | Affected variants | Weight files | Missing SHA-256 |
|---|---:|---:|---:|---:|---:|---:|
| GGUF by downloads | 50 | 50 | 562 | 2 | 1,309 | 2 |
| GGUF by latest change | 49 | 40 | 127 | 0 | 226 | 0 |
| GGUF matching `tiny` | 25 | 25 | 122 | 0 | 139 | 0 |
| Safetensors by downloads | 48 | 48 | 48 | 0 | 565 | 0 |
| Safetensors by latest change | 48 | 46 | 46 | 0 | 2,232 | 0 |
| Safetensors matching `tiny` | 25 | 25 | 25 | 0 | 48 | 0 |
| Safetensors matching `tiny-random` | 45 | 45 | 45 | 0 | 81 | 0 |
| GGUF matching `test` | 36 | 36 | 164 | 1 | 330 | 1 |
| **Total** | **326** | **315** | **1,139** | **3** | **4,930** | **3** |

Queried the [Hub API](https://huggingface.co/docs/huggingface_hub/en/package_reference/hf_api#huggingface_hub.HfApi.model_info) anonymously in table order, filtering by tag. Took the first 50 results per query (25 for each `tiny` query), sorting searches by downloads. Skipped gated, private and previously selected repositories. All 326 pinned revisions returned file metadata. No weights were downloaded.

Used ModelHarbor's `group_variants` and `is_weight` at `8d137ae`, counting each weight path once per revision and each variant with any missing digest once, including dependencies. The source adapter reads SHA-256 from LFS metadata. The 4,930 files included 2,004 GGUF, 2,536 safetensors and 390 other weight files. Among files under 100,000 bytes, 3 of 3 GGUF and 0 of 7 safetensors lacked SHA-256. That subsample is too small to infer a size threshold.

Separately, inspected up to four immediately preceding commits for each of the first ten repositories by downloads per tag. Across 76 older revisions, 4 of 572 variants were affected. All four repeated the same PulseVAD path. Counting them as independent repositories would overstate the reach of the problem.

## Affected files

| Pinned source metadata | Path | Bytes | ModelHarbor grouping |
|---|---|---:|---|
| [audio-cpp/audio.cpp-gguf](https://huggingface.co/api/models/audio-cpp/audio.cpp-gguf/revision/6cfb9fb92f11caa4c99665eff95f9ed44daad818?blobs=true) | `PulseVAD-GGUF/pulsevad-2.1k-f32.gguf` | 81,408 | F32 with 49 other files |
| [peasantsmith/GLM-5.3-Flash-Maya-GGUF](https://huggingface.co/api/models/peasantsmith/GLM-5.3-Flash-Maya-GGUF/revision/6f6c6a8394c32f556c09bea0a06dce0b76a3dc37?blobs=true) | `refusal-directions/GLM-5.3-Flash-refusal-direction.gguf` | 16,928 | unknown with a vocabulary file and a projector |
| [tmadge/testing](https://huggingface.co/api/models/tmadge/testing/revision/0a85da8cf84e6508600c302ff6a0053bb0c290bb?blobs=true) | `model.gguf` | 11,424 | unknown with `model-v1.gguf` |

All three files had Git blob IDs. Comparing those IDs would require corresponding evidence from the agent. A source ID alone cannot establish the identity of a local file.

Replayed each affected revision through `by_hash` with synthetic found files matching the variant's paths, sizes and all listed digests. Each returned one unchecked commit. Changing one listed digest on the simulated local side ruled it out in all three cases. This tests the search logic only. The sample intentionally includes small and test models, and cannot establish the frequency of failed imports or the prevalence across the Hub.
