"""Read a GGUF file's header metadata as a match hint for a found model.

A hint says what the file claims to be: its name, base name, quantization, who quantized it,
and the source repositories it names. It never proves anything: a match still needs names
and sizes to agree with a commit, and an import still hashes. Hint text is untrusted data
from a file: it is cleaned, bounded, shown as plain text and used only as search input.

`parse` is pure: bytes in, a hint or None out. `read_header` reads a hint from an open file
in steps, and `read_hint` opens a file under a tier root for it. All three share one parser,
which says when it ran out of bytes apart from when the bytes are not a readable header.

How much is read (issue 61). A GGUF file is the fixed header (24 bytes), the metadata
key-value pairs, the tensor infos (one per tensor: name, dimensions, type, offset; at least
24 bytes each), padding, then the tensor data. Only the metadata is wanted. The parser is a
generator that resumes where it stopped: when it runs out of bytes it yields `need`, the
fewest bytes from the start of the file that the metadata can take given what it has read
and the counts and lengths declared so far, and `room`, `need` plus 24 bytes per declared
tensor; in a well-formed file the tensor data starts at or after `room`. It is then sent the
next bytes, appended to its buffer; nothing is read twice. The first read is the fixed
header. Each later read ends at `need` at least and at `room` at most, and within that at
`FIRST_STEP` (64 KiB) or twice the bytes read so far, whichever is larger. So a read is as
large as the doubling allows without reaching tensor data, and the bytes read past the end
of the metadata are at most 24 per declared tensor, all of them tensor infos (names and
shapes): no tensor data is read. (Measured on real files: 2.5 to 20 KB past the metadata.)
A file that declares no tensors has no tensor data, and its steps are not cut back. Nothing
is read past the limit (`HEADER_LIMIT`, 32 MiB) or the file's size: a header whose declared
counts or lengths put the end of its metadata past the limit gives no hint at once, without
reading further, and so does one that would need more than `MAX_READS` reads.

The file layout, value types and key names come from the GGUF specification
(ggml-org/ggml, `docs/gguf.md`) and gguf-py's `gguf/constants.py` (ggml-org/llama.cpp:
`Keys.General`, `GGUFValueType`, `LlamaFileType`), both read at their default branches on
2026-12-12 (llama.cpp commit e578dff). `general.source.huggingface.repository` is in
neither today: it was gguf-py's `SOURCE_HF_REPO` (tag b2700) and older files still carry
it, so it is read too.
"""

from __future__ import annotations

import dataclasses
import os
import re
import stat
import struct
import unicodedata
from collections.abc import Callable, Generator, Iterable
from pathlib import Path
from typing import Any, BinaryIO

# At most this many bytes are read per GGUF variant. The metadata section holds the
# tokenizer (a vocabulary of up to ~260k strings, scores, types and merges): 6-11 MB for
# Llama 3, Qwen3 and Qwen3.5 files, and about 15.8 MB for Gemma 4 files (measured on real
# files, 2026-12-12). The limit leaves about twice the largest seen; reading stops where
# the metadata ends, so it costs nothing on a file that needs less. Metadata that does not
# end within it gives no hint.
HEADER_LIMIT = 32 * 2**20
# The first step after the fixed header; each later step is twice the bytes read so far.
# Both are cut back to `room` so that no step reaches tensor data.
FIRST_STEP = 64 * 2**10
# Reads of one header at most. A real header takes a few dozen at most (each read ends at
# the parser's lower bound or past it, and that bound closes on the end of the metadata
# geometrically); a header that needs more gives no hint rather than many tiny reads.
MAX_READS = 256

# Bounds on each hint field, in characters: a hint adds at most 1,340 to a scan report page.
NAME_MAX = 200
QUANT_MAX = 40
BY_MAX = 100
REPO_MAX = 200
REPOS_MAX = 4

_MAGIC = b"GGUF"
_VERSIONS = (2, 3)          # v1 used 32-bit counts; a big-endian file reads as another number
_KEY_MAX = 65535            # the specification's bound on a key's length
_ARRAY_DEPTH = 2            # arrays of arrays are allowed; deeper nesting is refused
_KEEP_BYTES = 4 * NAME_MAX  # at most this much of a kept string is decoded
# The tensor some engines read from the file as needed (catalog/on_demand.py).
TABLE = "per_layer_token_embd.weight"
KEEP_ITEMS = 1024           # a longer list is a vocabulary's, not one number for each layer

