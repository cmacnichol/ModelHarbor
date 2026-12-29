"""Splash's DFlash2 drafts: which models have one, and linking, downloading and listing it
with them (docs/model-browser.md, "Splash drafts")."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from test_downloads import Hub, _jobs, _make, _tiers
from test_ready import _agent, _auth, _inventory

from modelharbor.agent import executor
from modelharbor.agent.client import ServiceClient
from modelharbor.agent.local import Worker
from modelharbor.catalog.importer import import_registry
from modelharbor.catalog.models import Artifact
from modelharbor.db import new_session
from modelharbor.sources import splash
from modelharbor.sources.base import (
    FileInfo,
    ModelDetail,
    ModelSummary,
    SourceGated,
    SourceUnavailable,
    VariantInfo,
)

DRAFT = "incoai/Qwen3.6-35B-A3B-DFlash2"
BASE = "Qwen/Qwen3.6-35B-A3B"
GGUF, MLX = "org/Q-GGUF", "org/Q-MLX"


def _config(kind: str, layers: int, hidden: int, vocab: int) -> dict:
    return {"model_type": kind, "text_config": {
        "model_type": f"{kind}_text", "num_hidden_layers": layers, "hidden_size": hidden,
        "vocab_size": vocab}}


MOE_35 = _config("qwen3_5_moe", 40, 2048, 248320)


class SplashHub(Hub):
    """A GGUF and an MLX build of one family's fine-tune, the official base and the draft."""

    def __init__(self) -> None:
        super().__init__()
        self.content |= {"model.safetensors": b"d" * 600, "model-mlx.safetensors": b"x" * 700}
        self.configs: dict[str, dict] = {BASE: MOE_35, MLX: MOE_35}
        self.bases: dict[str, list[str]] = {GGUF: [BASE]}
        self.architectures = {GGUF: "qwen35moe", MLX: "qwen3_5_moe"}
        self.asked: list[str] = []
        self.draft_fails = False

    def _variant(self, repo: str) -> VariantInfo:
        if repo == GGUF:
            files, fmt, quant = [self._file("m-Q4.gguf")], "gguf", "Q4"
        elif repo == MLX:
            files = [self._file("model-mlx.safetensors"),
                     FileInfo(path="config.json", size=len(self.content["config.json"]))]
            fmt, quant = "mlx", "4bit"
        else:
            files, fmt, quant = [self._file("model.safetensors")], "safetensors", None
        return VariantInfo(key="default", format=fmt, quantization=quant, fit="fits",
                           files=files, dependencies=[], include=[],
                           total_bytes=sum(f.size for f in files))

    def detail(self, repo, revision, memory_budget_gb):
        if repo == DRAFT and self.draft_fails:
            raise SourceUnavailable(f"the source did not answer for {repo}", repo)
        return ModelDetail(
            summary=ModelSummary(repo=repo), revision=revision or self.revision,
            license="apache-2.0", architecture=self.architectures.get(repo),
            base_model=self.bases.get(repo, []), variants=[self._variant(repo)])

    def repo_config(self, repo, revision, path="config.json"):
        self.asked.append(repo)
        folder = path.rpartition("/")[0]
        return self.configs.get(f"{repo}/{folder}" if folder else repo)

    def base_models(self, repo):
        return self.bases.get(repo, [])


@pytest.fixture
def env(tmp_path):
    client, _, _, path = _make(tmp_path, _tiers(tmp_path))
    hub = SplashHub()
    client.app.state.hf = hub
    worker = Worker(client.app.state.settings, fetch=hub.fetch)
    return client, worker, hub, path


def _download(client, repo, **body):
    r = client.post("/api/downloads", json={"repo": repo, "variant": "default"} | body)
    assert r.status_code == 201, r.text
    return r.json()


def _drain(worker):
    for _ in range(12):
        worker.tick()


def _front_door(client, path):
    token = _agent(client, "ai-01")
    sc = ServiceClient("http://testserver", token, http=client)
    marker = sc.tiers(["ssd"])["tiers"]["ssd"]["marker_id"]
    (path / "ssd").mkdir(exist_ok=True)
    executor.write_marker(path / "ssd", marker, "ssd")
    return token, sc


def _drafts(alias: str) -> list[str]:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(
            Artifact.alias == alias, Artifact.superseded_by_id.is_(None))).one()
        return [d.requires.repo for d in art.dependencies]


# ---------------------------------------------------------------- matching

@pytest.mark.parametrize("family", splash.FAMILIES, ids=lambda f: f.name)
def test_every_family_is_told_by_its_shape(family):
    config = _config(family.model_type, family.layers, family.hidden, family.vocab)
    assert splash.family_of_config(config) is family
    flat = config["text_config"] | {"model_type": family.model_type}
    assert splash.family_of_config(flat) is family


def test_another_shape_or_a_draft_is_no_family():
    assert splash.family_of_config(_config("qwen3_5_moe", 24, 2048, 248320)) is None
    assert splash.family_of_config({"model_type": "qwen3", "num_hidden_layers": 6,
                                    "hidden_size": 2048, "vocab_size": 248320}) is None


