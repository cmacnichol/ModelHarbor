"""The GGUF header reader: small headers built here, in and out. Pure; no model file."""

from __future__ import annotations

import os
import struct

import pytest

from modelharbor.agent import gguf
from modelharbor.agent.gguf import checked, parse, read_hint, repo_id

U8, U32, U64, F32, STR, ARR = 0, 4, 10, 6, 8, 9


def _s(text: str | bytes) -> bytes:
    raw = text.encode() if isinstance(text, str) else text
    return struct.pack("<Q", len(raw)) + raw


def _value(vtype: int, v) -> bytes:
    if vtype == STR:
        return _s(v)
    if vtype == ARR:
        etype, items = v
        return struct.pack("<IQ", etype, len(items)) + b"".join(_value(etype, x) for x in items)
    return struct.pack({U8: "<B", U32: "<I", U64: "<Q", F32: "<f"}[vtype], v)


def header(kvs: list[tuple[str, int, object]], version: int = 3, count: int | None = None,
           tail: bytes = b"\0" * 64) -> bytes:
    """A GGUF file: magic, version, no tensors, the key-value pairs, then `tail` (where
    tensor infos and weights would follow)."""
    body = b"".join(_s(k) + struct.pack("<I", t) + _value(t, v) for k, t, v in kvs)
    n = len(kvs) if count is None else count
    return b"GGUF" + struct.pack("<IQQ", version, 0, n) + body + tail


def model(name="Qwen3 8B", repo="https://huggingface.co/org/m-GGUF", file_type=15,
          vocab: int = 50, **extra) -> bytes:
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
    return header(kvs)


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