# The fewest bytes each part takes: the fixed header (magic, version, tensor count, key-value
# count); a key-value pair (key length 8, type 4, smallest value 1); an array value (element
# type 4, count 8); a string (length 8); a tensor info (name length 8, dimension count 4,
# type 4, offset 8).
_HEADER = struct.Struct("<4sIQQ")
_KV_MIN, _ARRAY_MIN, _STRING_MIN, _TENSOR_INFO_MIN = 13, 12, 8, 24
_DIMS_MAX = 4               # of a tensor
_ALIGNMENT = 32             # of the tensor data, when the file names no other
_NO_TENSORS = 2**64         # `room` past the metadata when a file declares no tensors

# GGUFValueType: fixed-size types and their sizes; 8 is a string, 9 an array.
_FIXED = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_INT = {t: struct.Struct(f) for t, f in
        {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 10: "<Q", 11: "<q"}.items()}
_U8, _BOOL, _STRING, _ARRAY = 0, 7, 8, 9
_U32 = struct.Struct("<I")
_U64 = struct.Struct("<Q")

# LlamaFileType (gguf-py constants.py), without the MOSTLY_/ALL_ prefix. 4-6 and 33-35 are
# no longer written but older files may carry them; GUESSED (1024) says nothing.
FILE_TYPES = {
    0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 4: "Q4_1_SOME_F16", 5: "Q4_2", 6: "Q4_3",
    7: "Q8_0", 8: "Q5_0", 9: "Q5_1", 10: "Q2_K", 11: "Q3_K_S", 12: "Q3_K_M", 13: "Q3_K_L",
    14: "Q4_K_S", 15: "Q4_K_M", 16: "Q5_K_S", 17: "Q5_K_M", 18: "Q6_K", 19: "IQ2_XXS",
    20: "IQ2_XS", 21: "Q2_K_S", 22: "IQ3_XS", 23: "IQ3_XXS", 24: "IQ1_S", 25: "IQ4_NL",
    26: "IQ3_S", 27: "IQ3_M", 28: "IQ2_S", 29: "IQ2_M", 30: "IQ4_XS", 31: "IQ1_M",
    32: "BF16", 33: "Q4_0_4_4", 34: "Q4_0_4_8", 35: "Q4_0_8_8", 36: "TQ1_0", 37: "TQ2_0",
    38: "MXFP4_MOE", 39: "NVFP4", 40: "Q1_0", 41: "Q2_0", 42: "F8_E4M3",
}

_TEXT_KEYS = {"general.name": "name", "general.basename": "basename",
              "general.quantized_by": "quantized_by"}
# Keys whose value may name a repository, in the order a hint lists them.
_REPO_KEYS = ("general.repo_url", "general.source.repo_url",
              "general.source.huggingface.repository")
_BASE_REPO = re.compile(r"^general\.base_model\.(\d{1,4})\.repo_url$")
_FILE_TYPE = "general.file_type"
# What a projector (`mmproj`) is for (llama.cpp's gguf-py constants.py, read 2026-12-31).
_VISION = "clip.has_vision_encoder"
_ENCODERS = (_VISION, "clip.has_audio_encoder", "clip.has_gen_audio_encoder")

_PART = r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}"
_REPO_ID = re.compile(rf"^({_PART})/({_PART})$")
_HF_URL = re.compile(rf"^https?://(?:www\.)?(?:huggingface\.co|hf\.co)/(?:models/)?"
                     rf"({_PART})/({_PART})(?:[/?#].*)?$", re.IGNORECASE)
_NOT_OWNERS = {"datasets", "spaces", "models", "docs", "api", "collections"}


class _Bad(Exception):
    """The bytes are not a header this reads, whatever follows them."""


# What a header that is not one this reads raises while it is parsed.
_ERRORS = (_Bad, struct.error, ValueError, OverflowError, RecursionError)

# What the parser yields when it runs out of bytes: (need, room), see the module docstring.
# It is then sent the next bytes of the file, never an empty chunk.
_Steps = Generator[tuple[int, int], bytes, Any]