def _find(hub, repo, format_):
    return splash.find_family(hub, repo, "a" * 40, format_, hub.detail(repo, None, 0))


def test_gguf_is_matched_by_its_base_and_architecture():
    hub = SplashHub()
    assert _find(hub, GGUF, "gguf").draft_repo == DRAFT
    # Through a base that holds no config itself.
    hub.bases = {GGUF: ["org/other-GGUF"], "org/other-GGUF": [BASE]}
    assert _find(hub, GGUF, "gguf").draft_repo == DRAFT
    # The base's own shape counts, whatever it is named.
    hub.configs[BASE] = _config("qwen3_5_moe", 24, 2048, 248320)
    hub.bases = {GGUF: [BASE]}
    assert _find(hub, GGUF, "gguf") is None


@pytest.mark.parametrize(("base", "kind", "layers", "hidden", "draft"), [
    ("Qwen/Qwen4-35B-A3B", "qwen4_moe", 40, 2048, "incoai/Qwen4-35B-A3B-DFlash2"),
    ("Qwen/Qwen3.8-Flash-Next", "qwen4_exp", 48, 2560, "incoai/Qwen3.8-Flash-Next-DFlash2"),
])
def test_one_gguf_architecture_two_families(base, kind, layers, hidden, draft):
    hub = SplashHub()
    hub.architectures[GGUF] = "qwen4exp"
    hub.bases[GGUF] = [base]
    hub.configs[base] = _config(kind, layers, hidden, 248320)
    assert _find(hub, GGUF, "gguf").draft_repo == draft


def test_the_name_alone_matches_nothing():
    hub = SplashHub()
    hub.bases = {}
    assert _find(hub, GGUF, "gguf") is None


def test_an_unreadable_base_is_known_by_its_id():
    hub = SplashHub()

    def gated(repo, revision, path="config.json"):
        raise SourceGated(f"{repo} is gated", repo)

    hub.repo_config = gated
    assert _find(hub, GGUF, "gguf").draft_repo == DRAFT


def test_another_architecture_costs_no_read():
    hub = SplashHub()
    hub.architectures[GGUF] = "llama"
    assert _find(hub, GGUF, "gguf") is None
    hub.architectures[MLX] = "llama"
    assert _find(hub, MLX, "mlx") is None
    assert hub.asked == []


def test_an_mlx_repository_is_matched_by_its_own_config():
    hub = SplashHub()
    assert _find(hub, MLX, "mlx").draft_repo == DRAFT
    hub.configs[MLX] = _config("qwen3_5_moe", 24, 2048, 248320)
    hub.bases[MLX] = [BASE]   # a smaller distillation of the base
    assert _find(hub, MLX, "mlx") is None


@pytest.mark.parametrize(("repo", "format_"), [(GGUF, "gguf"), (MLX, "mlx")])
def test_a_look_alike_splash_does_not_list_has_no_draft(repo, format_):
    hub = SplashHub()
    hub.configs["Qwen/Qwen3.5-35B-A3B"] = MOE_35
    hub.bases[repo] = ["Qwen/Qwen3.5-35B-A3B"]
    assert _find(hub, repo, format_) is None
    hub.bases = {repo: ["org/between"], "org/between": ["Qwen/Qwen3.5-35B-A3B"]}
    if format_ == "gguf":
        assert _find(hub, repo, format_) is None


def test_an_mlx_build_folder_is_matched_by_its_own_config():
    hub = SplashHub()
    hub.architectures[MLX] = "llama"   # what the root says
    hub.configs = {MLX: _config("llama", 2, 64, 100), f"{MLX}/mlx-4bit": MOE_35}
    detail = hub.detail(MLX, None, 0)
    assert splash.find_family(hub, MLX, "a" * 40, "mlx", detail, "mlx-4bit").draft_repo == DRAFT
    assert splash.find_family(hub, MLX, "a" * 40, "mlx", detail) is None


def test_only_what_splash_serves_is_matched():
    assert _find(SplashHub(), MLX, "safetensors") is None


# ---------------------------------------------------------------- download

@pytest.mark.parametrize("repo", [GGUF, MLX])
def test_a_download_links_and_downloads_the_draft(env, repo):
    client, worker, hub, path = env
    out = _download(client, repo)
    draft = out["draft"]["alias"]
    assert draft == "qwen3.6-35b-a3b-dflash2" and out["draft"]["job"] is not None
    assert _drafts(out["artifact"]["alias"]) == [DRAFT]
    _drain(worker)
    assert (path / "flash" / "hf" / "incoai" / "Qwen3.6-35B-A3B-DFlash2"
            / "model.safetensors").exists()
    assert {state for op, _, _, state in _jobs(client) if op == "download"} == {"done"}

    token, sc = _front_door(client, path)
    model = out["artifact"]["alias"]
    listed = _inventory(sc)
    assert draft not in listed   # a dependency, not a model of its own
    [entry] = listed[model]["drafts"]
    assert entry["alias"] == draft and entry["engines"] == ["splash"]

    body = {"alias": model, "draft": draft, "request_id": "r"}
    for _ in range(6):
        ready = client.post("/api/agent/serving/prepare", headers=_auth(token), json=body)
        if ready.status_code == 200:
            break
        _drain(worker)
    assert ready.status_code == 200, ready.text
    assert ready.json()["files"]["draft"].endswith("hf/incoai/Qwen3.6-35B-A3B-DFlash2")


