"""The part of a GGUF model's size that llama.cpp reads from the file as needed (issue 377;
docs/model-browser.md, "Size in memory"): the table's size from a file's header, the rule, the
fit on a model page, and the front door's inventory. The sizes are those of real files; the
headers are made here. No test calls Hugging Face."""

from __future__ import annotations

import hashlib
import struct
from types import SimpleNamespace

import pytest
from source_stand_in import standing_in
from sqlalchemy import select
from test_gguf import ARR, STR, U32, _s, header
from test_ready import _inventory, _link, env  # noqa: F401  (fixture)

from modelharbor.agent import gguf
from modelharbor.agent.local import Worker
from modelharbor.catalog import gguf_header as gh
from modelharbor.catalog import on_demand
from modelharbor.catalog.gguf_header import Header
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    GgufHeader,
    Tier,
)
from modelharbor.db import new_session
from modelharbor.llm import tasks
from modelharbor.sources.base import (
    FileInfo,
    SourceGated,
    SourceRateLimited,
    SourceUnavailable,
    read_model,
)
from modelharbor.sources.huggingface import HuggingFaceSource

REV, REV2 = "a" * 40, "b" * 40
GIB = 2**30
TABLE = 21_760_487_424          # HauhauCS Qwen4-35B-A3B Aggressive Q4_K_P
Q4_K_P, MMPROJ = 44_865_336_192, 899_283_968
SPLIT_TABLE = 11_520_258_048    # unsloth/Qwen4-35B-A3B-GGUF UD-Q4_K_M, part 2 of 2
PART1, PART2 = 23_664_328_800, 11_520_258_240
GEMMA = 15_053_097_856          # unsloth/gemma-4-E4B-it-GGUF BF16


def _infos(*tensors: tuple[str, int]) -> bytes:
    return b"".join(_s(name) + struct.pack("<IQQIQ", 2, 128, 64, 8, offset)
                    for name, offset in tensors)