class _Reader:
    """A cursor over a buffer that grows. Every method that reads is a generator: when the
    bytes it needs are not in the buffer it yields (need, room) until they are, so nothing
    is sliced, unpacked or looped over before the bytes for it have been read."""

    def __init__(self) -> None:
        self.data = bytearray()     # the file from its first byte; only ever appended to
        self.pos = 0
        self.rest = 0               # fewest bytes the metadata takes after the current item
        self.gap = 0                # fewest bytes from the metadata's end to tensor data

    def wait(self, n: int) -> _Steps:
        """Until `n` bytes from the cursor are in the buffer, ask for more."""
        if n < 0:
            raise _Bad
        while len(self.data) - self.pos < n:
            need = self.pos + n + self.rest
            chunk = yield need, need + self.gap
            if not chunk:
                raise _Bad
            self.data += chunk

    def skip(self, n: int) -> _Steps:
        yield from self.wait(n)
        self.pos += n

    def num(self, fmt: struct.Struct) -> _Steps:
        yield from self.wait(fmt.size)
        (v,) = fmt.unpack_from(self.data, self.pos)
        self.pos += fmt.size
        return int(v)

    def string(self, keep: int = 0) -> _Steps:
        """A GGUF string; its first `keep` bytes decoded, or None when `keep` is 0. The
        declared length is waited for before anything is sliced."""
        n = yield from self.num(_U64)
        yield from self.wait(n)
        raw = bytes(self.data[self.pos:self.pos + min(n, keep)])
        self.pos += n
        return raw.decode("utf-8", errors="replace") if keep else None

    def value(self, vtype: int, depth: int = 0) -> _Steps:
        """Skip one value of `vtype` without keeping it."""
        if vtype in _FIXED:
            yield from self.skip(_FIXED[vtype])
        elif vtype == _STRING:
            yield from self.string()
        elif vtype == _ARRAY:
            if depth >= _ARRAY_DEPTH:
                raise _Bad
            etype = yield from self.num(_U32)
            count = yield from self.num(_U64)
            if etype in _FIXED:
                yield from self.skip(count * _FIXED[etype])
            elif etype == _STRING:
                yield from self.strings(count)
            elif etype == _ARRAY:
                # Every element takes at least 12 bytes: those are read before the loop.
                yield from self.wait(count * _ARRAY_MIN)
                outer = self.rest
                for i in range(count):
                    self.rest = outer + _ARRAY_MIN * (count - 1 - i)
                    yield from self.value(etype, depth + 1)
                self.rest = outer
            else:
                raise _Bad
        else:
            raise _Bad

    def kept(self, vtype: int) -> _Steps:
        """One value of `vtype` as `Metadata.values` has it."""
        if vtype == _STRING:
            return (yield from self.string(keep=_KEEP_BYTES))
        if vtype == _BOOL:
            return bool((yield from self.num(_INT[_U8])))
        if vtype in _INT:
            return (yield from self.num(_INT[vtype]))
        if vtype == _ARRAY:
            yield from self.wait(_ARRAY_MIN)
            (etype,) = _U32.unpack_from(self.data, self.pos)
            (count,) = _U64.unpack_from(self.data, self.pos + _U32.size)
            if count <= KEEP_ITEMS and (etype in _INT or etype == _BOOL):
                self.pos += _ARRAY_MIN
                items = []
                for _ in range(count):
                    items.append((yield from self.kept(etype)))
                return items
        yield from self.value(vtype)
        return None

    def strings(self, count: int) -> _Steps:
        """Skip an array of `count` strings (a vocabulary) by their lengths, never decoded.
        Every string takes at least 8 bytes: those are read before the loop."""
        yield from self.wait(count * _STRING_MIN)
        outer, data, pos = self.rest, self.data, self.pos
        for i in range(count):
            if len(data) - pos < _STRING_MIN:
                self.pos, self.rest = pos, outer + _STRING_MIN * (count - 1 - i)
                yield from self.wait(_STRING_MIN)
            (n,) = _U64.unpack_from(data, pos)
            pos += _STRING_MIN
            if len(data) - pos < n:
                self.pos, self.rest = pos, outer + _STRING_MIN * (count - 1 - i)
                yield from self.wait(n)
            pos += n
        self.pos, self.rest = pos, outer


def clean(text: Any, limit: int) -> str | None:
    """Text from a file made fit to show: no control or format characters, single spaces,
    at most `limit` characters; None when nothing is left."""
    if not isinstance(text, str):
        return None
    kept = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text[:4 * limit])
    out = " ".join(kept.split())[:limit].strip()
    return out or None


