"""Each model's context length (issue 449; docs/host-agent.md, "Context length"): which value
a file states, the read at the lock's commit, the worker pass that records it, and the
front door's inventory. No test calls Hugging Face."""

from __future__ import annotations

import contextlib
import hashlib
import json

import pytest
import yaml
from source_stand_in import standing_in
from sqlalchemy import select
from test_gguf import ARR, STR, U32, U64, header
from test_ready import _add as _served
from test_ready import _inventory, _link, draft_pair, env  # noqa: F401  (fixtures)

from modelharbor.agent.local import Worker
from modelharbor.catalog import context_length as cl
from modelharbor.catalog.importer import import_registry, supersede
from modelharbor.catalog.models import Artifact, ArtifactFile, utcnow
from modelharbor.db import new_session
from modelharbor.sources.base import (
    SourceGated,
    SourceRateLimited,
    SourceUnavailable,
    no_waiting,
)
from modelharbor.sources.huggingface import HuggingFaceSource

REV, REV2 = "a" * 40, "b" * 40
KEY = "qwen3.context_length"
VOCAB = ("tokenizer.ggml.tokens", ARR, (STR, [f"tok{i}" for i in range(500)]))


def _gguf(length: int | None = 40960, arch: str = "qwen3") -> bytes:
    kvs = [("general.architecture", STR, arch)]
    if length is not None:
        kvs.append((KEY, U32, length))
    return header([*kvs, VOCAB])


def _config(length: int = 262144) -> bytes:
    return json.dumps({"model_type": "m", "text_config": {
        "max_position_embeddings": length}}).encode()


def _stated(data: bytes) -> int | None:
    found = cl.read(Files({(REV, "m.gguf"): data}), _art("m.gguf"))
    return found.length or None


# ------------------------------------------------------------------ what a file states
def test_a_gguf_file_is_read_without_the_end_of_its_metadata():
    whole = _gguf()
    assert _stated(whole) == 40960
    assert _stated(whole[:200]) == 40960      # the vocabulary is cut off
    assert _stated(whole[:40]) is None


def test_only_the_key_of_the_files_own_architecture_counts():
    other = ("clip.context_length", U32, 77)
    arch = ("general.architecture", STR, "qwen3")
    assert _stated(header([arch, other, (KEY, U64, 8192)])) == 8192
    assert _stated(header([(KEY, U32, 8192), arch])) == 8192   # in any order
    assert _stated(header([arch, other])) is None
    assert _stated(header([arch, (KEY, STR, "8192")])) is None


@pytest.mark.parametrize("data", [b"", b"GGUF", b"<html>" * 20, _gguf()[:30] + b"\xff" * 99])
def test_what_is_no_header_states_nothing(data):
    assert _stated(data) is None


@pytest.mark.parametrize(("config", "length"), [
    ({"max_position_embeddings": 40960}, 40960),
    ({"text_config": {"max_position_embeddings": 262144},
      "vision_config": {"max_position_embeddings": 131072}}, 262144),
    ({"text_config": {"model_max_length": 1048576},
      "mtp_config": {"max_position_embeddings": 4096}}, 1048576),
    ({"max_position_embeddings": 131072, "initial_context_length": 4096,
      "rope_scaling": {"original_max_position_embeddings": 4096}}, 131072),
    ({"text_config": {"hidden_size": 8}, "max_position_embeddings": 2048}, 2048),
    ({"vision_config": {"max_position_embeddings": 1024}}, None),
    ({"model_type": "xlm-roberta", "max_position_embeddings": 8194}, None),
    ({"max_position_embeddings": True}, None), ({"max_position_embeddings": "4096"}, None),
    ({"max_position_embeddings": 0}, None), ({"max_position_embeddings": -1}, None),
    ({"max_position_embeddings": 4096.5}, None), ({"model_max_length": 10**30}, None),
    ({}, None), ([], None), (None, None),
])
def test_a_config_states_the_length_of_its_text_model_only(config, length):
    assert cl.of_config(config) == length


# ------------------------------------------------------------------ which file is read
class Files:
    """A source that has only file content, by (revision, path)."""

    def __init__(self, files: dict[tuple[str, str], bytes] | None = None):
        self.files = files or {}
        self.asked: list[tuple[str, str, str]] = []
        self.fail: Exception | None = None

    def file_start(self, repo, revision, path, limit):
        self.asked.append((repo, revision, path))
        if self.fail is not None:
            raise self.fail
        data = self.files.get((revision, path))
        return None if data is None else data[:limit]


def _art(*paths: str, **fields) -> Artifact:
    art = Artifact(alias="m", repo="org/m", revision=REV, format="mlx", **fields)
    art.files = [ArtifactFile(path=p, size=1) for p in paths]
    return art


