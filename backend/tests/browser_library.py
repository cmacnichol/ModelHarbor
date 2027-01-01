"""Library acceptance in a real browser. How to run: README, "Browser checks"."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from browser_support import browser_page
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import Dialog, Page, expect
from sqlalchemy import select
from test_downloads import REV, REV2, _artifact, _start
from test_hold import _hold, _provisioning
from test_import import REPO, Source, _headed, _make, _one, _put

from modelharbor.agent.local import Worker
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    EngineStatus,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session

Library = tuple[Page, TestClient, Worker, Source, Path]


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    client, worker, hub, root = _make(tmp_path)
    with browser_page(client) as page:
        yield page, client, worker, hub, root


def test_library_inspector_and_transfers(library: Library) -> None:
    page, client, _, _, _ = library
    assert _start(client, alias="eight").status_code == 201
    page.goto("http://testserver/#library")
    search = page.get_by_role("searchbox", name="Filter models", exact=False)
    search.fill("eigh")
    page.get_by_role("button", name="eight", exact=True).click()
    panel = page.get_by_role("complementary", name="Inspector")
    expect(panel.get_by_text("Requests (30 d)")).to_be_visible()
    panel.get_by_role("button", name="Add note", exact=True).click()
    draft = panel.get_by_role("textbox", name="Note for eight")
    draft.fill("Unsaved comparison")
    panel.get_by_role("button", name="Transfers").click()
    expect(panel.get_by_role("listitem").filter(has_text="eight")).to_be_visible()
    panel.get_by_role("link", name="Open Transfers").click()
    expect(page.get_by_role("heading", name="Transfers", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Cancel", exact=True)).to_be_visible()
    page.get_by_role("navigation").get_by_role("button", name="Library").click()
    expect(search).to_have_value("eigh")
    panel.get_by_role("button", name="Model", exact=True).click()
    expect(draft).to_have_value("Unsaved comparison")
    expect(panel.get_by_text("Requests (30 d)")).to_be_visible()


def test_library_column_headers_sort(library: Library) -> None:
    """Size and Alias sort from their headers, the menu follows, and the address keeps it."""
    page, client, _, _, _ = library
    for variant, alias in (("Q4", "b-four"), ("Q8", "a-eight")):
        assert _start(client, variant=variant, alias=alias).status_code == 201
    size = {a: _artifact(client, a)["total_bytes"] for a in ("a-eight", "b-four")}
    largest = sorted(size, key=lambda a: size[a], reverse=True)
    assert size[largest[0]] > size[largest[1]]
    page.goto("http://testserver/#library")
    names = page.locator("table.library-models .alias-toggle")
    menu = page.get_by_role("combobox", name="Sort models")
    by_size = page.get_by_role("columnheader", name="Size")
    by_alias = page.get_by_role("columnheader", name="Alias / Repository")
    expect(by_size).to_have_attribute("aria-sort", "none")

    by_size.get_by_role("button").click()
    expect(names).to_have_text(largest)
    expect(by_size).to_have_attribute("aria-sort", "descending")
    expect(menu).to_have_value("size")
    by_size.get_by_role("button").click()
    expect(names).to_have_text(largest[::-1])
    expect(by_size).to_have_attribute("aria-sort", "ascending")
    page.reload()
    expect(names).to_have_text(largest[::-1])

    by_alias.get_by_role("button").click()
    expect(names).to_have_text(["a-eight", "b-four"])
    expect(by_alias).to_have_attribute("aria-sort", "ascending")
    expect(by_size).to_have_attribute("aria-sort", "none")
    expect(menu).to_have_value("alias")


def test_library_note_and_admin_confirmation(
    library: Library, monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, client, worker, _, _ = library
    assert _start(client, alias="eight").status_code == 201
    worker.tick()
    page.goto("http://testserver/#library")
    page.get_by_role("button", name="Add a note for eight").click()
    page.get_by_role("textbox", name="Note for eight").fill("Keep for comparison")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_role("button", name="Note for eight")).to_be_visible()
    page.reload()
    page.get_by_role("button", name="Note for eight").click()
    expect(page.get_by_role("textbox", name="Note for eight")).to_have_value("Keep for comparison")
    page.get_by_role("button", name="eight", exact=True).click()
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", "browser-fixture")
    prompts = []

    def answer(dialog: Dialog) -> None:
        prompts.append(dialog.message)
        dialog.accept("browser-fixture")

    page.on("dialog", answer)
    page.get_by_role("button", name="Remove model…").click()
    page.get_by_label("Type eight to confirm").fill("eight")
    page.get_by_role("button", name="Remove model", exact=True).click()
    expect(page.get_by_text("removing", exact=True).first).to_be_visible()
    assert len(prompts) == 1 and "admin token" in prompts[0]
    worker.tick()
    assert _artifact(client, "eight")["removed"]


def test_found_header_hint(library: Library) -> None:
    page, client, worker, hub, root = library
    hub.results = [REPO]
    data = _headed(hub, general_name="M Chat 8B", general_quantized_by="org")
    _put(root, "flash", "", {"m-Q8.gguf": data})
    _one(client, worker)
    page.goto("http://testserver/#library")
    hint = page.get_by_title("What the file's GGUF header", exact=False)
    expect(hint).to_contain_text("M Chat 8B")
    expect(hint).to_contain_text("by org")


def test_registry_import_explains_held_alias(library: Library) -> None:
    page, client, _, _, root = library
    repo = root / "provisioning"
    _provisioning(repo, REV)
    assert isinstance(client.app, FastAPI)
    client.app.state.settings.registry.repo = str(repo)
    assert client.post("/api/catalog/import/registry").status_code == 200
    assert _hold(client, "big").status_code == 200
    _provisioning(repo, REV2)
    page.goto("http://testserver/#library")
    page.get_by_role("button", name="Import registry").click()
    expect(page.get_by_text(f"big: held at {REV[:8]}", exact=False)).to_be_visible()
    assert _artifact(client, "big")["revision"] == REV
    assert _artifact(client, "small")["revision"] == REV2


def test_library_tags(library: Library, tmp_path: Path) -> None:
    """Add, filter by, rename, merge and delete a tag, and the switches in Settings."""
    page, client, worker, hub, _ = library
    page.set_viewport_size({"width": 1400, "height": 900})
    for variant, alias in (("Q4", "four"), ("Q8", "eight")):
        assert _start(client, variant=variant, alias=alias).status_code == 201
    worker.tick()

    def tags(alias: str) -> list[str]:
        return _artifact(client, alias)["tags"]

    page.goto("http://testserver/#library")
    panel = page.get_by_role("complementary", name="Inspector")
    rows = page.locator("table.library-models tbody tr")

    def add(alias: str, tag: str) -> None:
        page.get_by_role("button", name=alias, exact=True).click()
        panel.get_by_role("textbox", name=f"Add a tag to {alias}").or_(
            panel.get_by_role("combobox", name=f"Add a tag to {alias}")).fill(tag)
        panel.get_by_role("button", name="Add", exact=True).click()

    add("four", "  coding ")
    expect(rows.filter(has_text="four").get_by_role("button", name="coding")).to_be_visible()
    add("four", "Long context")
    expect(panel.get_by_role("list", name="Tags of four").get_by_role("listitem")).to_have_count(2)
    page.get_by_role("button", name="eight", exact=True).click()
    offered = panel.locator("#tags-in-use option")
    assert offered.evaluate_all("o => o.map(x => x.value)") == ["coding", "Long context"]
    add("eight", "CODING")
    expect(panel.get_by_role("button", name="Remove tag coding from eight")).to_be_visible()
    assert (tags("four"), tags("eight")) == (["coding", "Long context"], ["coding"])
    add("eight", "x" * 41)
    expect(panel.get_by_role("alert")).to_contain_text("a tag is at most 40 characters")
    add("eight", "codign")
    expect(panel.get_by_role("list", name="Tags of eight").get_by_role("listitem")).to_have_count(2)

    # Filter: from a row, through the address, a chip and the text box.
    rows.filter(has_text="four").get_by_role("button", name="Long context").click()
    expect(rows).to_have_count(1)
    assert page.evaluate("location.hash") == "#library?tag=Long+context"
    page.reload()
    expect(rows).to_have_count(1)
    page.get_by_role("button", name="Remove filter tag Long context").click()
    expect(rows).to_have_count(2)
    search = page.get_by_role("searchbox", name="Filter models", exact=False)
    search.fill("LONG con")
    expect(rows).to_have_count(1)
    search.fill("")

    # Across the library: a merge with the filter following it, then a delete.
    page.get_by_text("Filters", exact=True).click()
    page.get_by_role("checkbox", name="codign").check()
    expect(rows).to_have_count(1)
    page.get_by_role("button", name="Rename or delete tags").click()
    page.screenshot(path=tmp_path / "tags.png")
    page.get_by_role("button", name="Rename tag codign").click()
    page.get_by_role("textbox", name="New name for tag codign").fill("Coding")
    expect(page.get_by_text("Merges codign into coding.")).to_be_visible()
    page.get_by_role("button", name="Merge", exact=True).click()
    expect(page.get_by_role("button", name="Remove filter tag coding")).to_be_visible()
    expect(rows).to_have_count(2)
    assert (tags("four"), tags("eight")) == (["coding", "Long context"], ["coding"])
    page.get_by_role("button", name="Delete tag coding").click()
    expect(page.get_by_text("Delete this tag from 2 models?")).to_be_visible()
    page.screenshot(path=tmp_path / "delete.png")
    page.get_by_role("button", name="Delete tag", exact=True).click()
    expect(page.get_by_role("button", name="Remove filter tag coding")).to_have_count(0)
    expect(page.get_by_role("checkbox", name="coding")).to_have_count(0)
    assert (tags("four"), tags("eight")) == (["Long context"], [])

    # A newer revision takes the tags; the superseded one shows them read-only.
    hub.revision = REV2
    assert _start(client, variant="Q4", alias="four").status_code == 201
    page.goto("http://testserver/#library?showSuperseded=1")
    page.get_by_role("button", name=f"four@{REV[:8]}", exact=True).click()
    expect(panel.get_by_role("button", name="Long context")).to_be_visible()
    expect(panel.get_by_text("The tags of a superseded revision are read-only.")).to_be_visible()
    expect(panel.get_by_role("button", name="Add", exact=True)).to_have_count(0)
    assert tags("four") == ["Long context"]

    page.goto("http://testserver/#settings")
    box = page.locator("section", has=page.get_by_role("heading", name="MCP clients and the"))
    expect(box.get_by_role("checkbox", name="Tags in the assistant's context")).to_be_checked()
    box.get_by_role("checkbox", name="Tags in the MCP model list").uncheck()
    box.get_by_role("button", name="Save").click()
    expect(box.get_by_text("Saved.")).to_be_visible()
    assert client.get("/api/settings").json()["mcp_assistant"]["mcp_tags"] is False


def test_library_says_why_a_build_is_not_offered(library: Library, tmp_path: Path) -> None:
    page, client, _, _, _ = library
    with new_session() as session:
        # A file beside the build: no view can show it.
        for alias, folder, more in (("build", "mlx-8bit/", ("LICENSE",)), ("whole", "", ())):
            art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision=REV)
            art.files = [ArtifactFile(path=f, size=10, sha256="a" * 64)
                         for f in (folder + "config.json", folder + "model.safetensors", *more)]
            session.add(art)
        session.commit()
    panel = page.get_by_role("complementary", name="Inspector")
    line = panel.get_by_text("Not offered to the front door", exact=False)

    def inspect(alias: str) -> None:
        page.goto("http://testserver/")
        page.goto("http://testserver/#library")
        page.get_by_role("button", name=alias, exact=True).click()
        expect(panel.get_by_role("heading", name=alias, exact=True)).to_be_visible()

    inspect("build")
    expect(line).to_have_count(0)   # no agent lists a front door
    token = client.post("/api/agents", json={"name": "ai-01"}).json()["token"]
    r = client.post("/api/agent/engines", headers={"Authorization": f"Bearer {token}"}, json={
        "engines": [{"name": "berth", "type": "berth", "reachable": False, "models": []}]})
    assert r.status_code == 204, r.text
    inspect("build")
    expect(line).to_contain_text("its model files are in a folder inside hf/org/build")
    page.screenshot(path=tmp_path / "not-offered.png")
    inspect("whole")
    expect(line).to_have_count(0)


def test_several_models_are_set_to_automatic_after_a_preview(
    library: Library, tmp_path: Path,
) -> None:
    page, client, _, _, _ = library
    page.set_viewport_size({"width": 1400, "height": 900})
    body = client.get("/api/automation").json()["settings"] | {"demand": "auto"}
    assert client.put("/api/automation", json=body).status_code == 200
    with new_session() as session:
        ready = session.scalars(select(Tier).where(Tier.role == "ready")).first()
        for alias in ("used", "quiet", "free", "draft"):
            art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision=REV,
                           total_bytes=1000, assigned_tier=None if alias == "free" else ready)
            art.files = [ArtifactFile(path="model.safetensors", size=1000, sha256="a" * 64)]
            art.copies = [Copy(tier=ready, path=f"hf/org/{alias}", state=CopyState.verified,
                               verified_at=utcnow())]
            session.add(art)
        session.flush()
        ids = {a.alias: a.id for a in session.scalars(select(Artifact))}
        session.add(Dependency(artifact_id=ids["quiet"], requires_id=ids["draft"],
                               kind=DependencyKind.draft))
        session.commit()
    assert client.post("/api/usage", json={"artifact": "used"}).status_code == 204
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)

    page.goto("http://testserver/#library")
    box = {a: page.get_by_role("checkbox", name=f"Select {a}", exact=False) for a in ids}
    expect(box["free"]).to_be_disabled()
    expect(box["free"]).to_have_accessible_name("Select free (not possible: already automatic)")
    expect(box["draft"]).to_be_disabled()
    expect(box["draft"]).to_have_attribute(
        "title", "Cannot be selected: a dependency: it follows quiet")
    # From the keyboard, and without changing which model the inspector shows.
    panel = page.get_by_role("complementary", name="Inspector")
    shown = panel.get_by_role("heading", level=2).inner_text()
    box["used"].focus()
    page.keyboard.press("Space")
    expect(box["used"]).to_be_checked()
    expect(panel.get_by_role("heading", level=2)).to_have_text(shown)
    every = page.get_by_role("checkbox", name="Select every listed model", exact=False)
    assert every.evaluate("b => b.indeterminate")
    every.click()
    expect(page.get_by_text("2 models selected")).to_be_visible()

    # A filter leaves a hidden model out of the step.
    search = page.get_by_role("searchbox", name="Filter models", exact=False)
    search.fill("used")
    expect(page.get_by_text("1 model selected · 1 more hidden by the filters")).to_be_visible()
    page.get_by_role("button", name="Set to Automatic…").click()
    step = page.get_by_role("group", name="Set models to Automatic")
    expect(step).to_be_focused()
    listed = step.get_by_role("list", name="Models to set to Automatic").get_by_role("listitem")
    expect(listed).to_have_count(1)
    search.fill("")
    expect(listed).to_have_count(2)

    queued = step.get_by_role("region", name="Queued at once").get_by_role("listitem")
    expect(queued).to_have_count(1)
    expect(queued).to_contain_text("used")
    expect(step).to_contain_text("Their dependencies become automatic with them: draft.")
    expect(step).to_contain_text("a full serving tier refuses such a copy")
    page.screenshot(path=tmp_path / "automatic.png")
    page.set_viewport_size({"width": 390, "height": 800})
    page.screenshot(path=tmp_path / "automatic-narrow.png")
    page.set_viewport_size({"width": 1400, "height": 900})
    assert writes == [] and client.get("/api/jobs").json()["jobs"] == []

    step.get_by_role("button", name="Set 2 models to Automatic").click()
    expect(page.get_by_text("Set 2 models to Automatic: ", exact=False)).to_be_visible()
    expect(step).to_have_count(0)
    expect(box["used"]).to_be_disabled()
    assert [u.rsplit("/", 1)[-1] for u in writes] == ["automatic"]
    assert all(_artifact(client, a)["assigned_tier"] is None for a in ids)
    assert [(j["op"], j["artifact"], j["tier"]) for j in client.get("/api/jobs").json()["jobs"]
            if j["state"] == "queued"] == [("copy", "used", "ssd")]


def test_an_engine_type_is_set_and_cleared_in_the_inspector(library: Library) -> None:
    page, client, _, _, _ = library
    assert _start(client, alias="eight").status_code == 201
    page.goto("http://testserver/#library")
    page.get_by_role("button", name="eight", exact=True).click()
    engines = page.get_by_role("list", name="Engine types for eight")
    row = engines.get_by_role("listitem").filter(has_text="llama-server")
    expect(row.get_by_text("compatible", exact=True)).to_be_visible()
    expect(engines.get_by_role("listitem").filter(has_text="splash")).to_contain_text("unknown")
    choice = row.get_by_role("combobox")
    choice.select_option("not")     # the state is the service's answer, not the choice
    expect(row.get_by_text("incompatible", exact=True)).to_be_visible()
    expect(choice).to_have_value("not")
    page.reload()
    page.get_by_role("button", name="eight", exact=True).click()
    expect(choice).to_have_value("not")
    choice.select_option("auto")
    expect(row.get_by_text("compatible", exact=True)).to_be_visible()
    expect(choice).to_have_value("auto")
    assert _artifact(client, "eight")["engine_support"][0]["state"] == "compatible"

    # Set by hand, a type nothing else names is one the Library can filter by.
    basalt = engines.get_by_role("listitem").filter(has_text="basalt")
    basalt.get_by_role("combobox").select_option("works")
    expect(basalt.get_by_text("compatible", exact=True)).to_be_visible()
    page.goto("http://testserver/#library?engine=basalt")
    expect(page.get_by_role("button", name="Remove filter engine basalt")).to_be_visible()
    expect(page.get_by_role("button", name="eight", exact=True)).to_be_visible()
    page.goto("http://testserver/#library?engine=omlx")
    expect(page.get_by_role("button", name="eight", exact=True)).to_have_count(0)


def test_statistics_show_an_old_transfer_that_ends_behind_newer_jobs(library: Library) -> None:
    page, client, _, _, _ = library
    old = _start(client, alias="eight").json()["job"]["id"]
    with new_session() as s:
        job = s.get_one(TransferJob, old)
        s.add_all(TransferJob(op="copy", artifact_id=job.artifact_id, tier_id=job.tier_id,
                              state=JobState.cancelled, rule="request", reason="newer",
                              finished=utcnow()) for _ in range(30))
        s.commit()
    page.goto("http://testserver/#transfers")
    page.get_by_text("Statistics", exact=True).click()
    expect(page.get_by_text("No transfer was done or failed in this period.")).to_be_visible()
    with new_session() as s:
        job = s.get_one(TransferJob, old)
        job.state, job.finished = JobState.done, utcnow()
        s.commit()
    assert old not in [j["id"] for j in client.get("/api/jobs?limit=30").json()["jobs"]]
    expect(page.get_by_role("row").filter(has_text="download")).to_be_visible(timeout=15000)


def test_old_jobs_that_wait_stay_on_the_page_and_in_the_badge(library: Library) -> None:
    page, client, _, _, _ = library
    old = _start(client, alias="eight").json()["job"]["id"]
    with new_session() as s:
        job = s.get_one(TransferJob, old)
        job.state, job.detail = JobState.failed, "the source went away"
        same = {"artifact_id": job.artifact_id, "tier_id": job.tier_id, "rule": "request"}
        s.add(TransferJob(op="copy", state=JobState.proposed, reason="asked long ago", **same))
        s.flush()
        s.add_all(TransferJob(op="remove", state=JobState.done, reason="newer",
                              finished=utcnow(), **same) for _ in range(31))
        s.commit()
    page.goto("http://testserver/#transfers")
    expect(page.get_by_label("1 need approval")).to_be_visible()
    expect(page.get_by_role("button", name="Completed 30")).to_be_visible()
    failed = page.get_by_role("listitem").filter(has_text="the source went away")
    expect(failed.get_by_role("button", name="Retry")).to_be_visible()
    asked = page.get_by_role("listitem").filter(has_text="asked long ago")
    expect(asked.get_by_role("button", name="Approve")).to_be_visible()


def test_library_model_type(library: Library) -> None:
    """A known type is a badge on the row; an unknown one is said in the inspector only."""
    page, client, _, _, _ = library
    for variant, alias in (("Q4", "four"), ("Q8", "eight")):
        assert _start(client, variant=variant, alias=alias).status_code == 201
    with new_session() as session:
        session.get_one(Artifact, _artifact(client, "four")["id"]).model_type = "embedding"
        session.commit()
    page.goto("http://testserver/#library")
    panel = page.get_by_role("complementary", name="Inspector")
    fact = panel.locator("dl.row-facts > div").filter(has_text="Model type").locator("dd")
    for alias, badges, said in (("four", ["Embedding"], "Embedding"), ("eight", [], "Unknown")):
        name = page.get_by_role("button", name=alias, exact=True)
        expect(page.get_by_role("row").filter(has=name).locator(".badge.type")).to_have_text(badges)
        name.click()
        expect(fact).to_have_text(said)


def test_library_author_and_dates(library: Library) -> None:
    """The repository author is a sortable column and in Model details, and Model details
    says when the model was added and last updated (issues 420 and 421)."""
    page, client, _, _, _ = library
    assert _start(client, alias="eight").status_code == 201
    page.goto("http://testserver/#library")
    owner = _artifact(client, "eight")["repo"].split("/")[0]
    header = page.get_by_role("columnheader", name="Author")
    header.get_by_role("button").click()
    expect(header).to_have_attribute("aria-sort", "ascending")
    expect(page.get_by_role("combobox", name="Sort models")).to_have_value("author")
    cell = page.locator("table.library-models tbody td:nth-child(2)")
    expect(cell).to_have_text([owner])

    page.get_by_role("button", name="eight", exact=True).click()
    facts = page.get_by_role("complementary", name="Inspector").locator(".row-facts > div")
    expect(facts.filter(has_text="Repository author").locator("dd")).to_have_text(owner)
    today = page.evaluate("new Date().toLocaleDateString()")
    for name in ("Added to library", "Last updated"):
        expect(facts.filter(has_text=name).locator("dd")).to_have_text(today)

    page.set_viewport_size({"width": 390, "height": 844})
    expect(header).to_be_hidden()
    expect(facts.filter(has_text="Repository author")).to_be_visible()


def test_a_codec_is_linked_after_the_warning_and_unlinked(library: Library) -> None:
    """Issue 471: the front door here has never said which roles it knows."""
    page, client, *_ = library
    with new_session() as session:
        for alias, kind, file in (("talker", "speech", "talker-q8_0.gguf"),
                                  ("codec", "speech", "qwen3-tts-tokenizer-12hz.gguf")):
            art = Artifact(alias=alias, repo=f"org/{alias}", format="gguf", revision="a" * 40,
                           model_type=kind, total_bytes=10)
            art.files.append(ArtifactFile(path=file, size=10, sha256="a" * 64))
            session.add(art)
        session.add(EngineStatus(engine="berth", type="berth", reachable=True, seen=utcnow()))
        session.commit()
    page.goto("http://testserver/#library")
    page.get_by_role("button", name="talker", exact=True).click()
    panel = page.get_by_role("complementary", name="Inspector")
    choice = panel.get_by_role("combobox", name="codec to link to talker")
    expect(panel.get_by_text("Before you link: the front door has not said")).to_be_visible()
    choice.select_option(label="codec")
    panel.get_by_role("button", name="Link codec anyway").click()
    expect(panel.get_by_text("Served with the codec codec")).to_be_visible()
    expect(panel.get_by_text("Not offered to the front door: talker is served")).to_be_visible()
    panel.get_by_role("button", name="Unlink codec").click()
    expect(choice).to_be_visible()