def repo_id(value: Any) -> str | None:
    """`owner/name` of a Hugging Face repository a value names (an id or a model URL), or
    None. Anything else (a GitHub URL, a dataset, a path) is not a repository hint."""
    if not isinstance(value, str) or len(value) > 2 * REPO_MAX:
        return None
    text = value.strip()
    m = _REPO_ID.match(text) or _HF_URL.match(text)
    if m is None:
        return None
    owner, name = m.group(1), m.group(2)
    if name.endswith(".git"):
        name = name[:-4]
    if owner.lower() in _NOT_OWNERS or ".." in owner or ".." in name or not name:
        return None
    return f"{owner}/{name}"[:REPO_MAX]


def parse(data: bytes) -> dict[str, Any] | None:
    """The hint in a GGUF header, or None: not GGUF, a version this does not read, metadata
    that does not end within `data`, an unknown value type, absurd counts or lengths, or no
    field worth keeping. Never raises for any input."""
    hint: dict[str, Any] | None = _at_once(_header(), data)
    return hint


@dataclasses.dataclass
class Metadata:
    """What the start of a GGUF file states. Not a hint: it is read from the source's file at
    the lock's commit, never at a scan.

    `values` has every key that was read, in the file's order: whole numbers, booleans and
    lists of them (up to `KEEP_ITEMS`), and the start of a string. None stands for a value
    that is there and not kept (a fraction, a vocabulary). `settled`: the metadata was read up
    to its end or to the tokenizer, which the model's own keys come before, so a key that is
    not in `values` is not in the file (41 real files, 2026-12-29; 60 more, 2027-01-01)."""

    values: dict[str, Any] = dataclasses.field(default_factory=dict)
    settled: bool = False

    @property
    def architecture(self) -> str | None:
        value = self.values.get("general.architecture")
        return value if isinstance(value, str) else None

    def own(self) -> dict[str, Any]:
        """The keys of the file's own architecture, without its name in front."""
        prefix = f"{self.architecture}."
        return {key.removeprefix(prefix): value for key, value in self.values.items()
                if key.startswith(prefix)}


def metadata(data: bytes) -> Metadata:
    """The metadata in the start of a GGUF file, as far as `data` has it; nothing for a file
    that is no GGUF. The model's own keys are within the first 4 KB of a real file, and the
    vocabulary that follows need not be there. Never raises for any input."""
    out = Metadata()
    _at_once(_metadata(_Reader(), out), data)
    return out


def encoders(data: bytes) -> tuple[bool, bool] | None:
    """Whether a projector holds an encoder for images and one for sound (either way, in or
    out), by the `clip.has_*_encoder` keys in the start of its file. None: not GGUF, or its
    metadata does not end within `data`, unless it said images before."""
    has: set[str] = set()
    if _at_once(_encoders(has), data) is None and _VISION not in has:
        return None
    return _VISION in has, bool(has - {_VISION})


def _at_once(steps: _Steps, data: bytes) -> Any:
    """What the parser returns for `data`, all there is; None when it needs more or fails."""
    try:
        next(steps)
        if data:
            steps.send(bytes(data))     # all of it at once; asking again means it ran out
        return None
    except StopIteration as done:
        return done.value
    except _ERRORS:
        return None
    finally:
        steps.close()


def read_header(read: Callable[[int], bytes], cap: int) -> dict[str, Any] | None:
    """The hint in the header that `read` returns from its first byte on, read in the steps
    the module docstring describes and never more than `cap` bytes in all (pass the smaller
    of the limit and the file's size). `read(n)` returns at most `n` bytes, fewer only at
    the end of the file. An error `read` raises is passed on; nothing else raises."""
    steps = _header()
    have = 0
    reads = 0
    try:
        need, room = next(steps)
        while True:
            if need > cap or reads >= MAX_READS:
                return None
            step = max(FIRST_STEP, 2 * have)
            want = min(cap, max(need, min(step, room))) - have
            chunk = _read_up_to(read, want)
            reads += 1
            if len(chunk) < want:       # the file ended before `cap`
                cap = have + len(chunk)
                if not chunk:
                    return None
            have += len(chunk)
            need, room = steps.send(chunk)
    except StopIteration as done:
        hint: dict[str, Any] | None = done.value
        return hint
    except _ERRORS:
        return None
    finally:
        steps.close()


def _read_up_to(read: Callable[[int], bytes], n: int) -> bytes:
    """Up to `n` bytes from `read`, fewer only at the end of the file."""
    parts: list[bytes] = []
    got = 0
    while got < n:
        part = read(n - got)[:n - got]
        if not part:
            break
        parts.append(part)
        got += len(part)
    return b"".join(parts)


