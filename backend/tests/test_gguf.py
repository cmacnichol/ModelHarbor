"""The GGUF header reader: small headers built here, in and out. Pure; no model file."""

from __future__ import annotations

import os
import struct

import pytest

from modelharbor.agent import gguf
from modelharbor.agent.gguf import checked, parse, read_header, read_hint, repo_id

U8, U32, U64, F32, BOOL, STR, ARR = 0, 4, 10, 6, 7, 8, 9


def _s(text: str | bytes) -> bytes:
    raw = text.encode() if isinstance(text, str) else text
    return struct.pack("<Q", len(raw)) + raw


def _value(vtype: int, v) -> bytes:
    if vtype == STR:
        return _s(v)
    if vtype == ARR:
        etype, items = v
        return struct.pack("<IQ", etype, len(items)) + b"".join(_value(etype, x) for x in items)
    return struct.pack({U8: "<B", U32: "<I", U64: "<Q", F32: "<f", BOOL: "<?"}[vtype], v)


def header(kvs: list[tuple[str, int, object]], version: int = 3, count: int | None = None,
           tail: bytes = b"\0" * 64, tensors: int = 0) -> bytes:
    """A GGUF file: magic, version, the tensor count, the key-value pairs, then `tail`
    (where tensor infos and weights would follow)."""
    body = b"".join(_s(k) + struct.pack("<I", t) + _value(t, v) for k, t, v in kvs)
    n = len(kvs) if count is None else count
    return b"GGUF" + struct.pack("<IQQ", version, tensors, n) + body + tail


def model(name="Qwen3 8B", repo="https://huggingface.co/org/m-GGUF", file_type=15,
          vocab: int = 50, tensors: int = 0, tail: bytes = b"\0" * 64, **extra) -> bytes:
    """A header laid out the way llama.cpp writes one: general keys, then the tokenizer."""
    kvs: list[tuple[str, int, object]] = [("general.architecture", STR, "qwen3")]
    if name is not None:
        kvs.append(("general.name", STR, name))
    if repo is not None:
        kvs.append(("general.repo_url", STR, repo))
    if file_type is not None:
        kvs.append(("general.file_type", U32, file_type))
    kvs += [(k, STR, v) for k, v in extra.items()]
    kvs += [("tokenizer.ggml.tokens", ARR, (STR, [f"tok{i}" for i in range(vocab)])),
            ("tokenizer.ggml.scores", ARR, (F32, [0.0] * vocab))]
    return header(kvs, tensors=tensors, tail=tail)


def meta_end(data: bytes, tail: bytes) -> int:
    return len(data) - len(tail)


def infos(tensors: int) -> bytes:
    """Tensor infos the way llama.cpp writes them: name, 2 dimensions, type, offset."""
    return b"".join(_s(f"blk.{i}.attn_q.weight") + struct.pack("<IQQIQ", 2, 64, 64, 8, 0)
                    for i in range(tensors))


def test_the_general_fields_are_read():
    data = header([
        ("general.architecture", STR, "llama"),
        ("general.name", STR, "Qwen3 8B"),
        ("general.basename", STR, "Qwen3"),
        ("general.quantized_by", STR, "Unsloth"),
        ("general.file_type", U32, 15),
        ("general.repo_url", STR, "https://huggingface.co/unsloth/Qwen3-8B-GGUF"),
        ("general.source.repo_url", STR, "https://huggingface.co/Qwen/Qwen3-8B"),
        ("general.base_model.count", U32, 2),
        ("general.base_model.1.repo_url", STR, "https://huggingface.co/b/two"),
        ("general.base_model.0.repo_url", STR, "https://huggingface.co/a/one"),
        ("general.tags", ARR, (STR, ["text-generation"])),
    ])
    assert parse(data) == {
        "name": "Qwen3 8B", "basename": "Qwen3", "quantized_by": "Unsloth",
        "file_type": "Q4_K_M",
        "repos": ["unsloth/Qwen3-8B-GGUF", "Qwen/Qwen3-8B", "a/one", "b/two"]}


def test_the_older_source_repository_key_and_a_version_2_file_are_read():
    data = header([("general.source.huggingface.repository", STR, "org/m"),
                   ("general.file_type", U32, 7)], version=2)
    assert parse(data) == {"repos": ["org/m"], "file_type": "Q8_0"}


