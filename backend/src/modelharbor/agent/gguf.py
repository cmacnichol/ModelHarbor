"""Read a GGUF file's header metadata as a match hint for a found model.

A hint says what the file claims to be: its name, base name, quantization, who quantized it,
and the source repositories it names. It never proves anything: a match still needs names
and sizes to agree with a commit, and an import still hashes. Hint text is untrusted data
from a file: it is cleaned, bounded, shown as plain text and used only as search input.

`parse` is pure: bytes in, a hint or None out. `read_hint` makes the one bounded read.

The file layout, value types and key names come from the GGUF specification
(ggml-org/ggml, `docs/gguf.md`) and gguf-py's `gguf/constants.py` (ggml-org/llama.cpp:
`Keys.General`, `GGUFValueType`, `LlamaFileType`), both read at their default branches on
2026-12-12 (llama.cpp commit e578dff). `general.source.huggingface.repository` is in
neither today: it was gguf-py's `SOURCE_HF_REPO` (tag b2700) and older files still carry
it, so it is read too.
"""

from __future__ import annotations

import os
import re
import stat
import struct
import unicodedata
from pathlib import Path
from typing import Any

# One read of at most this many bytes per GGUF variant. The metadata section holds the
# tokenizer (a vocabulary of up to ~260k strings, scores, types and merges: about 6-7 MB for
# the largest common vocabularies), so the limit leaves room for about twice that. Metadata
# that does not end within it gives no hint.
HEADER_LIMIT = 16 * 2**20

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

# GGUFValueType: fixed-size types and their sizes; 8 is a string, 9 an array.
_FIXED = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_INT = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 10: "<Q", 11: "<q"}
_STRING, _ARRAY = 8, 9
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

_PART = r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}"
_REPO_ID = re.compile(rf"^({_PART})/({_PART})$")
_HF_URL = re.compile(rf"^https?://(?:www\.)?(?:huggingface\.co|hf\.co)/(?:models/)?"
                     rf"({_PART})/({_PART})(?:[/?#].*)?$", re.IGNORECASE)
_NOT_OWNERS = {"datasets", "spaces", "models", "docs", "api", "collections"}


class _Bad(Exception):
    """The header cannot be read within the bytes given."""


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = memoryview(data)
        self.pos = 0

    @property
    def left(self) -> int:
        return len(self.data) - self.pos

    def take(self, n: int) -> memoryview:
        if n < 0 or n > self.left:
            raise _Bad
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def skip(self, n: int) -> None:
        if n < 0 or n > self.left:
            raise _Bad
        self.pos += n

    def num(self, fmt: str) -> int:
        size = struct.calcsize(fmt)
        if size > self.left:
            raise _Bad
        (v,) = struct.unpack_from(fmt, self.data, self.pos)
        self.pos += size
        return int(v)

    def string(self, keep: int = 0) -> str | None:
        """A GGUF string; its first `keep` bytes decoded, or None when `keep` is 0. The
        declared length is checked against the bytes left before anything is sliced."""
        n = self.num("<Q")
        if n > self.left:
            raise _Bad
        raw = self.take(n)
        return bytes(raw[:keep]).decode("utf-8", errors="replace") if keep else None

    def value(self, vtype: int, depth: int = 0) -> None:
        """Skip one value of `vtype` without keeping it."""
        if vtype in _FIXED:
            self.skip(_FIXED[vtype])
        elif vtype == _STRING:
            self.string()
        elif vtype == _ARRAY:
            if depth >= _ARRAY_DEPTH:
                raise _Bad
            etype, count = self.num("<I"), self.num("<Q")
            if etype in _FIXED:
                # Skipped in one step: the count is checked against the bytes left.
                if count > self.left // _FIXED[etype]:
                    raise _Bad
                self.skip(count * _FIXED[etype])
            elif etype == _STRING:
                # Each string takes at least 8 bytes, so a count that cannot fit is refused
                # before the loop. A vocabulary is walked by its lengths, never decoded.
                if count > self.left // 8:
                    raise _Bad
                data, pos, end = self.data, self.pos, len(self.data)
                for _ in range(count):
                    if end - pos < 8:
                        raise _Bad
                    (n,) = _U64.unpack_from(data, pos)
                    pos += 8
                    if n > end - pos:
                        raise _Bad
                    pos += n
                self.pos = pos
            elif etype == _ARRAY:
                if count > self.left // 12:   # an array takes at least 12 bytes
                    raise _Bad
                for _ in range(count):
                    self.value(etype, depth + 1)
            else:
                raise _Bad
        else:
            raise _Bad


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
    try:
        return _parse(data)
    except (_Bad, struct.error, ValueError, OverflowError, RecursionError):
        return None


def _parse(data: bytes) -> dict[str, Any] | None:
    r = _Reader(data)
    if bytes(r.take(4)) != _MAGIC or r.num("<I") not in _VERSIONS:
        return None
    r.num("<Q")                     # tensor count: not needed
    count = r.num("<Q")
    if count > r.left // 13:        # a key-value pair takes at least 13 bytes
        return None
    texts: dict[str, str] = {}
    repos: dict[str, str] = {}      # key -> repository, kept in the order of _REPO_KEYS
    bases: list[tuple[int, str]] = []
    file_type: str | None = None
    for _ in range(count):
        n = r.num("<Q")
        if n > _KEY_MAX or n > r.left:
            return None
        key = bytes(r.take(n)).decode("ascii", errors="replace")
        vtype = r.num("<I")
        want_text = key in _TEXT_KEYS or key in _REPO_KEYS or _BASE_REPO.match(key)
        if vtype == _STRING and want_text:
            text = r.string(keep=_KEEP_BYTES)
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
            file_type = FILE_TYPES.get(r.num(_INT[vtype]))
        else:
            r.value(vtype)
    found = [repos[k] for k in _REPO_KEYS if k in repos] + [repo for _, repo in sorted(bases)]
    hint: dict[str, Any] = dict(texts)
    if file_type is not None:
        hint["file_type"] = file_type
    if found:
        hint["repos"] = list(dict.fromkeys(found))[:REPOS_MAX]
    return hint or None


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


def read_hint(path: Path, root: Path, limit: int = HEADER_LIMIT) -> dict[str, Any] | None:
    """Read one GGUF file's header, read-only, in one read of at most `limit` bytes. A link
    that leads out of the tier root, anything but a regular file, and a file that cannot be
    read give no hint; nothing here fails a scan."""
    try:
        real = Path(os.path.realpath(path))
        if not real.is_relative_to(Path(os.path.realpath(root))):
            return None
        if not stat.S_ISREG(real.stat().st_mode):
            return None
        with open(real, "rb") as fh:
            data = fh.read(limit)
    except (OSError, ValueError):
        return None
    return parse(data)
