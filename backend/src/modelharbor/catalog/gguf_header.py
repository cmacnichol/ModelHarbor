"""What the headers of GGUF files say of the memory they need: whether a model has a per-layer
embedding ("engram", PLE) table that llama.cpp reads from the file as it needs its rows and
does not keep in memory (docs/model-browser.md, "Size in memory"; issue 377).

`on_demand` is the rule, pure, on the raw facts. The facts are kept by file hash (`load`,
`keep`) and read at the source (`read`), which is a few hundred bytes to about 16 MB a file:
the tensor list comes after the vocabulary. So the 256 KiB that hold the architecture come
first, and only a model of `ARCHITECTURES` is read further.

The front door reserves less memory by the number, so in every doubt there is none.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator, MutableMapping, Sequence
from contextlib import closing
from itertools import chain
from typing import NamedTuple, Protocol

from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from modelharbor.agent import gguf
from modelharbor.catalog.models import GgufHeader
from modelharbor.sources.base import Source, SourceUnavailable
from modelharbor.sources.variants import companion_tables, is_trunk

# llama.cpp v1.3.0 (f1abd29): the architectures that mark the table to be read on demand
# (gemma3n has the same table and keeps it), and the size it has to exceed for
# `--lazy-mode auto`. On Apple silicon since v0.7.0; the front door knows its version.
ARCHITECTURES = frozenset({"qwen4exp", "gemma4", "deepseek41", "hy_v4_flash"})
MIN_BYTES = 4 * 2**30
START_BYTES = 256 * 2**10       # the model's own keys are in the first 4 KB
# Without this key, or with 0, llama.cpp makes no table (Gemma 4 31B).
_WIDTH = "embedding_length_per_layer_input"


class File(Protocol):
    path: str
    size: int | None
    sha256: str | None


class Header(NamedTuple):
    """What one file says, as `GgufHeader` keeps it."""

    architecture: str | None = None
    table_bytes: int | None = None


Headers = MutableMapping[str, Header]       # by sha256


def _large(files: Iterable[File]) -> list[File]:
    """The files that can hold such a table at all. One of unknown size counts."""
    return [f for f in files if f.size is None or f.size > MIN_BYTES]


def _header(headers: Headers, f: File) -> Header | None:
    return headers.get(f.sha256.lower()) if f.sha256 else None


def on_demand(main: File, files: Sequence[File], headers: Headers) -> int | None:
    """The bytes of `files`, a model's parts or the table it is served with, that llama.cpp
    reads as needed: 0 for none, None when that is not known. `main` is the model's first
    part, which alone names the architecture."""
    large = _large(files)
    if not large:
        return 0
    head = _header(headers, main)
    if head is None or head.architecture is None:
        return None
    if head.architecture not in ARCHITECTURES:
        return 0
    sizes = [h.table_bytes if (h := _header(headers, f)) else None for f in large]
    tables = [n for n in sizes if n]
    if len(tables) == 1:
        return tables[0] if tables[0] > MIN_BYTES else 0
    return 0 if not tables and None not in sizes else None


def unread(main: File, files: Sequence[File], headers: Headers) -> bool:
    """Whether `read` can still find out more. Not without a hash to keep it by, or a size."""
    if on_demand(main, files, headers) is not None or not all(
            f.sha256 and f.size for f in (main, *files)):
        return False
    if (head := _header(headers, main)) is None:
        return True
    return head.architecture is not None and any(      # else its start was read and names none
        (h := _header(headers, f)) is None or h.table_bytes is None for f in _large(files))


def of_start(data: bytes) -> Header:
    """What the start of a model's first file says: its architecture, and already that it has
    no table when its own keys give one no width."""
    meta = gguf.metadata(data)
    name = gguf.clean(meta.architecture, 100)      # text from a file
    none = name in ARCHITECTURES and meta.settled and meta.own().get(_WIDTH, 0) == 0
    return Header(name, 0 if none else None)


class NoFile(SourceUnavailable):
    """The source has no such file, or not that commit."""


def read(source: Source, repo: str, revision: str, main: File, files: Sequence[File],
         headers: Headers, check: Callable[[], None] = lambda: None) -> None:
    """Read at `revision` what `on_demand` lacks, into `headers`. Of a numbered set the later
    parts come first: their headers are short, and the table is usually there. `check` is
    called before each piece and may raise. Raises SourceError; what was read before is kept."""
    start = read_main(source, repo, revision, main, headers, check)
    for f in reversed(_large(files)):
        if not unread(main, files, headers):
            return
        have = _header(headers, f)
        if have is not None and have.table_bytes is not None:
            continue
        first = start if f is main and start is not None else _start(
            source, repo, revision, f, check)
        headers[_key(f)] = Header((have or of_start(first)).architecture,
                                  _table(source, repo, revision, f, first, check))


def read_main(source: Source, repo: str, revision: str, main: File, headers: Headers,
              check: Callable[[], None] = lambda: None) -> bytes | None:
    """The same for the architecture alone. Returns the start of the file if it was read."""
    if _header(headers, main) is not None or not main.sha256:
        return None
    start = _start(source, repo, revision, main, check)
    headers[_key(main)] = of_start(start)
    return start


def _key(f: File) -> str:
    return (f.sha256 or "").lower()


def _start(source: Source, repo: str, revision: str, f: File,
           check: Callable[[], None]) -> bytes:
    check()
    data = source.file_start(repo, revision, f.path, START_BYTES)
    if data is None:
        raise NoFile(f"{repo} has no {f.path} at {revision}", repo, revision)
    return data


def _table(source: Source, repo: str, revision: str, f: File, first: bytes,
           check: Callable[[], None]) -> int:
    """The table's size. The rest of the file is asked for only when `first` is not enough."""
    def rest() -> Iterator[bytes]:
        with closing(source.file_rest(repo, revision, f.path, len(first),
                                      gguf.HEADER_LIMIT)) as pieces:
            for piece in pieces:
                check()
                yield piece

    with closing(rest()) as more:
        try:
            return gguf.table_bytes(chain([first], more), f.size or 0)
        except EOFError as e:
            raise SourceUnavailable(f"the source sent only a part of {f.path} in {repo}",
                                    repo, revision) from e