def _header() -> _Steps:
    r = _Reader()
    yield from r.wait(_HEADER.size)
    magic, version, tensors, count = _HEADER.unpack_from(r.data, 0)
    r.pos = _HEADER.size
    if magic != _MAGIC or version not in _VERSIONS:
        return None
    r.gap = _TENSOR_INFO_MIN * tensors if tensors else _NO_TENSORS
    # Every key-value pair takes at least 13 bytes: those are read before the loop.
    yield from r.wait(count * _KV_MIN)
    texts: dict[str, str] = {}
    repos: dict[str, str] = {}      # key -> repository, kept in the order of _REPO_KEYS
    bases: list[tuple[int, str]] = []
    file_type: str | None = None
    for i in range(count):
        r.rest = _KV_MIN * (count - 1 - i)
        n = yield from r.num(_U64)
        if n > _KEY_MAX:
            return None
        yield from r.wait(n)
        key = bytes(r.data[r.pos:r.pos + n]).decode("ascii", errors="replace")
        r.pos += n
        vtype = yield from r.num(_U32)
        want_text = key in _TEXT_KEYS or key in _REPO_KEYS or _BASE_REPO.match(key)
        if vtype == _STRING and want_text:
            text = yield from r.string(keep=_KEEP_BYTES)
            if key in _TEXT_KEYS:
                limit = BY_MAX if key == "general.quantized_by" else NAME_MAX
                if (v := clean(text, limit)) is not None:
                    texts[_TEXT_KEYS[key]] = v
            elif (repo := repo_id(text)) is not None:
                if key in _REPO_KEYS:
                    repos[key] = repo
                elif (m := _BASE_REPO.match(key)) is not None:
                    bases.append((int(m.group(1)), repo))
        elif key == _FILE_TYPE and vtype in _INT:
            file_type = FILE_TYPES.get((yield from r.num(_INT[vtype])))
        else:
            yield from r.value(vtype)
    found = [repos[k] for k in _REPO_KEYS if k in repos] + [repo for _, repo in sorted(bases)]
    hint: dict[str, Any] = dict(texts)
    if file_type is not None:
        hint["file_type"] = file_type
    if found:
        hint["repos"] = list(dict.fromkeys(found))[:REPOS_MAX]
    return hint or None


def _metadata(r: _Reader, out: Metadata) -> _Steps:
    """Fills `out` as it reads, so what came before the bytes ran out is there. Leaves the
    reader at the end of the metadata, where the tensor infos start."""
    yield from r.wait(_HEADER.size)
    magic, version, _, count = _HEADER.unpack_from(r.data, 0)
    r.pos = _HEADER.size
    if magic != _MAGIC or version not in _VERSIONS:
        raise _Bad
    for _ in range(count):
        n = yield from r.num(_U64)
        if n > _KEY_MAX:
            raise _Bad
        yield from r.wait(n)
        key = bytes(r.data[r.pos:r.pos + n]).decode("ascii", errors="replace")
        r.pos += n
        out.settled = out.settled or key.startswith("tokenizer.")
        vtype = yield from r.num(_U32)
        out.values[key] = yield from r.kept(vtype)
    out.settled = True


def table_bytes(chunks: Iterable[bytes], size: int) -> int:
    """The bytes that `TABLE` takes in a GGUF file of `size` bytes, by the offsets in its
    tensor list, so that no type of tensor has to be known. `chunks` is the file from its
    first byte; no more of them is taken than the list needs, and none past `HEADER_LIMIT`.
    0 when it has no such tensor, and when the list cannot be read or makes no sense. Raises
    EOFError when `chunks` end before the list does."""
    steps = _table(size)
    try:
        need, _ = next(steps)
        for chunk in chunks:
            if need > min(size, HEADER_LIMIT):
                return 0
            if chunk:
                need, _ = steps.send(chunk)
        if need > min(size, HEADER_LIMIT):
            return 0
        raise EOFError("the file ended within its header")
    except StopIteration as done:
        return int(done.value)
    except _ERRORS:
        return 0
    finally:
        steps.close()