@pytest.mark.parametrize(("paths", "read"), [
    (["m-00002-of-00002.gguf", "m-00001-of-00002.gguf", "mmproj-F16.gguf"],
     "m-00001-of-00002.gguf"),
    (["a-mmproj.gguf", "b.gguf", "a-ngram.gguf"], "b.gguf"),
    (["config.json", "text_encoder/config.json", "model.safetensors"], "config.json"),
    (["mlx-8bit/config.json", "mlx-8bit/model.safetensors", "mlx-8bit-mtp/config.json"],
     "mlx-8bit/config.json"),
])
def test_the_file_of_the_artifact_itself_is_read(paths, read):
    source = Files({(REV, read): _gguf() if read.endswith(".gguf") else _config()})
    assert cl.read(source, _art(*paths)).length == (
        40960 if read.endswith(".gguf") else 262144)
    assert source.asked == [("org/m", REV, read)]


def test_a_build_without_a_config_of_its_own_states_none_and_asks_nothing():
    source = Files()
    assert cl.read(source, _art("transformer/config.json", "vae/config.json")) == cl.Context()
    assert source.asked == []


@pytest.mark.parametrize("data", [b"{not json", b"[]", b"\xff\xfe"])
def test_a_config_that_cannot_be_read_as_one_states_none(data):
    assert cl.read(Files({(REV, "config.json"): data}), _art("config.json")) == cl.Context()


def test_a_commit_gone_from_the_source_is_read_at_the_latest_with_the_same_file():
    data = _config()
    source = Files({(REV2, "config.json"): data})
    art = _art("config.json", update_revision=REV2, update_state="current")
    assert cl.read(source, art) is None                      # nothing says it is the same
    art.files[0].sha256 = hashlib.sha256(data).hexdigest()
    assert cl.read(source, art).length == 262144
    art.files[0].sha256 = "0" * 64
    assert cl.read(source, art) is None
    art.files[0].sha256 = None
    art.files[0].blob_id = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    assert cl.read(source, art).length == 262144


def test_a_gguf_file_whose_commit_is_gone_counts_when_the_update_check_found_it_unchanged():
    source = Files({(REV2, "m.gguf"): _gguf()})
    art = _art("m.gguf", update_revision=REV2, update_state="available",
               update_files=["m.gguf"])
    art.files[0].sha256 = "1" * 64
    assert cl.read(source, art) is None
    art.update_files = ["mmproj.gguf"]
    assert cl.read(source, art).length == 40960
    art.update_state = "error"
    assert cl.read(source, art) is None


# ------------------------------------------------------------------ the worker pass
def _entry(alias: str, path: str = "config.json", **fields) -> int:
    with new_session() as session:
        art = Artifact(**{"alias": alias, "repo": f"org/{alias}", "revision": REV,
                          "format": "mlx"} | fields)
        art.files.append(ArtifactFile(path=path, size=1))
        session.add(art)
        session.commit()
        return art.id


def _length(id_: int) -> int | None:
    with new_session() as session:
        return session.get(Artifact, id_).context_length


def _fill(source, later=None, **kw) -> int:
    with new_session() as session:
        return cl.fill(session, source, {} if later is None else later, **kw)


def test_the_pass_reads_what_is_in_the_catalog_once(env):  # noqa: F811
    known, none = _entry("known"), _entry("none", "model.safetensors")
    local = _entry("local", source="local", revision=None)
    removed = _entry("removed", removed_at=utcnow())
    source = Files({(REV, "config.json"): _config()})
    worker = Worker(env[0].app.state.settings, source=source)
    worker.read_context_lengths(session := new_session())
    session.close()
    assert [_length(i) for i in (known, none, local, removed)] == [262144, 0, None, None]
    assert [a[0] for a in source.asked] == ["org/known"]
    assert _fill(source) == 0 and len(source.asked) == 1    # 0 is an answer: not read again


def test_a_pass_reads_a_bounded_number(env):  # noqa: F811
    ids = [_entry(f"m{i}") for i in range(3)]
    source = Files({(REV, "config.json"): _config()})
    assert _fill(source, limit=2) == 2
    assert [_length(i) for i in ids] == [262144, 262144, None]
    assert _fill(source, limit=2) == 1


def test_a_failed_read_waits_and_does_not_hold_up_the_others(env):  # noqa: F811
    gone, good = _entry("gone", "x/config.json"), _entry("good")
    later: dict[int, float] = {}
    source = Files({(REV, "config.json"): _config()})
    assert _fill(source, later) == 1
    assert _length(gone) is None and _length(good) == 262144
    asked = len(source.asked)
    assert _fill(source, later) == 0 and len(source.asked) == asked
    later[gone] = 0.0
    source.files[(REV, "x/config.json")] = _config(8192)
    assert _fill(source, later) == 1 and _length(gone) == 8192 and later == {}


def test_a_source_that_does_not_answer_ends_the_pass_and_a_gated_one_does_not(env):  # noqa: F811
    for alias in ("m1", "m2", "m3"):
        _entry(alias)
    down, gated = Files(), Files()
    down.fail, gated.fail = SourceUnavailable("down"), SourceGated("gated")
    assert _fill(down) == 0 and len(down.asked) == 1
    assert _fill(gated) == 0 and len(gated.asked) == 3


def test_a_rate_limit_rests_the_source(env):  # noqa: F811
    _entry("m")
    source = Files()
    source.fail = SourceRateLimited("slow down", 60)
    worker = Worker(env[0].app.state.settings, source=source)
    with new_session() as session:
        worker.read_context_lengths(session)
    assert worker.source_resting() and worker._lengths_later == {}