def _file(size: int, arch: str | None = "qwen4exp", table: int | None = TABLE, width=128,
          vocab: int = 20, last: bool = False, align: int | None = None) -> bytes:
    """The header of a file of `size` bytes, with a table of `table` bytes between two other
    tensors, or as the last one."""
    kvs: list = [] if arch is None else [("general.architecture", STR, arch)]
    if align:
        kvs.append(("general.alignment", U32, align))
    if arch and width is not None:
        kvs.append((f"{arch}.embedding_length_per_layer_input", U32, width))
    if vocab:
        kvs.append(("tokenizer.ggml.tokens", ARR, (STR, [f"token{i}" for i in range(vocab)])))

    def whole(at: int) -> bytes:
        tensors = [("token_embd.weight", 0)]
        if table:
            tensors.append((gguf.TABLE, at))
        if not last:
            tensors.append(("output.weight", at + (table or 0)))
        return header(kvs, tensors=len(tensors), tail=_infos(*tensors))

    at = 4096
    if last:
        step = align or 32
        at = size - -(-len(whole(0)) // step) * step - (table or 0)
    return whole(at)


def _bytes(data: bytes, size: int = Q4_K_P, piece: int = 10**9) -> int:
    return gguf.table_bytes((data[i:i + piece] for i in range(0, len(data), piece)), size)


# ------------------------------------------------------------------ the tensor list
def test_the_size_comes_from_the_offsets():
    assert _bytes(_file(Q4_K_P)) == TABLE
    assert _bytes(_file(Q4_K_P), piece=7) == TABLE
    assert _bytes(_file(Q4_K_P, last=True)) == TABLE
    assert _bytes(_file(Q4_K_P, last=True, align=4096)) == TABLE
    assert _bytes(_file(Q4_K_P, table=None)) == 0


def test_no_more_of_the_file_is_taken_than_the_list_needs():
    data, taken = _file(Q4_K_P), []

    def pieces():
        for piece in (data[:100], data[100:], b"weights"):
            taken.append(piece)
            yield piece

    assert gguf.table_bytes(pieces(), Q4_K_P) == TABLE and len(taken) == 2


def test_a_list_that_makes_no_sense_gives_none():
    good = _file(Q4_K_P)
    assert _bytes(good, size=10**9) == 0                       # a tensor after the end
    twice = header([], tensors=3, tail=_infos((gguf.TABLE, 0), (gguf.TABLE, 64), ("x", 128)))
    shared = header([], tensors=3, tail=_infos((gguf.TABLE, 0), ("x", 0), ("y", 64)))
    dims = header([], tensors=1, tail=_s(gguf.TABLE) + struct.pack("<I", 2**31) + b"\0" * 99)
    many = header([], tensors=2**60, tail=_infos((gguf.TABLE, 0)))
    assert [_bytes(d) for d in (twice, shared, dims, many, b"<html>" * 50)] == [0] * 5


def test_a_file_cut_off_within_its_header_is_no_answer():
    with pytest.raises(EOFError):
        _bytes(_file(Q4_K_P)[:-20])


# ------------------------------------------------------------------ the rule
def _f(path: str, size: int | None) -> FileInfo:
    return FileInfo(path=path, size=size, sha256=hashlib.sha256(path.encode()).hexdigest())


@pytest.mark.parametrize(("arch", "size", "table", "expected"), [
    ("qwen4exp", Q4_K_P, TABLE, TABLE),
    ("gemma4", GEMMA, 5_637_144_576, 5_637_144_576),       # gemma-4-E4B BF16
    ("gemma4", 8_192_953_472, 2_994_733_056, 0),           # the same, Q8_0: too small
    ("gemma3n", 13_740_103_552, 4_697_620_480, 0),         # gemma-3n-E4B F16: kept in memory
    ("gemma4", 18_323_733_440, 0, 0),                      # gemma-4-31B Q4_K_M: no table
    ("qwen4exp", Q4_K_P, 4 * GIB, 0), ("qwen4exp", Q4_K_P, 4 * GIB + 32, 4 * GIB + 32),
    ("qwen4exp", Q4_K_P, None, None), (None, Q4_K_P, TABLE, None),
])
def test_the_rule_for_one_file(arch, size, table, expected):
    f = _f("m.gguf", size)
    assert gh.on_demand(f, [f], {f.sha256: Header(arch, table)}) == expected


def test_the_rule_for_a_numbered_set():
    one, two, three = (_f(f"m-0000{i}-of-00003.gguf", 9 * GIB) for i in (1, 2, 3))
    files, known = [one, two, three], {one.sha256: Header("qwen4exp")}
    assert gh.on_demand(one, files, {}) is None
    assert gh.on_demand(one, files, known | {three.sha256: Header(None, 0)}) is None
    assert gh.on_demand(one, files, known | {three.sha256: Header(None, 5 * GIB)}) == 5 * GIB
    both = {f.sha256: Header(None, 5 * GIB) for f in (two, three)}
    assert gh.on_demand(one, files, known | both) is None       # a model has one table
    assert not gh.unread(one, files, known | both | {one.sha256: Header("qwen4exp", 0)})
    small = _f("s.gguf", 4 * GIB)
    assert gh.on_demand(small, [small], {}) == 0                # nothing to read


# ------------------------------------------------------------------ reading
class Headers:
    """A source with the headers of files, by path, that counts what is asked of it."""

    def __init__(self, files: dict[str, bytes], revision: str = REV):
        self.files, self.revision = files, revision
        self.asked: list[tuple[str, int]] = []      # (path, first byte)
        self.fail: Exception | None = None

    def file_start(self, repo, revision, path, limit):
        self.asked.append((path, 0))
        if self.fail is not None:
            raise self.fail
        return self.files[path][:limit] if revision == self.revision else None

    def file_rest(self, repo, revision, path, start, limit):
        self.asked.append((path, start))
        data = self.files[path][:limit]
        for i in range(start, len(data), 50_000):
            yield data[i:i + 50_000]


LONG = 30_000       # words of a vocabulary that goes past the first 256 KiB


def _read(source, files, main=None, headers=None) -> dict:
    headers = {} if headers is None else headers
    gh.read(source, "org/m", REV, main or files[0], files, headers)
    return headers


def test_an_ordinary_model_is_read_no_further_than_its_start():
    f = _f("m.gguf", Q4_K_P)
    source = Headers({f.path: _file(Q4_K_P, "gemma3n", vocab=LONG)})
    headers = _read(source, [f])
    assert source.asked == [(f.path, 0)] and not gh.unread(f, [f], headers)
    # Gemma 4 31B: a width of 0 already says that there is no table.
    source = Headers({f.path: _file(Q4_K_P, "gemma4", None, width=0, vocab=LONG)})
    headers = _read(source, [f])
    assert source.asked == [(f.path, 0)] and gh.on_demand(f, [f], headers) == 0


def test_the_list_behind_a_long_vocabulary_is_read_on_from_where_the_start_ended():
    f = _f("m.gguf", Q4_K_P)
    source = Headers({f.path: _file(Q4_K_P, vocab=LONG)})
    headers = _read(source, [f])
    assert source.asked == [(f.path, 0), (f.path, gh.START_BYTES)]
    assert headers == {f.sha256: Header("qwen4exp", TABLE)}


def test_the_later_parts_of_a_set_are_read_first():
    one, two = _f("m-00001-of-00002.gguf", PART1), _f("m-00002-of-00002.gguf", PART2)
    source = Headers({one.path: _file(PART1, table=None, vocab=LONG),
                      two.path: _file(PART2, None, SPLIT_TABLE, vocab=0, last=True)})
    headers = _read(source, [one, two])
    assert source.asked == [(one.path, 0), (two.path, 0)]       # not the 11 MB of the first
    assert gh.on_demand(one, [one, two], headers) == SPLIT_TABLE


def test_a_header_cut_off_by_the_source_is_read_again_and_a_bad_one_is_not():
    f = _f("m.gguf", Q4_K_P)
    headers: dict = {}
    with pytest.raises(SourceUnavailable):
        _read(Headers({f.path: _file(Q4_K_P, vocab=LONG)[:-20]}), [f], headers=headers)
    assert headers == {f.sha256: Header("qwen4exp")} and gh.unread(f, [f], headers)
    beyond = Headers({f.path: _file(2 * Q4_K_P, table=Q4_K_P)})     # a table past the end
    assert _read(beyond, [f]) == {f.sha256: Header("qwen4exp", 0)}
    none = _read(Headers({f.path: b"no gguf"}), [f])
    assert none == {f.sha256: Header()} and not gh.unread(f, [f], none)


# ------------------------------------------------------------------ a model page
def _hub(files: dict[str, int], arch: str | None = "qwen4exp", headers=None, **fields):
    """The real source, with one repository whose files have these sizes, and its headers."""
    source = HuggingFaceSource()
    info = SimpleNamespace(
        id="org/m-GGUF", sha=REV, tags=["gguf"], card_data=None,
        pipeline_tag=fields.pop("task", "image-text-to-text"),   # so its projector is not read
        gguf={"architecture": arch} if arch else None,
        siblings=[SimpleNamespace(rfilename=p, size=n, lfs=SimpleNamespace(
            sha256=_f(p, n).sha256)) for p, n in files.items()])
    source.api = SimpleNamespace(model_info=lambda *a, **k: info)
    source.siblings = lambda *a, **k: []
    made = Headers(headers or {})
    source.file_start, source.file_rest = made.file_start, made.file_rest
    return source, made


def _page(source, budget: float = 32):
    with new_session() as session:
        return on_demand.with_memory(session, source, read_model(source, "org/m-GGUF", None,
                                                                 budget), budget)


QWEN = {"m-Q4_K_P.gguf": Q4_K_P, "mmproj-m-f16.gguf": MMPROJ}


def test_a_model_page_goes_by_the_size_in_memory(env):  # noqa: F811
    source, made = _hub(QWEN, headers={"m-Q4_K_P.gguf": _file(Q4_K_P)})
    before = read_model(source, "org/m-GGUF", None, 32)
    assert before.variants[0].fit == "too-large" and before.best_fit is None
    page = _page(source)
    [v] = page.variants
    assert (v.total_bytes, v.on_demand_bytes) == (Q4_K_P + MMPROJ, TABLE)
    assert v.memory_bytes == 24_004_132_736 and v.model_dump()["memory_bytes"] == v.memory_bytes
    assert v.fit == v.projectors[0].fit == "fits" and page.best_fit == v.id
    asked = len(made.asked)
    assert _page(source) == page and len(made.asked) == asked    # kept


def test_the_page_of_an_ordinary_model_reads_nothing(env):  # noqa: F811
    source, made = _hub(QWEN, "llama")
    assert _page(source) == read_model(source, "org/m-GGUF", None, 32)
    assert made.asked == []
    source, made = _hub({"m-Q4_K_M.gguf": 4 * GIB})
    assert _page(source).variants[0].on_demand_bytes == 0 and made.asked == []


@pytest.mark.parametrize("fail", [SourceGated("gated"), SourceRateLimited("429", 60),
                                  SourceUnavailable("down"), TimeoutError(), ValueError("x")])
def test_a_failed_read_opens_the_page_with_the_full_size(env, fail):  # noqa: F811
    source, made = _hub(QWEN, headers={"m-Q4_K_P.gguf": _file(Q4_K_P)})
    made.fail = fail
    assert _page(source) == read_model(source, "org/m-GGUF", None, 32)
    made.fail = None
    assert _page(source).variants[0].on_demand_bytes == TABLE


def test_a_page_waits_only_so_long_for_headers(env, monkeypatch):  # noqa: F811
    source, made = _hub(QWEN, headers={"m-Q4_K_P.gguf": _file(Q4_K_P)})
    monkeypatch.setattr(on_demand, "PAGE_S", -1.0)
    assert _page(source).variants[0].on_demand_bytes == 0 and made.asked == []


def test_a_rate_limit_stops_the_other_reads_of_the_page(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(on_demand, "READERS", 1)
    source, made = _hub({f"m-Q{i}_K_M.gguf": 40 * GIB for i in range(2, 9)})
    made.fail = SourceRateLimited("429", 60)
    _page(source)
    assert len(made.asked) == 1


def test_a_split_build_counts_the_table_it_is_shown_with(env):  # noqa: F811
    # WarCollarIndustries/Qwen4-35B-A3B-Chiseled-Split-GGUF; one table names no architecture,
    # as those of ISTA-DASLab's repository do not.
    main, q8, q4 = "m-Q8_0-main.gguf", "engram/m-engram-Q8_0.gguf", "engram/m-engram-Q4_0.gguf"
    other = "m-Q4_K_M-main.gguf"
    source, made = _hub(
        {main: 38_232_760_288, other: 21_997_893_056, q8: 21_760_487_840, q4: SPLIT_TABLE + 416},
        None, {main: _file(38_232_760_288, table=None, vocab=LONG),
               other: _file(21_997_893_056, table=None, vocab=LONG),
               q8: _file(21_760_487_840, None, 21_760_487_424, vocab=0, last=True),
               q4: _file(SPLIT_TABLE + 416, None, SPLIT_TABLE, vocab=0, last=True)})
    v = next(v for v in _page(source, 64).variants if v.quantization == "Q8_0")
    assert v.suggested_table == q8 and v.on_demand_bytes == 21_760_487_424
    assert v.fit == "fits" and v.memory_bytes < 39 * 10**9
    chosen = v.with_table(q4)
    assert chosen.on_demand_bytes == SPLIT_TABLE
    assert chosen.memory_bytes == 38_232_760_288 + 416
    # Each file's start once, and never the long header of a main file.
    assert sorted(made.asked) == sorted((p, 0) for p in (main, other, q8, q4))


def test_a_video_model_still_has_no_fit(env):  # noqa: F811
    source, _ = _hub(QWEN, headers={"m-Q4_K_P.gguf": _file(Q4_K_P)}, task="text-to-video")
    page = _page(source)
    assert page.variants[0].on_demand_bytes == TABLE
    assert page.variants[0].fit is page.best_fit is None


def test_another_projector_and_the_assistant_go_by_the_same_size(env):  # noqa: F811
    source, _ = _hub(QWEN | {"mmproj-m-f32.gguf": 2 * MMPROJ},
                     headers={"m-Q4_K_P.gguf": _file(Q4_K_P)})
    page = _page(source)
    other = page.variants[0].with_projector("mmproj-m-f32.gguf")
    assert other.memory_bytes == page.variants[0].memory_bytes + MMPROJ
    asked = []

    class Llm:
        def chat_json(self, system, user):
            asked.append(user)
            return {"variant": page.variants[0].id, "reason": "r"}

    tasks.recommend_variant(Llm(), page, 64, 32)
    assert '"gb": 45.8' in asked[0] and '"memory_gb": 24.0' in asked[0]


# ------------------------------------------------------------------ the library
def _model(alias: str, files: dict[str, int], on: str | None = "ssd", **fields) -> int:
    with new_session() as session:
        art = Artifact(**{"alias": alias, "repo": f"org/{alias}", "revision": REV,
                          "format": "gguf", "total_bytes": sum(files.values())} | fields)
        art.files.extend(ArtifactFile(path=p, size=n, sha256=_f(alias + p, n).sha256)
                         for p, n in files.items())
        session.add(art)
        if on:
            tier = session.scalars(select(Tier).where(Tier.name == on)).one()
            session.add(Copy(artifact=art, tier=tier, path=art.library_folder,
                             state=CopyState.verified))
        session.commit()
        return art.id


def _pass(env, source) -> Worker:  # noqa: F811
    worker = Worker(env[0].app.state.settings, source=source)
    with new_session() as session:
        worker.read_context_lengths(session)
    return worker


def test_inventory_says_how_much_is_read_as_needed(env):  # noqa: F811
    sc = env[3]
    files = {"m-00001-of-00002.gguf": PART1, "m-00002-of-00002.gguf": PART2,
             "mmproj-F16.gguf": MMPROJ}
    _model("qwen", files)
    _model("plain", {"p.gguf": Q4_K_P})
    before = _inventory(sc)
    source = Headers({"m-00001-of-00002.gguf": _file(PART1, table=None, vocab=LONG),
                      "m-00002-of-00002.gguf": _file(PART2, None, SPLIT_TABLE, vocab=0, last=True),
                      "p.gguf": _file(Q4_K_P, "llama", vocab=LONG)})
    _pass(env, source)
    found = _inventory(sc)
    assert found["qwen"] == before["qwen"] | {"on_demand_bytes": SPLIT_TABLE}
    assert found["qwen"]["bytes"] == PART1 + PART2
    assert "on_demand_bytes" not in found["qwen"]["dependencies"][0]      # the projector
    assert found["plain"] == before["plain"]
    # One read of each start gives the context length and the architecture.
    assert sorted(source.asked) == [(p, 0) for p in (*files, "p.gguf") if "mmproj" not in p]
    _pass(env, source)
    assert len(source.asked) == 3


def test_inventory_has_it_on_a_draft_and_never_more_than_the_bytes(env):  # noqa: F811
    sc = env[3]
    model, draft = _model("target", {"m.gguf": 100}), _model("draft", {"d.gguf": Q4_K_P})
    _link(model, draft)
    with new_session() as session:
        gh.keep(session, {_f("draftd.gguf", 1).sha256: Header("qwen4exp", TABLE)})
        session.commit()
    found = _inventory(sc)["target"]
    assert found["drafts"][0]["on_demand_bytes"] == TABLE and "on_demand_bytes" not in found
    with new_session() as session:
        session.get(Artifact, draft).total_bytes = TABLE - 1
        session.commit()
    assert "on_demand_bytes" not in _inventory(sc)["target"]["drafts"][0]


def test_a_companion_table_is_asked_for_on_its_own(env):  # noqa: F811
    """For the role it gets in the inventory (issue 378)."""
    id_ = _model("split", {"m-Q8_0-main.gguf": 38 * GIB, "engram/m-engram-Q8_0.gguf": PART2})
    source = Headers({"m-Q8_0-main.gguf": _file(38 * GIB, table=None, vocab=LONG),
                      "engram/m-engram-Q8_0.gguf": _file(PART2, None, SPLIT_TABLE, vocab=0,
                                                         last=True)})
    _pass(env, source)
    assert len(source.asked) == 2
    with new_session() as session:
        art = session.get(Artifact, id_)
        assert on_demand.of_part(session, art, "engram/m-engram-Q8_0.gguf") == SPLIT_TABLE
        assert on_demand.of_part(session, art, "m-Q8_0-main.gguf") is None


def _fill(source, later=None) -> int:
    with new_session() as session:
        return on_demand.fill(session, source, {} if later is None else later)


def test_the_worker_reads_only_what_may_need_it(env):  # noqa: F811
    known = {"context_length": 8192, "context_bytes_per_token": 0}
    _model("waits", {"m.gguf": Q4_K_P})                       # its context length is read first
    _model("small", {"m.gguf": 4 * GIB}, **known)
    _model("local", {"m.gguf": Q4_K_P}, **known | {"source": "local", "revision": None})
    _model("mlx", {"m.safetensors": Q4_K_P}, **known | {"format": "mlx"})
    source = Headers({"m.gguf": _file(Q4_K_P)})
    assert _fill(source) == 0 and source.asked == []
    _model("large", {"m.gguf": Q4_K_P}, **known)
    assert _fill(source) == 1 and _fill(source) == 0


def test_a_failed_read_waits_and_a_rate_limit_rests_the_source(env):  # noqa: F811
    known = {"context_length": 8192, "context_bytes_per_token": 0}
    gone = _model("gone", {"m.gguf": Q4_K_P}, **known | {"revision": REV2})
    _model("good", {"m.gguf": Q4_K_P}, **known)
    source, later = Headers({"m.gguf": _file(Q4_K_P)}), {}
    assert _fill(source, later) == 1 and list(later) == [gone]
    asked = len(source.asked)
    assert _fill(source, later) == 0 and len(source.asked) == asked
    # Its commit is gone: the latest one has the same file, as the update check saw.
    with new_session() as session:
        art = session.get(Artifact, gone)
        art.update_revision, art.update_state = REV, "current"
        session.commit()
    assert _fill(source) == 1
    _model("third", {"m.gguf": Q4_K_P}, **known)
    source.fail = SourceRateLimited("slow down", 60)
    assert _pass(env, source).source_resting()


def test_a_read_that_stopped_earlier_takes_nothing_away(env):  # noqa: F811
    with new_session() as session:
        gh.keep(session, {"1" * 64: Header("qwen4exp", TABLE)})
        gh.keep(session, {"1" * 64: Header("qwen4exp"), "2" * 64: Header()})
        session.commit()
        assert gh.load(session, [FileInfo(path="m", sha256="1" * 64)]) == {
            "1" * 64: Header("qwen4exp", TABLE)}
        assert session.get(GgufHeader, "2" * 64).architecture is None
    assert gh.of_start(_file(1, "a\0b" + "c" * 200)).architecture == ("a b" + "c" * 97)


# ------------------------------------------------------------------ the Hugging Face source
def test_the_source_reads_on_from_a_byte(monkeypatch):
    with standing_in(monkeypatch) as server:
        source, ranges = HuggingFaceSource(endpoint=server.url), []

        def answer(status: int):
            def send(handler) -> None:
                ranges.append(handler.headers.get("Range"))
                handler.send_response(status)
                handler.send_header("Content-Length", "3")
                handler.end_headers()
                handler.wfile.write(b"abc")
            server.answer = send

        answer(206)
        assert b"".join(source.file_rest("org/m", REV, "m.gguf", 100, 200)) == b"abc"
        assert ranges == ["bytes=100-199"]
        for status, error in ((200, SourceUnavailable), (404, SourceUnavailable),
                              (403, SourceGated), (429, SourceRateLimited)):
            answer(status)
            with pytest.raises(error):
                list(source.file_rest("org/m", REV, "m.gguf", 100, 200))
