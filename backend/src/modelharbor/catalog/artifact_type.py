"""The model type recorded with an artifact (docs/model-browser.md, "Model type").

`Artifact.model_type` is empty until a source read settled it, and "unknown" once one did
and found no type. In order: the task the repository names itself, else the type already
recorded, else its base model's task. So a source that cannot be read, or names no task any
more, never clears a type. For display and search, and for one decision about copies: with
the update rule on automatic, an update `asks_first` for an embedding model (tiers/
apply_update.py). For one about engines: an image or video model has no default engine but
as GGUF, and a model for sound has none (catalog/engine_support.py).
Nothing else that decides about copies or serving reads it.
"""

from __future__ import annotations

from modelharbor.catalog.models import Artifact
from modelharbor.sources.base import ModelDetail, Source, read_base_type, sound_engines
from modelharbor.sources.engine_hint import has_default
from modelharbor.sources.model_type import ModelType


def known(art: Artifact | None) -> bool:
    """Whether the artifact has a type, "unknown" being none."""
    return art is not None and art.model_type not in (None, "unknown")


def asks_first(kind: str | None) -> bool:
    """Whether the update of a model of this type waits for the user with the update rule on
    automatic too (docs/tiering.md, "Embedding models ask first"): an embedding model, and
    one whose type no source read has settled. "unknown" is settled: the source was read and
    names no type, so nothing says that this is an embedding model."""
    return kind in (None, "embedding")


def inherit(new: Artifact, old: Artifact) -> None:
    """Start `new`, another revision of the same repository, with `old`'s type unless it
    has one of its own."""
    if not known(new) and old.model_type is not None:
        new.model_type = old.model_type


def _settled(art: Artifact | None) -> bool:
    """Whether the recorded type can stand when the repository names none. "audio" was one
    type for every model for sound until issue 455 split it, so it is asked for again; a
    source that says no more leaves it."""
    return known(art) and art.model_type != "audio"


class SourceType:
    """The type one read of a repository gives its artifacts. The base model is read at most
    once, and only for an artifact without a settled type in a repository that names no
    task."""

    def __init__(self, source: Source, detail: ModelDetail):
        self._source, self._detail = source, detail
        self._read = False
        self._base: ModelType | None = None

    def ask(self, before: Artifact | None) -> None:
        """Make the read recording needs, if any, ahead of a database write: `before` is
        the entry the artifact continues, None for a new one."""
        if self._detail.summary.model_type == "unknown" and not _settled(before) \
                and not self._read:
            self._base, self._read = read_base_type(self._source, self._detail), True

    def of(self, art: Artifact) -> str | None:
        """The type `record` leaves on `art`; None when nothing has settled it."""
        kind: ModelType | None = self._detail.summary.model_type
        if kind == "unknown":
            if _settled(art):
                return art.model_type
            self.ask(art)
            kind = self._base
            if kind == "unknown" and known(art):
                return art.model_type
        # None: the base could not be read, so nothing is settled
        return art.model_type if kind is None else kind

    def record(self, art: Artifact) -> None:
        """Set the type on `art`, and the engines that follow from it."""
        art.model_type = self.of(art)
        self._engines(art)

    def _engines(self, art: Artifact) -> None:
        """A model without a default engine (`has_default`) that names one only as its format's
        default, or none, names what the source's files are for instead, or no engine (issues
        436, 455 and 468): a new entry gets the default before its type is known, one from
        before the hint kept it, and one no engine was known for may have one now."""
        from modelharbor.catalog import registry, updates  # they import this module

        if has_default(art.format, art.model_type) or not registry.named_by_default(art):
            return
        found = updates.variant_for(art, self._detail.variants)
        if found is not None:
            art.engines = sound_engines(self._detail, found, art.model_type)