def test_a_large_array_is_skipped_and_the_keys_after_it_are_read():
    data = header([("tokenizer.ggml.tokens", ARR, (STR, ["x" * 20] * 20000)),
                   ("tokenizer.ggml.scores", ARR, (F32, [0.5] * 20000)),
                   ("tokenizer.ggml.merges", ARR, (ARR, [(U8, [1, 2])] * 10)),
                   ("general.name", STR, "late")])
    assert parse(data) == {"name": "late"}


def test_only_four_repositories_are_kept_and_unknown_file_types_say_nothing():
    kvs = [(f"general.base_model.{i}.repo_url", STR, f"https://hf.co/o/m{i}") for i in range(9)]
    data = header([*kvs, ("general.file_type", U32, 1024)])
    assert parse(data) == {"repos": ["o/m0", "o/m1", "o/m2", "o/m3"]}


@pytest.mark.parametrize("value, repo", [
    ("org/m", "org/m"),
    ("https://huggingface.co/org/m", "org/m"),
    ("https://huggingface.co/org/m/tree/main", "org/m"),
    ("https://hf.co/org/m.git", "org/m"),
    ("https://github.com/org/m", None),
    ("https://huggingface.co/datasets/org/d", None),
    ("../../etc/passwd", None),
    ("org/..", None),
    ("C:\\models\\m", None),
    ("a/b/c", None),
    ("", None),
])
def test_only_a_hugging_face_repository_counts_as_one(value, repo):
    assert repo_id(value) == repo


def test_hint_text_is_cleaned_and_bounded():
    data = header([("general.name", STR, "a\x00b\u202e\nc  d" + "x" * 5000),
                   ("general.quantized_by", STR, "\x1b[31m")])
    hint = parse(data)
    assert hint is not None and hint["name"].startswith("a b c d")
    assert len(hint["name"]) == gguf.NAME_MAX and "quantized_by" in hint
    assert all(ch.isprintable() for ch in hint["name"] + hint["quantized_by"])


def test_an_invalid_utf8_name_does_not_fail():
    assert parse(header([("general.name", STR, b"\xff\xfeok")]))["name"].endswith("ok")


# -------------------------------------------------------- hostile and broken input
def test_not_gguf_gives_no_hint():
    assert parse(b"") is None
    assert parse(b"PK\x03\x04" + b"\0" * 100) is None
    assert parse(b"GGU") is None


def test_a_big_endian_or_unknown_version_gives_no_hint():
    good = header([("general.name", STR, "m")])
    assert parse(good) == {"name": "m"}
    assert parse(b"GGUF" + struct.pack(">I", 3) + good[8:]) is None
    assert parse(header([("general.name", STR, "m")], version=1)) is None
    assert parse(header([("general.name", STR, "m")], version=4)) is None


