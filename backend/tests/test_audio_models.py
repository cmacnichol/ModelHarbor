"""Audio models (issue 455): the text files a model reads, its type when the repository names no
task, and a projector that is for sound. The listings are cut from real repositories, read on
2026-12-31."""

from types import SimpleNamespace

import pytest
from test_gguf import BOOL, STR, header
from test_updates import MLX, REV2
from test_updates import _add as _lock
from test_updates import _check as _check_at
from test_updates import env as checks  # noqa: F401

from modelharbor.agent import gguf as header_of
from modelharbor.catalog.models import Artifact, ArtifactFile
from modelharbor.db import new_session
from modelharbor.sources.base import SourceGated, SourceRateLimited, fill_model_type, read_model
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.sources.model_type import type_by_config, type_by_library
from modelharbor.sources.variants import RepoFile, capabilities, group_variants, is_doc


def _paths(repo, names, tags):
    return [{f.path for f in v.files} for v in group_variants(
        repo, [RepoFile(n, 10) for n in names], tags)]


# ------------------------------------------------------------------ the files
QWEN_TTS = ["config.json", "merges.txt", "model.safetensors", "speech_tokenizer/config.json",
            "speech_tokenizer/model.safetensors", "tokenizer_config.json", "vocab.json"]


def test_a_tokenizers_text_files_are_part_of_the_variant():
    [files] = _paths("mlx-community/Qwen3-TTS-12Hz-1.7B-Base-8bit", ["README.md", *QWEN_TTS],
                     ["mlx"])
    assert files == set(QWEN_TTS)
    parakeet = ["config.json", "model.safetensors", "tokenizer.model", "vocab.txt"]
    assert _paths("mlx-community/parakeet-tdt-0.6b-v3", parakeet, ["mlx"]) == [set(parakeet)]


def test_in_folders_too():
    sdxl = ["model_index.json", "tokenizer/merges.txt", "tokenizer_2/merges.txt",
            "unet/diffusion_pytorch_model.safetensors"]
    assert _paths("org/sdxl", sdxl, ["safetensors"]) == [set(sdxl)]
    builds = [f"{b}/{n}" for b in ("mlx-4bit", "mlx-8bit")
              for n in ("merges.txt", "model.safetensors")]
    assert _paths("org/m", builds, ["mlx"]) == [set(builds[:2]), set(builds[2:])]
    mixed = group_variants("org/m-GGUF", [RepoFile(n, 10) for n in [
        "m-Q4_K_M.gguf", *builds[:2], "mlx-4bit/tokens.txt", "mlx-4bit/LICENSE.txt"]], [])
    assert {f.path for v in mixed if v.format == "mlx" for f in v.files} == {
        *builds[:2], "mlx-4bit/tokens.txt"}


@pytest.mark.parametrize("name", ["merges.txt", "Vocab.txt", "tokenizer_2/tokens.txt",
                                  "config.json", "voices/af.pt"])
def test_what_a_model_reads_is_no_documentation(name):
    assert not is_doc(name)


@pytest.mark.parametrize("name", ["README.md", "LICENSE.txt", "x/NOTICE.txt", "crc32.txt",
                                  "examples/prompt.txt", "my-merges.txt", "a/plot.PNG"])
def test_documentation(name):
    assert is_doc(name)


# ------------------------------------------------------------------ the type
def test_known_audio_configs_however_they_are_written():
    for kind, names in {"speech": ("qwen3_tts", "qwen3-tts", "qwen3tts", "kokoro"),
                        "transcription": ("Whisper", "qwen3_asr", "cohere_asr_v2"),
                        "audio": ("silero_vad", "acestep")}.items():
        assert {type_by_config(name) for name in names} == {kind}
    for shared in ("qwen3", "qwen3vl", "llama", "dense", "mimo", "", None):
        assert type_by_config(shared) == "unknown"
    assert type_by_config("AudioVideo") == "video"
    assert type_by_library("mlx-audio") == type_by_library(None, ["mlx-audio"]) == "audio"
    assert type_by_library("mlx-audio", ["mlx", "qwen3_asr"]) == "transcription"
    assert type_by_library("mlx", ["mlx", "qwen3_asr"]) == "unknown"