def test_a_second_model_shares_the_draft(env):
    client, worker, _, _ = env
    first = _download(client, GGUF)
    _drain(worker)
    second = _download(client, MLX)
    assert second["draft"] == {"alias": first["draft"]["alias"], "job": None, "note": None}
    assert _drafts(second["artifact"]["alias"]) == [DRAFT]


def test_a_model_without_a_family_gets_no_draft(env):
    client, _, hub, _ = env
    hub.architectures[GGUF] = "llama"
    assert _download(client, GGUF)["draft"] is None


def test_a_draft_that_cannot_be_read_leaves_the_download(env):
    client, worker, hub, _ = env
    hub.draft_fails = True
    out = _download(client, GGUF)
    assert "was not added" in out["draft"]["note"] and out["draft"]["alias"] is None
    assert _drafts(out["artifact"]["alias"]) == []
    _drain(worker)
    assert [state for op, _, _, state in _jobs(client) if op == "download"] == ["done"]


def test_a_model_already_in_the_library_can_get_its_draft(env):
    client, worker, hub, _ = env
    hub.draft_fails = True
    art = _download(client, GGUF)["artifact"]
    _drain(worker)
    hub.draft_fails = False
    r = client.post("/api/downloads/drafts", json={"artifact_id": art["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["job"]["state"] == "queued"
    assert _drafts(art["alias"]) == [DRAFT]
    again = client.post("/api/downloads/drafts", json={"artifact_id": art["id"]})
    assert again.json()["job"] is None
    assert _drafts(art["alias"]) == [DRAFT]


def test_get_draft_says_when_there_is_none(env):
    client, _, hub, _ = env
    hub.architectures[GGUF] = "llama"
    art = _download(client, GGUF)["artifact"]
    r = client.post("/api/downloads/drafts", json={"artifact_id": art["id"]})
    assert r.json() == {"alias": None, "job": None,
                        "note": "Splash has no draft for this model"}


def test_approving_a_requested_download_brings_the_draft(env):
    client, _, _, _ = env
    asked = client.post("/api/downloads/requests", json={"repo": GGUF, "variant": "default"})
    assert asked.status_code == 201 and asked.json()["draft"] is None
    assert _drafts(asked.json()["artifact"]["alias"]) == []   # nothing until approved
    r = client.post(f"/api/jobs/{asked.json()['job']['id']}/approve")
    assert r.status_code == 200, r.text
    assert _drafts(asked.json()["artifact"]["alias"]) == [DRAFT]
    assert len([j for j in _jobs(client) if j[0] == "download"]) == 2


@pytest.mark.parametrize("repo", [GGUF, MLX])
def test_a_proposed_download_of_the_draft_is_approved_by_the_click(env, repo):
    client, worker, _, path = env
    asked = client.post("/api/downloads/requests", json={"repo": DRAFT, "variant": "default"})
    assert asked.status_code == 201, asked.text
    out = _download(client, repo)
    assert out["draft"]["job"]["id"] == asked.json()["job"]["id"]
    assert out["draft"]["job"]["state"] == "queued"
    _drain(worker)
    assert [state for op, _, _, state in _jobs(client) if op == "download"] == ["done"] * 2
    assert (path / "flash" / "hf" / "incoai" / "Qwen3.6-35B-A3B-DFlash2"
            / "model.safetensors").exists()


def test_remove_and_download_again_restores_the_draft(env):
    client, worker, _, path = env
    out = _download(client, GGUF)
    _drain(worker)
    r = client.post(f"/api/catalog/artifacts/{out['artifact']['id']}/remove",
                    json={"confirm": out["artifact"]["label"]})
    assert r.status_code == 200, r.text
    _drain(worker)
    again = _download(client, GGUF)
    assert again["draft"]["job"] is not None
    _drain(worker)
    assert (path / "flash" / "hf" / "incoai" / "Qwen3.6-35B-A3B-DFlash2"
            / "model.safetensors").exists()


def test_a_registry_import_keeps_the_draft_it_did_not_name(env):
    client, _, _, path = env
    out = _download(client, GGUF)
    alias = out["artifact"]["alias"]
    storage = path / "provisioning" / "storage"
    storage.mkdir(parents=True)
    (storage / "models.yml").write_text(
        f"models:\n  {alias}:\n    repo: {GGUF}\n    format: gguf\n    draft: own\n"
        "  own:\n    repo: org/own-GGUF\n    format: gguf\n    role: draft\n",
        encoding="utf-8")
    with new_session() as session:
        import_registry(session, storage.parent)
    assert sorted(_drafts(alias)) == [DRAFT, "org/own-GGUF"]