def test_a_truncated_header_gives_no_hint():
    data = model(vocab=200)
    for cut in (10, 24, 40, len(data) // 2, len(data) - 65):
        assert parse(data[:cut]) is None, cut
    assert parse(data) is not None


def test_a_huge_declared_string_length_gives_no_hint():
    data = (b"GGUF" + struct.pack("<IQQ", 3, 0, 1) + _s("general.name")
            + struct.pack("<IQ", STR, 2**62) + b"short")
    assert parse(data) is None
    key = b"GGUF" + struct.pack("<IQQQ", 3, 0, 1, 2**63) + b"general.name"
    assert parse(key) is None


def test_a_huge_key_count_gives_no_hint():
    assert parse(b"GGUF" + struct.pack("<IQQ", 3, 0, 2**64 - 1) + b"\0" * 100) is None
    assert parse(header([("general.name", STR, "m")], count=2, tail=b"")) is None


def test_an_oversized_array_gives_no_hint():
    for etype in (F32, STR, ARR, U64):
        data = (b"GGUF" + struct.pack("<IQQ", 3, 0, 1) + _s("tokenizer.ggml.tokens")
                + struct.pack("<IIQ", ARR, etype, 2**60) + b"\0" * 64)
        assert parse(data) is None, etype


def test_an_unknown_value_type_or_deep_nesting_gives_no_hint():
    assert parse(header([("general.name", STR, "m")])[:-64] + b"") == {"name": "m"}
    unknown = b"GGUF" + struct.pack("<IQQ", 3, 0, 1) + _s("x.y") + struct.pack("<I", 13)
    assert parse(unknown + b"\0" * 32) is None
    deep = header([("x.y", ARR, (ARR, [(ARR, [(U8, [1])])]))])
    assert parse(deep) is None
    bad_element = b"GGUF" + struct.pack("<IQQ", 3, 0, 1) + _s("x.y") + struct.pack(
        "<IIQ", ARR, 99, 1) + b"\0" * 16
    assert parse(bad_element) is None


def test_metadata_over_the_limit_gives_no_hint_even_with_the_name_read():
    data = model(vocab=5000)
    assert parse(data) is not None
    assert parse(data[:4096]) is None   # the name is in the first bytes; the end is not


def test_random_bytes_never_raise():
    import random
    rng = random.Random(23)
    base = model(vocab=20)
    for _ in range(500):
        data = bytearray(base)
        for _ in range(rng.randint(1, 8)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        out = parse(bytes(data[:rng.randint(0, len(data))]))
        assert out is None or isinstance(out, dict)


# -------------------------------------------------------------- a report's hint
def test_a_reported_hint_is_checked_like_a_read_one():
    assert checked(None) is None and checked("x") is None and checked({}) is None
    assert checked({"name": "a" * 999, "repos": ["org/m", "../x", 5, "org/m"],
                    "file_type": ["Q4"], "quantized_by": "me"}) == {
        "name": "a" * gguf.NAME_MAX, "repos": ["org/m"], "quantized_by": "me"}


# ------------------------------------------------------------------ the file
def test_one_bounded_read_of_the_file(tmp_path):
    (tmp_path / "m.gguf").write_bytes(model(vocab=5000))
    assert read_hint(tmp_path / "m.gguf", tmp_path)["name"] == "Qwen3 8B"
    assert read_hint(tmp_path / "m.gguf", tmp_path, limit=4096) is None
    assert read_hint(tmp_path / "missing.gguf", tmp_path) is None
    (tmp_path / "dir.gguf").mkdir()
    assert read_hint(tmp_path / "dir.gguf", tmp_path) is None


def test_a_link_out_of_the_tier_root_is_not_followed(tmp_path):
    root, outside = tmp_path / "tier", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "m.gguf").write_bytes(model())
    (root / "blobs").mkdir()
    (root / "blobs" / "abc").write_bytes(model())
    try:
        os.symlink(outside / "m.gguf", root / "out.gguf")
        os.symlink(root / "blobs" / "abc", root / "in.gguf")
    except OSError:
        pytest.skip("this system does not let the test make links")
    assert read_hint(root / "out.gguf", root) is None
    assert read_hint(root / "in.gguf", root)["name"] == "Qwen3 8B"


# ------------------------------------------------------------ reading in steps
class Counting:
    """A file object that records every read asked of it."""

    def __init__(self, data: bytes, most: int | None = None) -> None:
        self.data, self.pos, self.asked, self.most = data, 0, [], most

    def read(self, n: int) -> bytes:
        self.asked.append(n)
        n = n if self.most is None else min(n, self.most)   # a short read, like a share's
        out = self.data[self.pos:self.pos + n]
        self.pos += len(out)
        return out

    def hint(self, limit: int = gguf.HEADER_LIMIT):
        return read_header(self.read, min(limit, len(self.data)))


WEIGHTS = b"\xee" * (3 * 2**20)   # stands for tensor data: never to be read


def test_a_small_header_is_read_without_its_tensor_data():
    tail = infos(300) + WEIGHTS
    data = model(vocab=10, tensors=300, tail=tail)
    end = meta_end(data, tail)
    f = Counting(data)
    assert f.hint()["name"] == "Qwen3 8B"
    assert f.asked[0] == 24                     # the fixed header first
    assert end <= f.pos <= end + 24 * 300       # at most the tensor infos' minimum past it
    assert f.pos < len(data) - len(WEIGHTS)


def test_a_header_without_tensors_is_read_in_one_step_of_64_kib():
    data = model(vocab=10, tail=WEIGHTS)
    f = Counting(data)
    assert f.hint()["name"] == "Qwen3 8B"
    assert f.asked == [24, gguf.FIRST_STEP - 24] and f.pos == gguf.FIRST_STEP


def test_a_large_vocabulary_takes_several_steps_and_still_gives_the_hint():
    tail = infos(400) + WEIGHTS
    data = model(vocab=60000, tensors=400, tail=tail)
    end = meta_end(data, tail)
    assert end > 4 * gguf.FIRST_STEP
    f = Counting(data)
    assert f.hint()["name"] == "Qwen3 8B"
    assert 3 <= len(f.asked) <= 40
    assert end <= f.pos <= end + 24 * 400
    assert sum(f.asked) == f.pos                # no byte asked for twice


def test_short_reads_give_the_same_hint():
    tail = infos(50) + WEIGHTS
    data = model(vocab=3000, tensors=50, tail=tail)
    f = Counting(data, most=1000)
    assert f.hint() == parse(data)
    assert meta_end(data, tail) <= f.pos <= meta_end(data, tail) + 24 * 50


def test_metadata_over_the_limit_reads_no_more_than_the_limit():
    data = model(vocab=5000, tensors=10, tail=infos(10) + WEIGHTS)
    f = Counting(data)
    assert f.hint(limit=4096) is None
    assert f.pos <= 4096
    g = Counting(data[:6000] + WEIGHTS)         # a file cut inside its metadata
    assert g.hint() is None


@pytest.mark.parametrize("make", [
    # a key-value count, a key length, a string length and an array count that no file
    # under the limit can hold: refused at the first read that shows them
    lambda: b"GGUF" + struct.pack("<IQQ", 3, 10, 2**40),
    lambda: b"GGUF" + struct.pack("<IQQQ", 3, 10, 1, 2**40),
    lambda: b"GGUF" + struct.pack("<IQQ", 3, 10, 1) + _s("general.name")
    + struct.pack("<IQ", STR, gguf.HEADER_LIMIT),
    lambda: b"GGUF" + struct.pack("<IQQ", 3, 10, 1) + _s("tokenizer.ggml.tokens")
    + struct.pack("<IIQ", ARR, STR, gguf.HEADER_LIMIT // 8),
    lambda: b"GGUF" + struct.pack("<IQQ", 3, 10, 1) + _s("tokenizer.ggml.scores")
    + struct.pack("<IIQ", ARR, F32, gguf.HEADER_LIMIT // 4),
])
def test_a_declared_size_beyond_the_limit_stops_at_once(make):
    # a body larger than the limit, so the file's size is not what stops the read
    data = make() + WEIGHTS * (gguf.HEADER_LIMIT // len(WEIGHTS) + 2)
    f = Counting(data)
    assert f.hint() is None
    assert f.pos <= gguf.FIRST_STEP


def test_a_truncated_file_gives_no_hint_and_reads_no_more_than_it_holds():
    data = model(vocab=2000, tensors=5, tail=infos(5))
    for cut in (0, 3, 24, 30, 100, len(data) // 2, meta_end(data, infos(5)) - 1):
        f = Counting(data[:cut])
        assert f.hint() is None, cut
        assert f.pos <= cut
    assert Counting(data).hint() is not None


def test_too_many_reads_give_no_hint(monkeypatch):
    data = model(vocab=60000, tensors=400, tail=infos(400) + WEIGHTS)
    monkeypatch.setattr(gguf, "MAX_READS", 3)
    f = Counting(data)
    assert f.hint() is None and len(f.asked) == 3


def test_reading_in_steps_agrees_with_parsing_the_bytes():
    import random
    rng = random.Random(61)
    base = model(vocab=300, tensors=3, tail=infos(3))
    for _ in range(300):
        data = bytearray(base)
        for _ in range(rng.randint(1, 8)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        cut = bytes(data[:rng.randint(0, len(data))])
        limit = rng.choice([len(cut), 64, 1000, gguf.HEADER_LIMIT])
        assert Counting(cut).hint(limit) == parse(cut[:limit])