def _source(repo, files, tags=(), task=None, library=None, config=None, gguf=None, base=None,
            base_task=None):
    def info(name, **_):
        if name != repo:
            return SimpleNamespace(id=name, pipeline_tag=base_task, tags=[])
        return SimpleNamespace(
            id=repo, sha="a" * 40, tags=list(tags), pipeline_tag=task, library_name=library,
            config=config, gguf=gguf,
            card_data=SimpleNamespace(to_dict=lambda: {"base_model": base} if base else {}),
            siblings=[SimpleNamespace(rfilename=f, size=10, lfs=None) for f in files])
    src = HuggingFaceSource()
    src.api = SimpleNamespace(model_info=info)
    return src


def _read(repo, files, **kw):
    src = _source(repo, files, **kw)
    d = fill_model_type(src, src.repo_detail(repo))
    return d.summary.model_type, d.capabilities, d.variants


PAIR = ["m-Q8_0.gguf", "mmproj-m-BF16.gguf"]


def test_a_model_page_knows_an_audio_model_that_names_no_task():
    safe = ["config.json", "model.safetensors"]
    assert _read("c/whisper-asr-fp16", safe, tags=["mlx"], config={"model_type": "whisper"})[0] \
        == "transcription"
    assert _read("c/asr-8bit", safe, tags=["mlx"], library="mlx-audio")[0] == "audio"
    # The config says more than the library, also when it is not among the source tags.
    assert _read("c/asr-8bit", safe, tags=["mlx"], library="mlx-audio",
                 config={"model_type": "whisper"})[0] == "transcription"
    assert _read("c/m-8bit", safe, tags=["mlx"], task="audio-to-audio", library="mlx-audio",
                 config={"model_type": "whisper"})[0] == "audio"
    assert _read("g/Qwen3-TTS-GGUF", PAIR, gguf={"architecture": "qwen3tts"})[0] == "speech"
    # The repository's own task comes first.
    assert _read("c/m", safe, task="text-generation", library="mlx-audio",
                 config={"model_type": "whisper"})[0] == "text"


# ------------------------------------------------------------------ the projector
def test_an_audio_models_projector_is_not_vision_and_still_comes_with_it():
    for kw in ({"task": "text-to-speech"}, {"gguf": {"architecture": "qwen3tts"}},
               {"task": "automatic-speech-recognition", "gguf": {"architecture": "qwen3vl"}},
               {"base": "up/tts", "base_task": "text-to-speech"}):
        kind, can, [v] = _read("g/m-GGUF", PAIR, **kw)
        assert kind in ("speech", "transcription") and "vision" not in can
        assert v.projector == "mmproj-m-BF16.gguf"
        assert [d.path for d in v.dependencies] == ["mmproj-m-BF16.gguf"]


def test_vision_stays_where_the_model_sees():
    assert _read("g/omni-GGUF", PAIR, task="any-to-any")[1] == ["vision"]
    assert _read("g/chat-GGUF", PAIR)[1] == ["vision"]
    assert _read("g/m-GGUF", PAIR, base="up/tts", base_task="text-to-speech",
                 tags=["multimodal"])[1] == ["vision"]
    assert capabilities("audio-text-to-text", [], "", True) == []
    assert capabilities("audio-text-to-text", ["Vision"], "", True) == ["vision"]


def test_the_engines_follow_a_type_only_the_base_model_gives():
    assert [v.engines for v in _read("g/m-GGUF", PAIR, base="up/tts",
                                     base_task="text-to-speech")[2]] == [["llama-cpp"]]
    assert [v.engines for v in _read("g/m-mlx", ["model.safetensors"], base="up/tts",
                                     config={"model_type": "irodori_tts"},
                                     base_task="text-to-speech")[2]] == [["omlx"]]


# ------------------------------------------------------------------ the projector's header
VISION, HEARS, SPEAKS = (f"clip.has_{k}_encoder" for k in ("vision", "audio", "gen_audio"))


def _projector(*has, extra=()):
    return header([("general.architecture", STR, "clip"),
                   *[(key, BOOL, value) for key, value in has], *extra])


def test_what_a_projector_says_it_is_for():
    assert header_of.encoders(_projector((HEARS, True))) == (False, True)
    assert header_of.encoders(_projector((SPEAKS, True), (VISION, False))) == (False, True)
    assert header_of.encoders(_projector((HEARS, True), (VISION, True))) == (True, True)
    assert header_of.encoders(_projector((VISION, True), (HEARS, True))) == (True, True)
    assert header_of.encoders(_projector()) == (False, False)
    whole = _projector((HEARS, True), extra=[("clip.audio.voices", STR, "x" * 500)])
    for broken in (b"", b"GGUF", b"<html>" * 40, whole[:-400]):
        assert header_of.encoders(broken) is None
    # It said images before the bytes ran out.
    long = _projector((VISION, True), extra=[("clip.audio.voices", STR, "x" * 500)])
    assert header_of.encoders(long[:-400]) == (True, False)


