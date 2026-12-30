"""Draft models (issues 445 to 448; docs/model-browser.md, "Draft models"): the role set on
download, kept off the front door's model list, linked and unlinked by the user."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from test_ready import _add, _inventory, _link, env  # noqa: F401
from test_splash_drafts import GGUF, MLX, _download
from test_splash_drafts import env as hub_env  # noqa: F401

from modelharbor.catalog.models import Artifact, DependencyKind
from modelharbor.db import new_session
from modelharbor.sources import draft_detect


def _config(architecture: str | None = None, kind: str = "qwen3", **more) -> dict:
    named = {"architectures": [architecture]} if architecture else {}
    return named | {"model_type": kind} | more


@pytest.mark.parametrize(("config", "splash"), [
    (_config("DFlash2DraftModel"), True),
    (_config("DFlash2DraftModel", quantization={"bits": 8}), False),
    (_config("DFlash2DraftModel",
             quantization_config={"quant_method": "fractional_q4"}), True),
    (_config("DFlashDraftModel"), False),
    (_config("Gemma4AssistantForCausalLM", "gemma4_assistant"), False),
    (_config("Qwen3DSparkModel"), False),
    (_config("LlamaForCausalLMEagle3", "llama"), False),
    (_config("Eagle3Speculator"), False),
    (_config(None, "qwen3_5_mtp"), False),
])
def test_a_drafts_config_says_so(config, splash):
    assert draft_detect.from_config(config).splash is splash


@pytest.mark.parametrize("config", [
    _config("Qwen3MoeForCausalLM", "qwen3_moe"), _config(None, "llama"), {},
])
def test_a_models_config_is_no_draft(config):
    assert draft_detect.from_config(config) is None


def test_gguf_drafts_are_told_by_every_weight_files_name():
    assert draft_detect.from_names(["dflash-m-Q8.gguf"]) is not None
    assert draft_detect.from_names(["mtp-m.gguf", "mmproj-F16.gguf"]) is not None
    assert draft_detect.from_names(["m-Q4.gguf", "mtp-m.gguf"]) is None
    assert draft_detect.from_names(["m-MTP-Q4.gguf"]) is None


def _row(label: str) -> tuple[str, list[str]]:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.alias == label)).one()
        return art.role, list(art.engines)


def test_a_downloaded_draft_has_the_role_and_a_later_download_keeps_the_users(hub_env):  # noqa: F811
    client, _, hub, _ = hub_env
    hub.configs[MLX] = _config("DFlash2DraftModel")
    out = _download(client, MLX)
    alias = out["artifact"]["alias"]
    assert out["artifact"]["role"] == "draft" and out["draft"] is None
    assert _row(alias) == ("draft", ["splash"])
    url = f"/api/catalog/artifacts/{out['artifact']['id']}"
    assert client.patch(url, json={"role": "target"}).status_code == 200
    client.post("/api/downloads", json={"repo": MLX, "variant": "default", "tier_id": 2})
    assert _row(alias)[0] == "target"


def test_a_model_stays_a_target(hub_env):  # noqa: F811
    client, _, _, _ = hub_env
    assert _download(client, GGUF)["artifact"]["role"] == "target"


def _draft(alias: str, format_: str = "mlx", role: str = "draft") -> int:
    draft = _add(alias, on=("ssd",))
    with new_session() as session:
        art = session.get(Artifact, draft)
        art.format, art.role = format_, role
        session.commit()
    return draft


def test_an_unlinked_draft_is_not_a_model_for_the_front_door(env):  # noqa: F811
    client, _, token, sc = env
    _add("m", on=("ssd",))
    _draft("d")
    assert set(_inventory(sc)) == {"m"}
    r = client.post("/api/agent/serving/prepare", headers={"Authorization": f"Bearer {token}"},
                    json={"alias": "d", "draft": None, "request_id": "x"})
    assert r.status_code == 409 and "is a draft" in r.text


def test_the_user_links_and_unlinks_a_draft(env):  # noqa: F811
    client, _, _, sc = env
    model, draft = _add("m", on=("ssd",)), _draft("d")
    other = _draft("g", format_="gguf")
    url = f"/api/catalog/artifacts/{model}/drafts"
    found = client.get(url).json()
    assert found["linked"] == [] and [c["label"] for c in found["candidates"]] == ["d"]

    r = client.post(url, json={"draft_id": draft})
    assert r.status_code == 200, r.text
    assert r.json()["dependencies"] == ["d"]
    assert [p["alias"] for p in _inventory(sc)["m"]["drafts"]] == ["d"]
    assert client.post(url, json={"draft_id": draft}).status_code == 200   # once
    assert client.post(url, json={"draft_id": other}).status_code == 409   # formats

    assert client.delete(f"{url}/{draft}").json()["dependencies"] == []
    assert client.delete(f"{url}/{draft}").status_code == 404


def test_only_a_draft_is_linked_and_a_linked_one_keeps_its_role(env):  # noqa: F811
    client = env[0]
    model, plain = _add("m", on=("ssd",)), _add("plain", on=("ssd",))
    url = f"/api/catalog/artifacts/{model}/drafts"
    assert client.post(url, json={"draft_id": plain}).status_code == 409
    plain_url = f"/api/catalog/artifacts/{plain}"
    assert client.patch(plain_url, json={"role": "draft"}).status_code == 200
    assert client.post(url, json={"draft_id": plain}).status_code == 200
    assert client.patch(f"/api/catalog/artifacts/{plain}",
                        json={"role": "target"}).status_code == 409   # linked
    assert client.patch(f"/api/catalog/artifacts/{model}",
                        json={"role": "draft"}).status_code == 409    # has a draft


def test_a_draft_denied_for_splash_does_not_make_its_model_compatible(env):  # noqa: F811
    client = env[0]
    model, draft = _add("m", on=("ssd",)), _draft("d")
    _link(model, draft, DependencyKind.draft)

    def state() -> str:
        rows = client.get("/api/catalog/artifacts").json()
        m = next(a for a in rows if a["alias"] == "m")
        return next(r["state"] for r in m["engine_support"] if r["type"] == "splash")

    url = f"/api/catalog/artifacts/{draft}"
    assert state() == "unknown"
    assert client.patch(url, json={"compatible_engines": ["splash"]}).status_code == 200
    assert state() == "compatible"   # the user's Allowed on the draft counts
    r = client.patch(url, json={"compatible_engines": [], "incompatible_engines": ["splash"]})
    assert r.status_code == 200 and state() == "unknown"
