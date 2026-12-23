"""The model type recorded with an artifact (docs/model-browser.md, "Model type").

`Artifact.model_type` is empty until a source read settled it, and "unknown" once one did
and found no type. In order: the task the repository names itself, else the type already
recorded, else its base model's task. So a source that cannot be read, or names no task any
more, never clears a type. For display and search only: nothing that decides about copies
or serving reads it.
"""

from __future__ import annotations

from modelharbor.catalog.models import Artifact
from modelharbor.sources.base import ModelDetail, Source, read_base_type
from modelharbor.sources.model_type import ModelType


def known(art: Artifact | None) -> bool:
    """Whether the artifact has a type, "unknown" being none."""
    return art is not None and art.model_type not in (None, "unknown")


def inherit(new: Artifact, old: Artifact) -> None:
    """Start `new`, another revision of the same repository, with `old`'s type unless it
    has one of its own."""
    if not known(new) and old.model_type is not None:
        new.model_type = old.model_type


class SourceType:
    """The type one read of a repository gives its artifacts. The base model is read at most
    once, and only for an artifact without a type in a repository that names no task."""

    def __init__(self, source: Source, detail: ModelDetail):
        self._source, self._detail = source, detail
        self._read = False
        self._base: ModelType | None = None

    def ask(self, before: Artifact | None) -> None:
        """Make the read recording needs, if any, ahead of a database write: `before` is
        the entry the artifact continues, None for a new one."""
        if self._detail.summary.model_type == "unknown" and not known(before) \
                and not self._read:
            self._base, self._read = read_base_type(self._source, self._detail), True

    def record(self, art: Artifact) -> None:
        kind: ModelType | None = self._detail.summary.model_type
        if kind == "unknown":
            if known(art):
                return
            self.ask(art)
            kind = self._base
        if kind is not None:   # None: the base could not be read, so nothing is settled
            art.model_type = kind