def _detail(answer, files=PAIR, **kw):
    """The model page, and the files whose start was read for it. `answer`: what each of them
    says, or a dict of that by file."""
    src, reads = _source("g/m-GGUF", files, **kw), []

    def start(repo, revision, path, limit):
        reads.append(path)
        assert (repo, revision) == ("g/m-GGUF", "a" * 40) and limit <= 2**20
        said = answer[path] if isinstance(answer, dict) else answer
        if isinstance(said, Exception):
            raise said
        return said

    src.file_start, src.siblings = start, lambda *a, **k: []
    d = read_model(src, "g/m-GGUF", None, 96)
    [v] = d.variants     # its projector comes with it, whatever it is for
    assert len(v.dependencies) == any("mmproj" in f for f in files)
    return d, reads


def _page(answer, files=PAIR, **kw):
    d, reads = _detail(answer, files, **kw)
    return d.capabilities, reads


HEARING, SEEING = _projector((HEARS, True)), _projector((VISION, True))
OMNI = _projector((VISION, True), (HEARS, True))


def test_a_model_that_hears_and_names_no_task_is_not_shown_as_seeing():
    assert _page(HEARING) == ([], ["mmproj-m-BF16.gguf"])
    # A base model with a task for text says no more: it may see or hear.
    assert _page(HEARING, base="up/m", base_task="audio-text-to-text")[0] == []


@pytest.mark.parametrize("answer", [
    _projector((VISION, True)), _projector((HEARS, True), (VISION, True)), _projector(),
    None, b"", b"not a header", SourceGated("gated"), SourceRateLimited("429", 60),
    TimeoutError(), ValueError("bad")])
def test_any_other_answer_leaves_vision(answer):
    assert _page(answer) == (["vision"], ["mmproj-m-BF16.gguf"])


# Issue 467: LFM3-Audio, Voxtral-Mini-estonian and Qwen-Audio-Jev say it with these tasks.
@pytest.mark.parametrize("task", ["any-to-any", "translation", "feature-extraction",
                                  "text-generation", "audio-text-to-text"])
def test_the_header_overrules_a_task_that_does_not_say_it_sees(task):
    can, reads = _page(HEARING, task=task)
    assert "vision" not in can and len(reads) == 1
    assert "vision" in _page(OMNI, task=task)[0]


def test_a_model_for_hearing_that_also_sees_gets_vision():    # d1-Omni
    for answer in (OMNI, SEEING):
        assert _page(answer, task="audio-text-to-text")[0] == ["vision"]
    for answer in (_projector(), None, b"junk", TimeoutError(), SourceRateLimited("429", 60)):
        assert _page(answer, task="audio-text-to-text")[0] == []
        assert _page(answer, task="any-to-any")[0] == ["vision"]


def test_the_header_is_read_only_when_nothing_else_decides():
    for kw in ({"task": "image-text-to-text"}, {"tags": ["vision"]}, {"task": "text-to-speech"},
               {"base": "up/tts", "base_task": "text-to-speech"}):
        assert _page(HEARING, **kw)[1] == []
    assert _page(HEARING, ["m-Q8_0.gguf"])[1] == []
    # In two precisions it is one projector.
    assert len(_page(HEARING, [*PAIR, "mmproj-m-F16.gguf"])[1]) == 1


# ------------------------------------------------------------------ several projectors
EAR, EYE = "m-audio-mmproj-F16.gguf", "m-vision-mmproj-F16.gguf"      # jina-embeddings-v5-omni
EAR8, EYE8 = "m-audio-mmproj-Q8_0.gguf", "m-vision-mmproj-Q8_0.gguf"
SENSES = ["m-Q8_0.gguf", EAR, EYE, EAR8, EYE8]


def _offer(d):
    [v] = d.variants
    assert v.projector == v.projectors[0].path == v.dependencies[0].path
    assert v.projector in v.include and len(v.dependencies) == 1
    return [(p.path, p.reads) for p in v.projectors]


def test_different_projectors_say_what_they_read_and_the_one_for_images_is_first():
    for kw in ({}, {"tags": ["multimodal"]}, {"task": "feature-extraction"}):
        d, reads = _detail({EAR: HEARING, EYE: SEEING}, SENSES, **kw)
        assert reads == [EAR, EYE]          # one read for all precisions of a projector
        assert _offer(d) == [(EYE, ["images"]), (EYE8, ["images"]),
                             (EAR, ["sound"]), (EAR8, ["sound"])]
        assert "vision" in d.capabilities


