"""The codec of a speech model comes with its download (issue 472,
docs/model-browser.md, "The codec comes with the model"). Names are of real repositories."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from test_downloads import Hub, _jobs, _make, _tiers
from test_front_door_roles import _ask, _prepare
from test_splash_drafts import _drain, _front_door

from modelharbor.agent.local import Worker
from modelharbor.catalog import artifact_type
from modelharbor.catalog.importer import supersede
from modelharbor.catalog.models import Artifact
from modelharbor.db import new_session
from modelharbor.sources.base import (
    ModelDetail,
    ModelSummary,
    SourceUnavailable,
    VariantInfo,
)

ROLES = "model,mmproj,draft,ple,codec,voice"
LARGE, SMALL = "cstr/qwen3-tts-1.7b-customvoice-GGUF", "cstr/qwen3-tts-0.6b-customvoice-GGUF"
KOKORO, CODEC = "cstr/kokoro-82m-GGUF", "cstr/qwen3-tts-tokenizer-12hz-GGUF"
NAMED, SMALLER = "qwen3-tts-tokenizer-12hz.gguf", "qwen3-tts-tokenizer-12hz-q8_0.gguf"
REPOS = {   # type, architecture, engines, files
    LARGE: ("speech", "qwen3tts", ["crispasr"], ["qwen3-tts-1.7b-customvoice-q8_0.gguf"]),
    SMALL: ("speech", "qwen3tts", ["crispasr"], ["qwen3-tts-0.6b-customvoice-q8_0.gguf"]),
    KOKORO: ("speech", "kokoro", ["crispasr"], ["kokoro-82m-q8_0.gguf"]),
    CODEC: ("audio", "qwen3tts_tokenizer", [], [SMALLER, NAMED]),
}


class SpeechHub(Hub):
    def __init__(self) -> None:
        super().__init__()
        for i, (*_, files) in enumerate(REPOS.values()):
            self.content |= {f: f.encode() * (20 + i) for f in files}
        self.codec_fails = False
        self.reads: list[str] = []

    def detail(self, repo, revision, memory_budget_gb):
        self.reads.append(repo)
        if repo == CODEC and self.codec_fails:
            raise SourceUnavailable(f"the source did not answer for {repo}", repo)
        kind, architecture, engines, files = REPOS[repo]
        variants = []
        for path in files:
            quant = "Q8_0" if "q8_0" in path else "unknown"
            f = self._file(path)
            variants.append(VariantInfo(
                repo=repo, key=quant, format="gguf", quantization=quant, fit="fits", files=[f],
                dependencies=[], include=[path], total_bytes=f.size, engines=engines,
                architecture=architecture))
        return ModelDetail(
            summary=ModelSummary(repo=repo, model_type=kind), license="apache-2.0",
            revision=revision or self.revision, architecture=architecture, variants=variants)


@pytest.fixture
def env(tmp_path):
    client, _, _, path = _make(tmp_path, _tiers(tmp_path))
    hub = SpeechHub()
    client.app.state.hf = hub
    return client, Worker(client.app.state.settings, fetch=hub.fetch), hub, path


def _download(client, repo, **more):
    r = client.post("/api/downloads", json={"repo": repo, "variant": "Q8_0", **more})
    assert r.status_code == 201, r.text
    return r.json()


def _art(client, alias):
    return next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)


def _downloads(client):
    return [state for op, _, _, state in _jobs(client) if op == "download"]


def test_one_click_brings_the_codec_and_a_second_talker_reuses_it(env):
    client, worker, _, path = env
    out = _download(client, LARGE)
    codec = out["codec"]["alias"]
    assert codec == "qwen3-tts-tokenizer-12hz-gguf" and out["codec"]["job"]["state"] == "queued"
    assert out["draft"] is None
    _drain(worker)
    assert _downloads(client) == ["done", "done"]
    assert (path / "flash" / "hf" / CODEC / NAMED).exists()
    has = _art(client, codec)
    assert has["engines"] == ["crispasr"] and has["needs"] is None and has["role"] == "target"
    talker = _art(client, out["artifact"]["alias"])
    assert talker["dependencies"] == [codec] and talker["needs"] is None

    second = _download(client, SMALL)
    assert second["codec"] == {"alias": codec, "job": None, "note": None}
    _drain(worker)
    assert len(_downloads(client)) == 3


def test_the_page_offers_the_codecs_until_the_library_has_one(env):
    client, *_ = env
    url = "/api/downloads/codec?architecture=qwen3tts"
    said = client.get(url).json()
    assert said["repo"] == CODEC and said["library"] is None
    assert [(c["path"], c["default"]) for c in said["choices"]] == [
        (NAMED, True), (SMALLER, False)]
    _download(client, LARGE)
    assert client.get(url).json() == {
        "repo": CODEC, "library": "qwen3-tts-tokenizer-12hz-gguf", "choices": []}
    assert client.get("/api/downloads/codec?architecture=kokoro").status_code == 404


def test_another_precision_can_be_chosen_and_is_then_reused(env):
    client, *_ = env
    first = _download(client, LARGE, codec=SMALLER)["codec"]["alias"]
    assert [f["path"] for f in _art(client, first)["files"]] == [SMALLER]
    assert _download(client, SMALL)["codec"]["alias"] == first


def test_a_file_that_is_no_codec_of_the_repository_is_not_taken(env):
    client, *_ = env
    out = _download(client, LARGE, codec="kokoro-82m-q8_0.gguf")
    assert "lists no codec kokoro" in out["codec"]["note"]
    assert _art(client, out["artifact"]["alias"])["needs"] == "codec"


def test_a_codec_that_cannot_be_read_leaves_the_download_and_withholds_the_model(env):
    client, worker, hub, path = env
    token, _ = _front_door(client, path)
    hub.codec_fails = True
    out = _download(client, LARGE)
    assert "Its codec was not added" in out["codec"]["note"] and out["codec"]["job"] is None
    _drain(worker)
    alias = out["artifact"]["alias"]
    assert _downloads(client) == ["done"] and _art(client, alias)["needs"] == "codec"
    with new_session() as session:
        art = session.scalars(select(Artifact)).one()
        assert art.sound_needs == artifact_type.NEEDS_CODEC
    assert alias not in _ask(client, token, ROLES)
    refused = _prepare(client, token, alias, ROLES)
    assert refused.status_code == 409 and "needs a codec and none is linked" in refused.text

    hub.codec_fails = False
    r = client.post("/api/downloads/codecs", json={"artifact_id": out["artifact"]["id"]})
    assert r.status_code == 200 and r.json()["job"]["state"] == "queued", r.text
    assert _art(client, alias)["needs"] is None
    _drain(worker)
    assert alias in _ask(client, token, ROLES)
    again = client.post("/api/downloads/codecs", json={"artifact_id": out["artifact"]["id"]})
    assert again.json()["job"] is None and again.json()["alias"] == r.json()["alias"]


def test_a_codec_whose_download_fails_keeps_the_model_from_being_ready(env):
    client, worker, hub, path = env
    token, _ = _front_door(client, path)
    out = _download(client, LARGE)
    hub.corrupt = NAMED
    _drain(worker)
    assert sorted(_downloads(client)) == ["done", "failed"]
    alias = out["artifact"]["alias"]
    assert _art(client, alias)["dependencies"] == [out["codec"]["alias"]]
    for _ in range(3):
        assert _prepare(client, token, alias, ROLES).status_code != 200
        worker.tick()
    assert alias not in _ask(client, token, ROLES)
    [job] = [j for j in client.get("/api/jobs").json()["jobs"] if j["state"] == "failed"]
    hub.corrupt = None
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    _drain(worker)
    assert alias in _ask(client, token, ROLES)


def test_a_family_that_is_not_known_gets_the_remark_and_no_codec(env):
    client, _, hub, _ = env
    out = _download(client, KOKORO)
    assert out["codec"] is None and _art(client, out["artifact"]["alias"])["needs"] == "more"
    assert CODEC not in hub.reads
    r = client.post("/api/downloads/codecs", json={"artifact_id": out["artifact"]["id"]})
    assert r.json()["note"] == "No codec is known for this model"


def test_the_codec_the_user_linked_stays(env):
    client, _, hub, _ = env
    other = _download(client, KOKORO)["artifact"]   # any GGUF file can be linked by hand
    hub.codec_fails = True
    art = _download(client, LARGE)["artifact"]
    hub.codec_fails = False
    r = client.post(f"/api/catalog/artifacts/{art['id']}/speech-files",
                    json={"file_id": other["id"], "kind": "codec"})
    assert r.status_code == 200, r.text
    got = client.post("/api/downloads/codecs", json={"artifact_id": art["id"]}).json()
    assert got["alias"] == other["alias"]
    assert _art(client, art["alias"])["dependencies"] == [other["alias"]]


def test_approving_a_requested_download_brings_the_codec(env):
    client, *_ = env
    asked = client.post("/api/downloads/requests", json={"repo": LARGE, "variant": "Q8_0"})
    assert asked.status_code == 201 and asked.json()["codec"] is None
    alias = asked.json()["artifact"]["alias"]
    assert _art(client, alias)["dependencies"] == []
    assert client.post(f"/api/jobs/{asked.json()['job']['id']}/approve").status_code == 200
    assert _art(client, alias)["dependencies"] == ["qwen3-tts-tokenizer-12hz-gguf"]
    assert len(_downloads(client)) == 2


def test_remove_and_download_again_restores_the_codec(env):
    client, worker, _, path = env
    out = _download(client, LARGE)
    _drain(worker)
    r = client.post(f"/api/catalog/artifacts/{out['artifact']['id']}/remove",
                    json={"confirm": out["artifact"]["label"]})
    assert r.status_code == 200, r.text
    _drain(worker)
    assert not (path / "flash" / "hf" / CODEC / NAMED).exists()
    again = _download(client, LARGE)
    assert again["codec"]["alias"] == out["codec"]["alias"] and again["codec"]["job"]
    _drain(worker)
    assert (path / "flash" / "hf" / CODEC / NAMED).exists()


def test_an_entry_from_before_is_told_of_its_codec_and_stays_offered(env):
    """It may work with a codec copied beside it by hand."""
    client, worker, hub, path = env
    token, _ = _front_door(client, path)
    hub.codec_fails = True
    alias = _download(client, LARGE)["artifact"]["alias"]
    _drain(worker)
    with new_session() as session:
        art = session.scalars(select(Artifact)).one()
        art.sound_needs = None
        session.commit()
        art = session.scalars(select(Artifact)).one()
        artifact_type.SourceType(hub, hub.detail(LARGE, None, 0)).record(art)
        assert art.sound_needs == artifact_type.CODEC_EARLIER
        session.commit()
        assert supersede(session, art).sound_needs == artifact_type.CODEC_EARLIER
        session.rollback()
    assert _art(client, alias)["needs"] == "codec"
    assert alias in _ask(client, token, ROLES)
