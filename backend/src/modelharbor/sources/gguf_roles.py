"""Which of a GGUF artifact's files is the model, and what its other files are (issue 466).

The one place that decides it. Pure, and by names alone: a lock holds no GGUF header. A name
that is not recognised counts as a model file, so an unknown part makes the answer "several",
never a wrong file (docs/host-agent.md, "Which file is the model")."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from modelharbor.sources.variants import (
    _PART,
    _SHARD,
    companion_tables,
    gguf_quant,
    is_adapter,
    is_draft,
    is_projector,
    is_test_dump,
    says_no_table,
    split_files,
)


class Role(StrEnum):
    model = "model"
    projector = "projector"
    table = "companion table"
    draft = "draft"
    codec = "codec"               # or another part of a speech model that is not the model
    voice = "voice file"
    adapter = "adapter"
    calibration = "calibration file"
    test_dump = "test dump"


# Names of CrispASR's model list and of llama.cpp's speech models, read 2027-01-01. Narrow on
# purpose: a model taken for a codec would no longer be served. `snac-gemma-tts` is a model.
_CODEC = re.compile(
    r"(?<![a-z0-9])(?:s3gen|s3tok|campplus|hift|bigvgan|wavtokenizer)(?![a-z0-9])"
    r"|^cosyvoice\d*[-_]flow$"
    r"|^snac(?:[-_]\d+khz)?$|^dac[-_]\d+khz$|^dacvae[-_]"
    r"|(?:^|[-_.])(?:codec|vocoder|detokenizer|tokenizer(?:[-_]\d+hz)?)$"
    r"|^(?:vocoder|tokenizer)[-_]")
_VOICE = re.compile(r"[-_]voices$|^(?:kokoro|kitten|vibevoice|qwen3-tts)-voice-")
# llama.cpp leaves these two out by name as well. Only here: for the source's variants they
# still are model files (issue 457).
_MORE_DRAFTS = re.compile(r"^(?:dspark|eagle3)[-_.]")
_LORA = re.compile(r"(?:^|[-_.])lora$|^lora[-_.]")
_CALIBRATION = re.compile(r"^imatrix(?![a-z0-9])|[-_.]imatrix$")


def role_of(path: str, tables: Iterable[str] | None = None) -> Role | None:
    """What a file is, by its name; None for one that is not GGUF. `tables`: the companion
    tables among the files it belongs to, where those are known (`assign`)."""
    if not path.lower().endswith(".gguf"):
        return None
    if is_test_dump(path):
        return Role.test_dump
    if is_projector(path):
        return Role.projector
    if path in (companion_tables([path]) if tables is None else tables):
        return Role.table
    name = _SHARD.sub(".gguf", path.rsplit("/", 1)[-1])[:-len(".gguf")].lower()
    if is_draft(path) or _MORE_DRAFTS.match(name):
        return Role.draft
    # `m-Q4_K_M-imatrix.gguf` is a model made with a calibration file, not the file itself, and
    # one named `lora` with a quantization is mostly a model with the adapter merged in.
    quant = gguf_quant(name)
    if is_adapter(path) or (quant is None and _LORA.search(name)):
        return Role.adapter
    if quant is None and _CALIBRATION.search(name):
        return Role.calibration
    bare = re.sub(rf"[-_.]{re.escape(quant.lower())}$", "", name) if quant else name
    if (found := _CODEC.search(bare)) and gguf_quant(bare[:found.start()]) is None:
        return Role.codec   # `tts_q8_0_codec_f16` names two precisions: a model with its codec
    return Role.voice if _VOICE.search(bare) else Role.model


# What is taken for the model when an artifact has nothing else: the name of a model can look
# like one of these, and a draft is an artifact of its own. Never any other role.
_ALONE = (Role.draft, Role.adapter, Role.calibration)


@dataclass(frozen=True)
class Roles:
    files: dict[Role, tuple[str, ...]]      # every GGUF file by what it is, sorted
    # The files that can be what was asked for, by numbered set; a file of its own is a set.
    candidates: tuple[tuple[str, ...], ...]

    @property
    def main(self) -> str | None:
        """The one file to load (a numbered set's first part), or None when there is no
        candidate, or more than one: that is never guessed."""
        return self.candidates[0][0] if len(self.candidates) == 1 else None

    @property
    def problem(self) -> str | None:
        """Why there is no `main`, to follow the artifact's name."""
        if len(self.candidates) > 1:
            shown = [s[0] for s in self.candidates[:3]]
            more = len(self.candidates) - len(shown)
            return (f"has {len(self.candidates)} separate model files ({', '.join(shown)}"
                    f"{f' and {more} more' if more else ''}), and nothing says which one is "
                    "the model")
        if self.candidates:
            return None
        if not self.files:
            return "has no GGUF target in its lock"
        others = "; ".join(f"{role}: {', '.join(paths)}" for role, paths in self.files.items())
        return f"has no GGUF target in its lock, only other files ({others})"

    @property
    def split(self) -> bool:
        """Whether `main` is a split build's: served with one companion table."""
        return self.main is not None and bool(split_files(self.candidates[0]))

    def lacks(self, table: bool = False) -> str | None:
        """Why `main` cannot be loaded, to follow the artifact's name: its name says that it is
        a model without its table, or a part of its numbered set is not there. `table`: a
        companion table is, which stands for the last part."""
        if not table and self.main and says_no_table(self.main):
            return "is a model without its companion table, and its lock has none"
        part = _PART.match(self.main or "")
        if part is None:
            return None
        count = int(part[3])
        gone = set(range(1, count + 1)) - {int(_PART.match(p)[2]) for p in self.candidates[0]}
        if not gone or (table and gone == {count}):
            return None
        return (f"lacks part {', '.join(map(str, sorted(gone)))} of the {count} parts of its "
                "model" + ("" if gone != {count} else ", and its lock has no companion table"))


def assign(paths: Iterable[str], need: Role = Role.model, dependency: bool = False,
           repo: str = "") -> Roles:
    """What each of one artifact's files is, and which of them is the one it is loaded by.

    `need`: the role an artifact is used in, whose files go first (a draft's own artifact).
    `dependency`: it serves another model, so whatever it holds may be what that one needs.
    `repo`: the artifact's repository, whose name can hold a companion table's word."""
    paths = sorted(paths)
    tables = companion_tables(paths, repo)
    files: dict[Role, tuple[str, ...]] = {}
    for path in paths:
        if (role := role_of(path, tables)) is not None:
            files[role] = (*files.get(role, ()), path)
    found: tuple[str, ...] = ()
    for roles in ((need,), (Role.model,), _ALONE, tuple(Role) if dependency else ()):
        if found := tuple(sorted(p for r in roles for p in files.get(r, ()))):
            break
    sets: dict[tuple[str, str], tuple[str, ...]] = {}
    for path in found:
        part = _PART.match(path)
        key = (part[1], part[3]) if part else (path, "")
        sets[key] = (*sets.get(key, ()), path)
    return Roles(files, tuple(sets.values()))