def test_the_projector_that_reads_most_is_first():
    both = "m-zz-mmproj-F16.gguf"
    d, _ = _detail({EAR: HEARING, EYE: SEEING, both: OMNI}, ["m-Q8_0.gguf", EAR, EYE, both])
    assert _offer(d) == [(both, ["images", "sound"]), (EYE, ["images"]), (EAR, ["sound"])]


def test_projectors_that_read_the_same_keep_their_order():
    d, _ = _detail(HEARING, ["m-Q8_0.gguf", EYE, EAR])
    assert _offer(d) == [(EAR, ["sound"]), (EYE, ["sound"])]
    assert d.capabilities == []                                # none of them is for images


@pytest.mark.parametrize("failed", [None, b"junk", SourceGated("gated"), TimeoutError(),
                                    SourceRateLimited("429", 60)])
def test_a_projector_that_was_not_read_changes_nothing(failed):
    d, reads = _detail({EAR: failed, EYE: SEEING}, ["m-Q8_0.gguf", EAR, EYE])
    assert [p for p, _ in _offer(d)] == [EAR, EYE] and "vision" in d.capabilities
    # An error ends the reading: the page waits for one timeout at most.
    assert reads == ([EAR] if isinstance(failed, Exception) else [EAR, EYE])
    d, _ = _detail({EAR: HEARING, EYE: failed}, ["m-Q8_0.gguf", EAR, EYE])
    assert _offer(d) == [(EAR, ["sound"]), (EYE, None)] and "vision" in d.capabilities


def test_at_most_four_projectors_are_read():
    many = [f"m-{n}-mmproj-F16.gguf" for n in "abcdef"]
    d, reads = _detail(HEARING, ["m-Q8_0.gguf", *many])
    assert reads == many[:4] and "vision" in d.capabilities    # the others were not asked
    assert [r for _, r in _offer(d)] == [["sound"]] * 4 + [None] * 2


def test_the_reads_of_a_family_page_are_counted_together():
    """Each repository's projectors are its own; the page's own repository comes first."""
    names = ["m-Q8_0.gguf", EAR, EYE]
    src, reads = _source("g/m-GGUF", names), []
    own = src.repo_detail("g/m-GGUF")
    for other in ("g/a-GGUF", "g/b-GGUF"):
        theirs = _source(other, names).repo_detail(other)
        own.variants = [*theirs.variants, *own.variants]
    src.detail = lambda *a: own
    src.file_start = lambda repo, rev, path, limit: (
        reads.append((repo, path)) or (HEARING if path == EAR else SEEING))
    d = read_model(src, "g/m-GGUF", None, 96)
    assert len(reads) == 4 and {r for r, _ in reads[:2]} == {"g/m-GGUF"}
    first = {v.repo: v.projector for v in d.variants}
    assert first["g/m-GGUF"] == EYE and sorted(first.values()) == [EAR, EYE, EYE]


def test_the_size_and_the_best_fit_follow_the_projector_on_the_page():
    src = _source("g/m-GGUF", [])
    sizes = {"m-Q4_K_M.gguf": 50, "m-Q8_0.gguf": 80, EAR: 1, EYE: 15}
    src.api.model_info = lambda name, **_: SimpleNamespace(
        id=name, sha="a" * 40, tags=[], pipeline_tag="any-to-any", library_name=None,
        config=None, gguf=None, card_data=None, siblings=[
            SimpleNamespace(rfilename=f, size=n * 10**9, lfs=None) for f, n in sizes.items()])
    src.siblings = lambda *a, **k: []
    src.file_start = lambda repo, rev, path, limit: HEARING if path == EAR else SEEING
    plain = src.detail("g/m-GGUF", None, 110)
    assert plain.best_fit == "g/m-GGUF#Q8_0"
    d = read_model(src, "g/m-GGUF", None, 110)
    q4, q8 = d.variants
    assert (q4.total_bytes, q8.total_bytes) == (65 * 10**9, 95 * 10**9)
    assert (q4.fit, q8.fit) == ("fits", "tight") and d.best_fit == q4.id


# ------------------------------------------------------------------ builds beside GGUF files
PHONON = ["LICENSE", "README.md", "config.json", "default-voice.safetensors", "model.q4k.gguf",
          "model.q8.gguf", "model.safetensors", "tokenizer.json", "tokenizer.model"]


