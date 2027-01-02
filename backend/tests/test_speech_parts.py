"""What Discover says of a model for sound before a download (issue 476)."""

from types import SimpleNamespace

import pytest

from modelharbor.sources.base import read_model
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.sources.speech_parts import _CODEC, needs, part_of

CRISP = ["crispasr"]

# Repositories as the Hub gave them on 2027-01-02: architecture, task, tags, GGUF files.
REPOS = {
    "cstr/qwen3-tts-1.7b-customvoice-GGUF": (
        "qwen3tts", "text-to-speech", [], ["qwen3-tts-12hz-1.7b-customvoice-q8_0.gguf"]),
    "cstr/f5-tts-GGUF": ("f5-tts", "text-to-speech", [], ["f5-tts-v1-base-f16.gguf"]),
    "cstr/kokoro-82m-GGUF": ("kokoro", "text-to-speech", [], ["kokoro-82m-q8_0.gguf"]),
    "cstr/parakeet-tdt-0.6b-v3-GGUF": (
        "parakeet", "automatic-speech-recognition", [], ["parakeet-tdt-0.6b-v3-q8_0.gguf"]),
    "Serveurperso/Qwen3-TTS-GGUF": (
        "qwen3-tts", "text-to-speech", [],
        ["qwen-talker-0.6b-base-Q8_0.gguf", "qwen-talker-1.7b-base-Q8_0.gguf"]),
    "cstr/qwen3-tts-tokenizer-12hz-GGUF": (
        "qwen3tts_tokenizer", "audio-to-audio", [], ["qwen3-tts-tokenizer-12hz.gguf"]),
    "cstr/qwen3-tts-voices-GGUF": (
        "qwen3tts", "text-to-speech", [], ["qwen3-tts-voice-default.gguf"]),
    "someone/chat-GGUF": ("qwen3", "text-generation", [], ["chat-Q8_0.gguf"]),
}
# engines, part, needs
LABELS = {
    "cstr/qwen3-tts-1.7b-customvoice-GGUF": (CRISP, None, "codec"),
    "cstr/f5-tts-GGUF": (CRISP, None, None),
    "cstr/kokoro-82m-GGUF": (CRISP, None, "more"),
    "cstr/parakeet-tdt-0.6b-v3-GGUF": (CRISP, None, None),
    "Serveurperso/Qwen3-TTS-GGUF": ([], None, None),
    "cstr/qwen3-tts-tokenizer-12hz-GGUF": ([], "codec", None),
    "cstr/qwen3-tts-voices-GGUF": (None, "voice", None),
    "someone/chat-GGUF": ([], None, None),
}


class Api:
    def __init__(self):
        self.lists = self.reads = 0

    def _info(self, repo):
        arch, task, tags, files = REPOS[repo]
        return SimpleNamespace(
            id=repo, sha="c" * 40, pipeline_tag=task, tags=["gguf", *tags], card_data=None,
            gguf={"architecture": arch}, downloads=1, likes=1, library_name=None,
            siblings=[SimpleNamespace(rfilename=f, size=100, lfs=None) for f in files])

    def list_models(self, **kw):
        self.lists += 1
        assert {"gguf", "siblings"} <= set(kw["expand"])
        return [self._info(r) for r in REPOS]

    def model_info(self, repo, **kw):
        self.reads += 1
        return self._info(repo)


@pytest.fixture
def source(monkeypatch):
    src = HuggingFaceSource()
    src.api = Api()
    monkeypatch.setattr(src, "siblings", lambda repo, tags=(): [])
    return src


def _said(x):
    return x.engines, x.part, x.needs


@pytest.mark.parametrize("repo", REPOS)
def test_the_model_page_labels_each_variant(source, repo):
    for v in read_model(source, repo, None, 96).variants:
        engines, *rest = _said(v)
        assert rest == list(LABELS[repo][1:])
        assert LABELS[repo][0] is None or engines == LABELS[repo][0]


def test_a_search_says_the_same_with_the_one_request_it_sends(source):
    found = {m.repo: m for m in source.search("m", ["gguf"])}
    assert set(found) == set(REPOS)
    for repo, (engines, *rest) in LABELS.items():
        assert _said(found[repo]) == (engines or [], *rest)
    assert (source.api.lists, source.api.reads) == (1, 0)


def test_a_search_for_a_type_labels_too_and_asks_nothing_more_for_other_types(source):
    found = {m.repo: m for m in source.search("m", ["gguf"], kind="speech")}
    assert found["cstr/qwen3-tts-1.7b-customvoice-GGUF"].needs == "codec"
    asked = []
    source.api.list_models = lambda **kw: asked.append(kw["expand"]) or []
    source.search("m", ["gguf"], kind="text")
    assert asked and not any({"gguf", "siblings"} & set(e) for e in asked)


def test_a_family_keeps_what_holds_for_its_members(source):
    repos = ["cstr/orpheus", "cstr/orpheus-GGUF"]
    source.api.list_models = lambda **kw: [SimpleNamespace(
        id=r, pipeline_tag="text-to-speech", gguf={"architecture": "orpheus"},
        tags=["gguf", "base_model:quantized:cstr/orpheus"],
        siblings=[SimpleNamespace(rfilename=f"orpheus-q{i}_0.gguf")])
        for i, r in enumerate(repos)]
    (one,) = source.search("orpheus")
    assert one.members == repos and _said(one) == (CRISP, None, "codec")


def test_a_codec_beside_the_model_is_not_asked_for():
    files = ["orpheus-q8_0.gguf", "snac-24khz.gguf"]
    assert needs("speech", CRISP, "orpheus", files) is None
    assert part_of(files) is None


@pytest.mark.parametrize("name", ["moss_tts_v15_q8_0_codec_f16", "moss_tts_v15_bf16_codec_f16",
                                  "moss_ttsd_q4_k_codec_f16"])
def test_a_model_that_holds_its_codec_is_a_model(name):
    """christopherthompson81/MOSS-TTS-v1.5-GGUF: both precisions are in the name."""
    assert part_of([f"{name}.gguf"]) is None
    assert part_of(["moss-tts-v1.5-codec-f16.gguf"]) == "codec"


@pytest.mark.parametrize(("kind", "engines", "architecture", "said"), [
    ("speech", CRISP, "qwen3-tts", "codec"), ("speech", CRISP, "qwen3_tts", "codec"),
    ("speech", CRISP, "breeze-tts-2", "codec"), ("speech", CRISP, "zonos-tts", "codec"),
    ("speech", CRISP, "zonos3", "more"), ("speech", CRISP, None, "more"),
    ("speech", CRISP, "pocket-tts", None), ("transcription", CRISP, "orpheus", None),
    ("speech", ["llama-cpp"], "qwen3tts", None), ("speech", [], "qwen3tts", None),
    ("text", CRISP, "orpheus", None),
])
def test_only_a_speech_model_for_crispasr_needs_something(kind, engines, architecture, said):
    assert needs(kind, engines, architecture, ["m-q8_0.gguf"]) == said


def test_several_models_in_one_variant_are_not_given_a_codec():
    several = ["orpheus-a-q8_0.gguf", "orpheus-b-q8_0.gguf"]
    assert needs("speech", CRISP, "orpheus", several) == "more"
    # A repository has a model per quantization, which is no such variant.
    assert needs("speech", CRISP, "orpheus", several, variant=False) == "codec"


def test_the_table_names_files_known_as_codecs():
    for codec in set(_CODEC.values()):
        assert part_of([codec.file], codec.repo) == "codec"
