"""What Discover says about a model for sound before a download (issue 476,
docs/model-browser.md, "Engine and codec labels"): whether its files are a codec or a voice file
and no model, and whether it needs a codec; and which codec that is, for its download
(issue 472, catalog/codecs.py). Pure functions; no network."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal, NamedTuple

from modelharbor.sources.engine_hint import CRISPASR
from modelharbor.sources.gguf_roles import Role, assign

Part = Literal["codec", "voice"]
Needs = Literal["codec", "more"]


def _spelled(*names: str) -> frozenset[str]:
    """The ways CrispASR's table writes an architecture: with "-", with "_" and with neither."""
    return frozenset(s for n in names for s in (n, n.replace("-", "_"), n.replace("-", "")))


class Codec(NamedTuple):
    repo: str
    file: str   # the one CrispASR's list names; the repository can have other precisions


_QWEN3 = Codec("cstr/qwen3-tts-tokenizer-12hz-GGUF", "qwen3-tts-tokenizer-12hz.gguf")
_SNAC = Codec("cstr/snac-24khz-GGUF", "snac-24khz.gguf")
_DAC = Codec("cstr/dac-44khz-GGUF", "dac-44khz-f16.gguf")

# CrispASR's own model list (0.8.61, src/crispasr_model_registry.cpp, read 2027-01-02; look
# again with each version), by the architecture in the file. The families whose codec is in
# another repository, and that codec. Chatterbox and CosyVoice 3 need more than one file.
_CODEC = {name: codec for names, codec in (
    (_spelled("qwen3-tts", "breeze-tts-2") | {"breeze-tts2"}, _QWEN3),
    (_spelled("orpheus"), _SNAC),
    (_spelled("zonos", "zonos-tts"), _DAC)) for name in names}
# The families the list gives as one file with nothing beside it.
_ONE_FILE = _spelled(
    "ark-tts", "bananamind-tts", "bark", "bark-tts", "csm", "csm-tts", "f5-tts", "fastpitch",
    "fastpitch-tts", "kugelaudio", "kugelaudio-tts", "parler-tts", "piper", "piper-tts",
    "pocket-tts", "speecht5", "speecht5-tts", "supertonic", "supertonic-tts", "voxcpm2",
    "voxcpm2-tts", "voxtral-tts")


def part_of(paths: Iterable[str], repo: str = "") -> Part | None:
    """What GGUF files are when none of them is a model: "codec" (or another part of a speech
    model) or "voice". By the names that keep them from the front door (gguf_roles)."""
    roles = set(assign(paths, repo=repo).files)
    if not roles or not roles <= {Role.codec, Role.voice}:
        return None
    return "codec" if Role.codec in roles else "voice"


def needs(kind: str | None, engines: Iterable[str], architecture: str | None,
          paths: Iterable[str], repo: str = "", variant: bool = True) -> Needs | None:
    """What a GGUF speech model for CrispASR needs beside its own files: "codec", one from
    another repository; "more", nothing says that it is complete (an unknown family, or several
    models in one variant); None, nothing, or it is no such model. `variant`: the
    paths are one variant's, not a whole repository's, which has a model per quantization."""
    if kind != "speech" or CRISPASR not in engines or architecture in _ONE_FILE:
        return None
    found = assign(paths, repo=repo)
    if architecture not in _CODEC or (variant and found.main is None):
        return "more"
    return None if Role.codec in found.files else "codec"


def codec_for(architecture: str | None) -> Codec | None:
    """The codec a speech model of this architecture is served with, when one is known."""
    return _CODEC.get(architecture or "")