def _keys(names, tags=(), repo="org/m"):
    return {v.key: set(v.include)
            for v in group_variants(repo, [RepoFile(n, 10) for n in names], list(tags))}


def test_the_original_model_beside_gguf_files_can_be_picked():
    found = _keys(PHONON)
    assert found["default"] == {n for n in PHONON if not n.endswith((".gguf", ".md"))}
    assert len(found) == 3                                  # the GGUF variants are unchanged
    nemo = ["config.json", "model.safetensors", "1_Pooling/config.json", "m.nemo",
            "gguf/m-q8_0.gguf", "gguf/notes.json"]
    assert _keys(nemo)["default"] == {"config.json", "model.safetensors", "1_Pooling/config.json"}
    shards = ["config.json", "m-Q8_0.gguf", "model-00001-of-00002.safetensors",
              "model-00002-of-00002.safetensors", "model.safetensors.index.json"]
    assert _keys(shards)["default"] == set(shards) - {"m-Q8_0.gguf"}
    # An MLX tag makes it the MLX build it was before.
    [mlx] = [v for v in group_variants("org/m", [RepoFile(n, 10) for n in PHONON], ["mlx"])
             if v.key == "default"]
    assert mlx.format == "mlx"


@pytest.mark.parametrize("names", [
    ["model.safetensors"],                                                    # no config
    ["config.json", "adapter_model.safetensors"], ["config.json", "edit.safetensors"],
    ["config.json", "model.safetensors", "BF16/model.safetensors"],           # which one?
    ["config.json", "model.safetensors", "lora/adapter_model.safetensors"],
    ["config.json", "model-00001-of-00002.safetensors"],                      # incomplete
    ["config.json", "model-00001-of-00001.safetensors", "model.safetensors"]])
def test_other_weights_beside_gguf_files_stay_unoffered(names):
    assert set(_keys(["m-Q8_0.gguf", *names])) == {"Q8_0"}


def test_the_original_model_is_not_suggested_as_the_best_fit():
    names = ["config.json", "m-Q8_0.gguf", "model.safetensors"]
    src = _source("org/m", names)
    d = src.repo_detail("org/m")
    assert {v.format for v in d.variants} == {"gguf", "safetensors"} <= set(d.summary.formats)
    assert d.best_fit == "org/m#Q8_0"


def test_nemo_weights_are_a_variant_that_names_no_engine():
    _, _, [v] = _read("nvidia/parakeet-tdt-0.6b-v2", ["README.md", "parakeet.nemo"],
                      tags=["nemo"], task="automatic-speech-recognition")
    assert (v.key, v.include, v.engines) == ("default", ["parakeet.nemo"], [])


# ------------------------------------------------------------------ sample recordings
KOKORO = ["config.json", "kokoro-v1_0.safetensors", "voices/af_heart.safetensors"]


def test_sample_recordings_are_not_downloaded_but_voices_are():
    voice = ["voices/ref.wav", "prompt.wav", "my/samples/a.wav", "samples/voices.json"]
    names = [*KOKORO, "samples/HEARME.wav", "samples/x/a.MP3", *voice]
    assert _paths("org/kokoro", names, ["mlx"]) == [{*KOKORO, *voice}]


@pytest.mark.parametrize("extra", ["samples/a.wav", "diff-harness-ref/ref.gguf"])
def test_an_entry_locked_with_what_no_variant_lists_is_not_out_of_date(
        checks, extra):  # noqa: F811
    _, hub, _ = checks
    made = _lock(hub, "k")

    def found(change=None):
        with new_session() as session:
            art = session.get(Artifact, made)
            if change:
                change(art)
                session.commit()
        _check_at(hub, made)
        with new_session() as session:
            art = session.get(Artifact, made)
            return art.update_state, art.update_files

    assert found(lambda art: art.files.append(
        ArtifactFile(path=extra, size=1, blob_id="9" * 40))) == ("current", [])
    # Beside a file that is missing, it is still no difference.
    assert found(lambda art: art.files.remove(
        next(f for f in art.files if f.path == "tokenizer.json"))) == (
            "available", ["tokenizer.json"])
    hub.commit(MLX, REV2, README__md=(11, None, "8" * 40))
    assert found(lambda art: art.files.append(ArtifactFile(
        path="tokenizer.json", size=70, blob_id=f"{3:040x}"))) == ("current", [])