def _table(size: int) -> _Steps:
    r, meta = _Reader(), Metadata()
    yield from _metadata(r, meta)
    (_, _, count, _) = _HEADER.unpack_from(r.data, 0)
    yield from r.wait(count * _TENSOR_INFO_MIN)
    offsets: list[int] = []
    at = None
    for i in range(count):
        r.rest = _TENSOR_INFO_MIN * (count - 1 - i)
        name = yield from r.string(keep=len(TABLE) + 1)
        dims = yield from r.num(_U32)
        if dims > _DIMS_MAX:
            raise _Bad
        yield from r.skip(8 * dims + _U32.size)     # the dimensions and the type
        offsets.append((yield from r.num(_U64)))
        if name == TABLE:
            if at is not None:
                raise _Bad
            at = offsets[-1]
    if at is None:
        return 0
    align = meta.values.get("general.alignment", _ALIGNMENT)
    if type(align) is not int or align <= 0:
        raise _Bad
    end = size - -(-r.pos // align) * align     # of the tensor data, which starts aligned
    if max(offsets) > end or offsets.count(at) > 1:
        raise _Bad
    return min((o for o in offsets if o > at), default=end) - at


def _encoders(has: set[str]) -> _Steps:
    """Adds to `has` the key of each encoder the file holds. Ends with True once it has one
    for images and one for sound, which settles it, else at the end of the metadata."""
    r = _Reader()
    yield from r.wait(_HEADER.size)
    magic, version, _, count = _HEADER.unpack_from(r.data, 0)
    r.pos = _HEADER.size
    if magic != _MAGIC or version not in _VERSIONS:
        return None
    for _ in range(count):
        n = yield from r.num(_U64)
        if n > _KEY_MAX:
            return None
        yield from r.wait(n)
        key = bytes(r.data[r.pos:r.pos + n]).decode("ascii", errors="replace")
        r.pos += n
        vtype = yield from r.num(_U32)
        if key in _ENCODERS and vtype == _BOOL:
            yield from r.wait(1)
            if r.data[r.pos] != 0:
                has.add(key)
            r.pos += 1
            if _VISION in has and len(has) > 1:
                return True
        else:
            yield from r.value(vtype)
    return True


def checked(hint: Any) -> dict[str, Any] | None:
    """A hint as another process reported it, cleaned and bounded the same way, or None for
    one that is missing or malformed (a hint is optional: a bad one is dropped, the found
    model is kept)."""
    if not isinstance(hint, dict):
        return None
    out: dict[str, Any] = {}
    for field, limit in (("name", NAME_MAX), ("basename", NAME_MAX),
                         ("file_type", QUANT_MAX), ("quantized_by", BY_MAX)):
        if (v := clean(hint.get(field), limit)) is not None:
            out[field] = v
    repos = hint.get("repos")
    if isinstance(repos, list):
        ids = [r for r in (repo_id(x) for x in repos[:REPOS_MAX]) if r is not None]
        if ids:
            out["repos"] = list(dict.fromkeys(ids))
    return out or None


HEADER_BYTES = _HEADER.size   # all that `tensor_count` needs


def tensor_count(data: bytes) -> int | None:
    """How many tensors the file that starts with `data` lists, or None when that is no
    readable GGUF header."""
    if len(data) < HEADER_BYTES:
        return None
    magic, version, tensors, _ = _HEADER.unpack_from(data, 0)
    return tensors if magic == _MAGIC and version in _VERSIONS else None


def read_tensor_count(path: Path, root: Path) -> int | None:
    """`tensor_count` of a file under a tier root: its first 24 bytes, under the rules of
    `read_hint`."""
    return _read_safely(path, root, lambda fh, _size: tensor_count(fh.read(HEADER_BYTES)))


def read_hint(path: Path, root: Path, limit: int = HEADER_LIMIT) -> dict[str, Any] | None:
    """Read one GGUF file's header hint: the file is opened once, read-only, and read forward
    in steps (`read_header`), at most `limit` bytes. A link that leads out of the tier root,
    anything but a regular file, and a file that cannot be read give no hint; nothing here
    fails a scan."""
    return _read_safely(path, root, lambda fh, size: read_header(fh.read, min(limit, size)))


def _read_safely[T](path: Path, root: Path,
                    read: Callable[[BinaryIO, int], T | None]) -> T | None:
    try:
        real = Path(os.path.realpath(path))
        if not real.is_relative_to(Path(os.path.realpath(root))):
            return None
        if not stat.S_ISREG(real.stat().st_mode):
            return None
        with open(real, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            return read(fh, st.st_size)
    except (OSError, ValueError):
        return None