def test_a_lock_that_changed_during_the_read_gets_nothing(env):  # noqa: F811
    id_ = _entry("m")

    class Moves(Files):
        def file_start(self, *args):
            with new_session() as session:   # also shows that no write is open meanwhile
                session.get(Artifact, id_).revision = REV2
                session.commit()
            return _config()

    assert _fill(Moves()) == 0
    assert _length(id_) is None


# ------------------------------------------------------------------ a new revision
def test_a_new_revision_gets_its_own_length_and_an_old_one_keeps_its(env):  # noqa: F811
    old_id = _entry("m")
    source = Files({(REV, "config.json"): _config(8192), (REV2, "config.json"): _config(4096)})
    _fill(source)
    with new_session() as session:
        new = supersede(session, session.get(Artifact, old_id))
        new.revision = REV2
        new.files.append(ArtifactFile(path="config.json", size=1))
        session.commit()
        new_id = new.id
    assert _length(new_id) is None
    _fill(source)
    assert (_length(old_id), _length(new_id)) == (8192, 4096)


def test_a_registry_import_clears_it_only_when_the_files_change(env, tmp_path):  # noqa: F811
    storage = tmp_path / "repo" / "storage"
    storage.mkdir(parents=True)

    def load(sha: str, repo: str = "org/m") -> None:
        (storage / "models.yml").write_text(yaml.safe_dump(
            {"models": {"m": {"repo": repo, "format": "gguf"}}}), encoding="utf-8")
        (storage / "models.lock.json").write_text(json.dumps({"models": {"m": {
            "repo": repo, "revision": REV, "total_bytes": 5,
            "files": [{"path": "m.gguf", "size": 5, "sha256": sha}]}}}), encoding="utf-8")
        with new_session() as session:
            import_registry(session, storage.parent)

    def current() -> Artifact:
        with new_session() as session:
            return session.scalars(select(Artifact).where(Artifact.alias == "m")).one()

    load("1" * 64)
    source = Files({(REV, "m.gguf"): _gguf()})
    _fill(source)
    load("1" * 64)
    assert current().context_length == 40960
    assert current().context_bytes_per_token == cl.NONE
    load("2" * 64)
    assert current().context_length is current().context_bytes_per_token is None
    _fill(source)
    load("2" * 64, repo="org/other")
    assert current().context_length is current().context_bytes_per_token is None


# ------------------------------------------------------------------ the inventory
def test_inventory_has_the_length_of_a_model_when_it_is_known(env, draft_pair):  # noqa: F811
    _, _, _, sc = env
    model, draft = draft_pair
    unread = _served("unread")
    assert "context_length" not in _inventory(sc)["target"]
    with new_session() as session:
        session.get(Artifact, model).context_length = 131072
        session.get(Artifact, draft).context_length = 4096
        session.commit()
    found = _inventory(sc)
    assert found["target"]["context_length"] == 131072
    assert "context_length" not in found["target"]["drafts"][0]
    assert "context_length" not in found["unread"]
    with new_session() as session:
        session.get(Artifact, unread).context_length = cl.NONE
        session.commit()
    assert "context_length" not in _inventory(sc)["unread"]


# ------------------------------------------------------------------ the Hugging Face source
@pytest.fixture
def stand_in(monkeypatch):
    with standing_in(monkeypatch) as server:
        yield server


def _answer(server, status: int, body: bytes = b"", **headers: str) -> list[str | None]:
    """Answer every request so; returns the Range headers that came."""
    ranges: list[str | None] = []

    def answer(handler) -> None:
        ranges.append(handler.headers.get("Range"))
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        with contextlib.suppress(OSError):   # the reader had enough
            handler.wfile.write(body)

    server.answer = answer
    return ranges


def test_the_source_reads_the_start_of_a_file_and_no_more(stand_in):
    source = HuggingFaceSource(endpoint=stand_in.url)
    ranges = _answer(stand_in, 206, b"abc")
    assert source.file_start("org/m", REV, "a b/m.gguf", 100) == b"abc"
    assert ranges == ["bytes=0-99"]
    assert stand_in.paths == [f"/org/m/resolve/{REV}/a%20b/m.gguf"]
    _answer(stand_in, 200, b"x" * 500_000)                  # it ignores the range
    assert source.file_start("org/m", REV, "m.gguf", 100) == b"x" * 100


def test_the_source_says_why_a_file_was_not_read(stand_in):
    source = HuggingFaceSource(endpoint=stand_in.url)
    _answer(stand_in, 404)
    assert source.file_start("org/m", REV, "m.gguf", 100) is None
    for status, error in ((401, SourceGated), (403, SourceGated), (503, SourceUnavailable)):
        _answer(stand_in, status)
        with pytest.raises(error):
            source.file_start("org/m", REV, "m.gguf", 100)
    _answer(stand_in, 429, Retry_After="7")
    with no_waiting(), pytest.raises(SourceRateLimited) as e:
        source.file_start("org/m", REV, "m.gguf", 100)
    assert e.value.retry_after == 7