def until(seconds: float) -> Callable[[], None]:
    """A `check` that ends a read once `seconds` have passed."""
    end = time.monotonic() + seconds

    def check() -> None:
        if time.monotonic() > end:
            raise SourceUnavailable("reading the headers took too long")
    return check


def load(session: Session, files: Iterable[File]) -> dict[str, Header]:
    """What is kept of these files."""
    keys = {_key(f) for f in files if f.sha256}
    return {h.sha256: Header(h.architecture, h.table_bytes) for h in session.scalars(
        select(GgufHeader).where(GgufHeader.sha256.in_(keys)))} if keys else {}


def keep(session: Session, headers: Headers) -> None:
    """Keep them; the caller commits. An upsert, since two reads may end at once, and one that
    stopped earlier takes nothing away."""
    insert = (postgresql if session.get_bind().dialect.name == "postgresql" else sqlite).insert
    for key, header in sorted(headers.items()):   # one order: no deadlock
        new = insert(GgufHeader).values(sha256=key, **header._asdict())
        session.execute(new.on_conflict_do_update(index_elements=["sha256"], set_={
            c: func.coalesce(new.excluded[c], getattr(GgufHeader, c))
            for c in ("architecture", "table_bytes")}))


def is_strata(paths: Iterable[str]) -> bool:
    """A Strata build: another engine's, to which none of this applies."""
    return any(is_trunk(p) for p in paths)


def tables_of(files: Iterable[File], repo: str) -> list[File]:
    """The companion tables among the files of a split build from `repo`."""
    files = list(files)
    tables = companion_tables((f.path for f in files), repo)
    return [f for f in files if f.path in tables]
