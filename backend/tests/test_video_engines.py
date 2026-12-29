"""Video models and the engines they are for (issue 436): the type by `config.json`, the
engine hint by what mlx-serve reads, and entries recorded for oMLX by default. The names,
tasks and file names are those of real repositories, read on 2026-12-29."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_ready import _add, _files, _inventory, _shown, env  # noqa: F401

from modelharbor.catalog import registry
from modelharbor.catalog.models import Artifact
from modelharbor.db import new_session
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.sources.model_type import config_type, type_by_config

LTX = ("config.json", "connector.safetensors", "transformer-dev.safetensors",
       "gemma4-12b-ltx-v1/config.json", "gemma4-12b-ltx-v1/model.safetensors")
PLAIN = ("config.json", "model.safetensors")
# repository: (task, source tags, model_type in config.json, files)
REPOS = {
    "ddalcu/LTX-2.5-MLX-Serve-8bit": ("text-to-video", ["mlx"], "AudioVideo", LTX),
    "dgrauet/ltx-2.3-mlx-q4": (None, ["mlx"], "AudioVideo", LTX[:3]),
    "notapalindrome/ltx23-mlx-av-q4": (None, [], "AudioVideo", LTX[:3]),
    "ddalcu/MiniMax-H3-FL2VA-MLX-Serve-8bit": ("text-to-video", ["mlx"], "minimax_h3", PLAIN),
    "Anes1032/Wan2.2-TI2V-5B-mlx-q8": ("image-to-video", ["mlx"], "ti2v", PLAIN),
    "dgrauet/CogVideoX-Fun-V1.5-5b-InP-mlx-q4": (
        None, ["mlx"], "cogvideox-fun-inpaint", PLAIN),
    "ddalcu/MiniMax-H3-Image-MLX-Serve-8bit": (
        "text-to-image", ["mlx"], "minimax_h3_image", PLAIN),
    "org/ltx-without-its-connector-mlx": ("text-to-video", ["mlx"], "AudioVideo", PLAIN),
    "org/ltx-builds-mlx": ("text-to-video", ["mlx"], "AudioVideo",
                           ("mlx-4bit/config.json", "mlx-4bit/connector.safetensors",
                            "mlx-4bit/transformer.safetensors")),
    "org/chat-mlx": ("text-generation", ["mlx"], "qwen3", PLAIN),
    # A task the repository names comes before its config.
    "org/tagged-text-mlx": ("text-generation", ["mlx"], "ti2v", PLAIN),
}
SERVE = ["mlx-serve"]


class Api:
    """Stands in for HfApi, one commit per repository. Counts the reads of a base model."""

    def __init__(self):
        self.bases = 0

    def list_models(self, **kw):
        return []

    def model_info(self, repo, revision=None, files_metadata=False, expand=None, timeout=None):
        self.bases += bool(expand)
        task, tags, config, files = REPOS[repo]
        return SimpleNamespace(
            id=repo, sha="b" * 40, tags=tags, pipeline_tag=task, config={"model_type": config},
            card_data=SimpleNamespace(to_dict=lambda: {"base_model": "org/chat-mlx"}),
            siblings=[SimpleNamespace(rfilename=f, size=10, blob_id=None,
                                      lfs=SimpleNamespace(sha256="a" * 64)) for f in files])


def _source() -> HuggingFaceSource:
    src = HuggingFaceSource()
    src.api = Api()
    return src


@pytest.mark.parametrize(("repo", "kind", "engines"), [
    ("ddalcu/LTX-2.5-MLX-Serve-8bit", "video", SERVE),
    ("dgrauet/ltx-2.3-mlx-q4", "video", SERVE),
    ("notapalindrome/ltx23-mlx-av-q4", "video", SERVE),
    ("ddalcu/MiniMax-H3-FL2VA-MLX-Serve-8bit", "video", SERVE),
    ("Anes1032/Wan2.2-TI2V-5B-mlx-q8", "video", []),
    ("dgrauet/CogVideoX-Fun-V1.5-5b-InP-mlx-q4", "video", []),
    ("ddalcu/MiniMax-H3-Image-MLX-Serve-8bit", "image", SERVE),
    ("org/ltx-without-its-connector-mlx", "video", []),
    ("org/ltx-builds-mlx", "video", SERVE),
    ("org/chat-mlx", "text", []),
    ("org/tagged-text-mlx", "text", []),
])
def test_a_repository_gives_the_type_and_the_engine(repo, kind, engines):
    detail = _source().repo_detail(repo)
    assert detail.summary.model_type == kind
    assert [v.engines for v in detail.variants] == [engines]


@pytest.mark.parametrize("config", [None, {}, [], {"model_type": None}, {"model_type": 7},
                                    {"model_type": "qwen3"}])
def test_any_other_config_gives_no_type(config):
    assert type_by_config(config_type(config)) == "unknown"


# ------------------------------------------------------------------ the registry entry
def _entry(alias: str = "m") -> tuple[str | None, list[str]]:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(
            Artifact.alias == alias, Artifact.superseded_by_id.is_(None))).one()
        return art.model_type, list(art.engines)


def _states(client, alias: str = "m") -> dict[str, str]:
    row = next(a for a in client.get("/api/catalog/artifacts").json() if a["alias"] == alias)
    return {s["type"]: s["state"] for s in row["engine_support"] if s["state"] != "unknown"}


@pytest.mark.parametrize(("repo", "stored", "states"), [
    ("ddalcu/LTX-2.5-MLX-Serve-8bit", ("video", SERVE), {"mlx-serve": "compatible"}),
    ("Anes1032/Wan2.2-TI2V-5B-mlx-q8", ("video", []), {}),
    ("org/chat-mlx", ("text", ["omlx"]), {"omlx": "compatible"}),
])
def test_a_download_names_the_engine_and_never_omlx_for_a_video_model(env, repo, stored, states):  # noqa: F811
    client, _, _, _ = env
    client.app.state.hf = _source()
    r = client.post("/api/downloads", json={"repo": repo, "variant": "default", "alias": "m"})
    assert r.status_code == 201, r.text
    assert _entry() == stored and _states(client) == states
    assert client.app.state.hf.api.bases == 0     # the config or the task settled the type


def _old(repo: str, engines=("omlx",), notes=registry.ADDED, **fields) -> None:
    """An entry with a copy on the serving tier, as one from before the hint."""
    made = _add("m", on=("ssd",))
    _files(made, *REPOS[repo][3])
    with new_session() as session:
        art = session.get(Artifact, made)
        art.repo, art.engines, art.notes = repo, list(engines), notes
        [variant] = _source().repo_detail(repo).variants
        art.quantization = variant.quantization
        for name, value in fields.items():
            setattr(art, name, value)
        session.commit()


def _check(client) -> None:
    client.app.state.hf = _source()
    r = client.post("/api/catalog/updates/check")
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("notes", [registry.ADDED, registry.FOUND, f"{registry.ASKED}an agent."])
@pytest.mark.parametrize(("repo", "kind", "engines"), [
    ("ddalcu/LTX-2.5-MLX-Serve-8bit", "video", SERVE),
    ("ddalcu/MiniMax-H3-Image-MLX-Serve-8bit", "image", SERVE),
    ("Anes1032/Wan2.2-TI2V-5B-mlx-q8", "video", []),
    ("org/chat-mlx", "text", ["omlx"]),
])
def test_the_update_check_corrects_an_entry_that_has_the_old_default(
        env, notes, repo, kind, engines):  # noqa: F811
    client, _, _, sc = env
    _old(repo, notes=notes)
    assert _inventory(sc)["m"]["engines"] == ["omlx"]
    _check(client)
    assert _entry() == (kind, engines)
    assert _inventory(sc)["m"]["engines"] == engines
    _check(client)      # and stays so
    assert _entry() == (kind, engines)


@pytest.mark.parametrize("kept", [
    {"notes": "from the provisioning repo"}, {"notes": None},     # a registry import's
    {"engines": ("omlx", "basalt")}, {"engines": ("splash",)},
    {"compatible_engines": ["omlx"]}, {"incompatible_engines": ["splash"]},
])
def test_the_check_keeps_engines_that_someone_chose(env, kept):  # noqa: F811
    client, _, _, _ = env
    _old("ddalcu/LTX-2.5-MLX-Serve-8bit", **kept)
    _check(client)
    assert _entry() == ("video", list(kept.get("engines", ("omlx",))))


@pytest.mark.parametrize(("format_", "kind", "states"), [
    ("mlx", "video", {}), ("mlx", "image", {}), ("mlx", "text", {"omlx": "compatible"}),
    ("mlx", None, {"omlx": "compatible"}), ("gguf", "video", {"llama-server": "compatible"}),
])
def test_an_entry_that_names_no_engine_has_a_default_only_where_it_runs(
        env, format_, kind, states):  # noqa: F811
    client, _, _, _ = env
    _files(_add("m"), "m.gguf" if format_ == "gguf" else "model.safetensors", format=format_)
    with new_session() as session:
        session.scalars(select(Artifact)).one().model_type = kind
        session.commit()
    assert _states(client) == states


# ------------------------------------------------------------------ folders
PARTS = ("transformer/config.json", "transformer/model.safetensors", "vae/config.json",
         "vae/model.safetensors")


@pytest.mark.parametrize(("fields", "offered"), [
    ({"engines": ["mlx-serve"]}, True),
    ({"engines": ["omlx"]}, False),
    ({"engines": ["omlx", "mlx-serve"]}, False),     # it may go to oMLX
    ({"engines": ["omlx"], "incompatible_engines": ["omlx"],
      "compatible_engines": ["mlx-serve"]}, True),   # the user's word
    ({"engines": []}, False),
])
def test_a_model_for_mlx_serve_is_offered_where_omlx_would_not_find_it(
        env, fields, offered):  # noqa: F811
    client, _, _, sc = env
    made = _add("m", on=("ssd",))
    _files(made, *PARTS)
    with new_session() as session:
        art = session.get(Artifact, made)
        for name, value in fields.items():
            setattr(art, name, value)
        session.commit()
    found = _inventory(sc)
    assert ("m" in found) is offered
    if offered:
        assert found["m"]["files"]["model"].endswith("hf/org/m")
        assert _shown(client)["m"] is None
