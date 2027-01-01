"""Views (issue 268): folders of links that let oMLX find a build stored deeper than it looks.

oMLX's whole model list fails while it sees a view whose files are gone, so most of these
tests look at the views folder after every single file operation, and stop at each of them.

Each runs with real symbolic links, and with stand-ins for the few calls that touch a link
(`FAKE`), so that the logic is also tested where the system refuses to make one: a Windows
account without that right. There the real ones are skipped; anywhere else that is a failure.
No oMLX is contacted: that it lists and loads such a view needs a real one."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import posixpath
import threading
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from test_changing_files import Service
from test_host_agent import (  # noqa: F401  (world is a fixture)
    OmlxInventory,
    _add_agent,
    _assign,
    _auth,
    _copies,
    _host,
    _jobs,
    _markers,
    _tier_id,
    world,
)

from modelharbor.agent import engines as engine_io
from modelharbor.agent import executor, views
from modelharbor.agent.client import Unreachable
from modelharbor.agent.engines import adapters
from modelharbor.agent.local import Worker
from modelharbor.agent.scan import Found, FoundFile, list_tier, recognise
from modelharbor.agent.spec import OPS, VIEWS, VIEWS_HIDDEN, VIEWS_ROOT, JobSpec, Place
from modelharbor.agent.transfer import FileSpec, TransferError
from modelharbor.catalog import found as found_models
from modelharbor.catalog import serving
from modelharbor.catalog.models import Agent as AgentRow
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    FoundModel,
    MoveRequest,
    Tier,
    TierReadOnly,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session
from modelharbor.tiers import dispatch, moves
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import views as wanted_views
from modelharbor.tiers.engines import ModelReport, resolve_model
from modelharbor.tiers.moves import MoveError

BUILD = {"mlx-8bit/config.json": b"{}", "mlx-8bit/model.safetensors": b"w" * 64,
         "mlx-8bit/tokenizer.json": b"plain", "mlx-8bit/extra/vision.safetensors": b"v" * 8,
         "mlx-8bit/tokenizer-compat/tokenizer.json": b"compat"}
MTP = {"mlx-8bit-mtp/config.json": b"{}", "mlx-8bit-mtp/model.safetensors": b"d" * 16}
DEEP = "hf/org/m"
FAKE = b"a stand-in for a link to: "


# ------------------------------------------------------------------ links
def _can_link(tmp: Path) -> str | None:
    try:
        os.symlink("nothing", tmp / "probe")
    except OSError as e:
        if os.name != "nt":
            raise   # every other system CI runs on makes them
        return str(e)
    (tmp / "probe").unlink()
    return None


@pytest.fixture(params=["real", "fake"])
def links(request, tmp_path, monkeypatch):
    if request.param == "real":
        if why := _can_link(tmp_path):
            pytest.skip(f"this account cannot create a symbolic link here: {why}")
        return "real"

    def is_link(path: Path) -> bool:
        return path.is_file() and path.read_bytes()[:len(FAKE)] == FAKE

    def read_link(path: Path) -> str:
        return path.read_bytes()[len(FAKE):].decode()

    def is_whole(path: Path) -> bool:
        there = Path(os.path.normpath(path.parent / read_link(path)))
        return there.is_file() and not is_link(there)

    def make_link(target: str, path: Path) -> None:
        os.rename(_file(path.with_name("." + path.name), FAKE + target.encode()), path)

    for fn in (is_link, read_link, is_whole, make_link):
        monkeypatch.setattr(views, fn.__name__, fn)
    return "fake"


def test_a_link_is_written_with_the_separator_its_system_follows(monkeypatch, tmp_path):
    """Runs where no real link can be made, too: Windows follows only backslashes."""
    made = []
    monkeypatch.setattr(os, "symlink", lambda target, path: made.append(target))
    views.make_link("../../hf/org/m/config.json", tmp_path / "config.json")
    assert made == [os.path.join("..", "..", "hf", "org", "m", "config.json")]
    assert views._leads_to("v", "config.json", made[0]) == "hf/org/m/config.json"


def _file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _put(root: Path, files: dict[str, bytes], folder: str = DEEP) -> None:
    for path, data in files.items():
        _file(root / folder / path, data)


def _seen(root: Path) -> dict[str, dict[str, bytes]]:
    """What oMLX sees: each view with what its links lead to. Fails on one that is broken."""
    out: dict[str, dict[str, bytes]] = {}
    top = root / VIEWS_ROOT
    if not top.is_dir():
        return out
    for view in sorted(top.iterdir()):
        if view.name.startswith("."):
            continue
        shown = out.setdefault(view.name, {})
        for path, entry, link in views._entries(view):
            assert link, f"{path} is not a link"
            assert views.is_whole(entry), f"oMLX sees {view.name}/{path} lead to nothing"
            there = Path(os.path.normpath(entry.parent / views.read_link(entry)))
            assert (root / "hf") in there.parents
            shown[path] = there.read_bytes()
    return out


def _artifact(files: dict[str, bytes], alias: str = "m", **kw) -> Artifact:
    return Artifact(alias=alias, repo=kw.pop("repo", "org/m"), format=kw.pop("format", "mlx"),
                    revision=kw.pop("revision", "a" * 40),
                    total_bytes=sum(map(len, files.values())), files=[
        ArtifactFile(path=p, size=len(b), sha256=hashlib.sha256(b).hexdigest())
        for p, b in files.items()], **kw)


def _specs(files: dict[str, bytes], alias: str = "m") -> list[views.ViewSpec]:
    art = _artifact(files, alias)
    return [views.ViewSpec(name, art.library_folder, wanted_views.contents(art, build))
            for build, name in wanted_views.names(art).items()]


# ------------------------------------------------------------------ what a view is
def test_a_view_shows_one_build_with_its_compatible_tokenizer(tmp_path, links):
    """The files of `tokenizer-compat` take the place of those of the same name, the drafter
    has a view of its own, and each name says which build it is."""
    _put(tmp_path, BUILD | MTP | {"README.md": b"another build's"})
    main, mtp = _specs(BUILD | MTP)
    assert not (tmp_path / VIEWS_ROOT).exists()   # made only when a build needs one
    done = views.tend(tmp_path, [main, mtp], [])
    assert (done.made, done.problems) == ([main.name, mtp.name], {})
    assert _seen(tmp_path) == {
        main.name: {"config.json": b"{}", "model.safetensors": b"w" * 64,
                    "tokenizer.json": b"compat", "extra/vision.safetensors": b"v" * 8},
        mtp.name: {"config.json": b"{}", "model.safetensors": b"d" * 16}}
    assert main.name.startswith("m-mlx-8bit-") and mtp.name == main.name + "-mtp"
    assert not (tmp_path / VIEWS_HIDDEN).exists()


def test_a_view_that_is_right_is_left_alone(tmp_path, links):
    _put(tmp_path, BUILD)
    specs = _specs(BUILD)
    views.tend(tmp_path, specs, [])
    before = (tmp_path / VIEWS_ROOT / specs[0].name).stat().st_ino
    assert views.tend(tmp_path, specs, []).made == [specs[0].name]
    assert (tmp_path / VIEWS_ROOT / specs[0].name).stat().st_ino == before


def test_view_names_are_unique_and_outlive_an_update():
    def name(**kw):
        return wanted_views.names(_artifact(kw.pop("files", BUILD), **kw))

    other = {p.replace("mlx-8bit", "mlx 8bit"): b for p, b in BUILD.items()}
    all_names = [n for kw in ({}, {"alias": "b"}, {"repo": "other/m"}, {"files": other},
                              {"folder": "hf/org/m@aaaaaaaa"}) for n in name(**kw).values()]
    assert len(set(all_names)) == len(all_names) == 5
    assert name(revision="b" * 40) == name()
    assert name(files={"config.json": b"", "model.safetensors": b""}) == {}
    assert name(files={"Q4/m.gguf": b""}, format="gguf") == {}
    # Two builds, or a file beside the build: step 1's refusal stays.
    assert name(files=BUILD | {"mlx-4bit/config.json": b"{}"}) == {}
    assert name(files=BUILD | {"LICENSE": b""}) == {}


# ------------------------------------------------------------------ what it refuses
def _one(link: str = "config.json", path: str = "mlx-8bit/config.json", size: int = 2,
         name: str = "v", folder: str = DEEP) -> views.ViewSpec:
    files = [views.ViewFile("config.json", "mlx-8bit/config.json", 2)]
    if (link, path, size) != ("config.json", "mlx-8bit/config.json", 2):
        files.append(views.ViewFile(link, path, size))
    return views.ViewSpec(name, folder, tuple(files))


@pytest.mark.parametrize("spec", [
    _one(name=".."), _one(name="../v"), _one(name="a/b"), _one(name=".hidden"), _one(name=""),
    _one(name="a\\b"), _one(folder="hf/org/../../.."), _one(folder="/etc"), _one(folder="hf"),
    _one(folder="secret/m"), _one(folder=VIEWS_ROOT + "/x"),
    _one("../../out", "mlx-8bit/model.safetensors", 64),
    _one("/out", "mlx-8bit/model.safetensors", 64),
    _one("a.json", "../../../secret", 6), _one("a.json", "/etc/passwd", 1),
    _one("a.json", "mlx-8bit/../../../../secret", 6),
    _one("CONFIG.json", "mlx-8bit/model.safetensors", 64),       # one name on macOS
    _one("config.json/x", "mlx-8bit/model.safetensors", 64),     # a file and a folder
    _one("a.json", "mlx-8bit/model.safetensors", 63),            # not the size in the lock
    _one("a.json", "mlx-8bit/gone.json", 1), _one("a.json", "mlx-8bit/extra", 0),
    _one("\n.json", "mlx-8bit/model.safetensors", 64),
    views.ViewSpec("v", DEEP, (views.ViewFile("model.safetensors",
                                              "mlx-8bit/model.safetensors", 64),)),
], ids=str)
def test_a_name_that_could_lead_elsewhere_makes_no_view(tmp_path, links, spec):
    root = tmp_path / "tier"
    _put(root, BUILD)
    _file(tmp_path / "secret", b"secret")
    _file(root / "secret", b"secret")
    done = views.tend(root, [spec], [])
    assert done.made == [] and list(done.problems) == [spec.name]
    assert _seen(root) == {}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["secret", "tier"]
    assert sorted(p.name for p in root.iterdir()) == ["hf", "secret"]


def test_a_library_file_that_is_a_link_is_not_shown(tmp_path, links):
    """Its real file may be anywhere, and a view would hide that."""
    root = tmp_path / "tier"
    _put(root, BUILD)
    _file(tmp_path / "secret", b"w" * 64)
    (root / DEEP / "mlx-8bit/model.safetensors").unlink()
    views.make_link("../../../../../secret", root / DEEP / "mlx-8bit/model.safetensors")
    assert "not a regular file" in views.tend(root, _specs(BUILD), []).problems.popitem()[1]
    assert _seen(root) == {}


def test_a_library_folder_that_leads_out_of_the_tier_is_not_shown(tmp_path):
    if why := _can_link(tmp_path):
        pytest.skip(f"this account cannot create a symbolic link here: {why}")
    root = tmp_path / "tier"
    _put(tmp_path / "other", BUILD, "m")
    (root / "hf/org").mkdir(parents=True)
    os.symlink(tmp_path / "other/m", root / DEEP)
    assert "outside the model folder" in views.tend(root, _specs(BUILD), []).problems.popitem()[1]


@pytest.mark.parametrize("which", [VIEWS_ROOT, VIEWS_HIDDEN])
def test_nothing_is_done_through_a_link_in_place_of_a_views_folder(tmp_path, links, which):
    root = tmp_path / "tier"
    _put(root, BUILD)
    kept = _file(tmp_path / "elsewhere/new-1/file", b"mine")
    views.make_link("../elsewhere", root / which)
    done = views.tend(root, _specs(BUILD), [])
    assert done.made == [] and "not a folder of its own" in done.problems.popitem()[1]
    assert kept.read_bytes() == b"mine"
    if which == VIEWS_ROOT:   # nor does a job go on: a view may lead to its files
        with pytest.raises(TransferError):
            views.hide_for(root, [f"{DEEP}/mlx-8bit/config.json"])


def test_a_system_without_links_is_said_and_leaves_nothing(tmp_path, monkeypatch):
    def refuse(*_):
        e = OSError(1, "Operation not permitted")
        e.winerror = 1314
        raise e

    monkeypatch.setattr(views, "make_link", refuse)
    _put(tmp_path, BUILD)
    done = views.tend(tmp_path, _specs(BUILD), [])
    assert done.problems.popitem()[1] == \
        "this system did not let the agent make a symbolic link"
    assert not (tmp_path / VIEWS_HIDDEN).exists() and not (tmp_path / VIEWS_ROOT).exists()


# ------------------------------------------------------------------ cleaning up
def test_leftover_and_broken_views_go_and_their_files_stay(tmp_path, links):
    other = {p.replace("mlx-8bit", "mlx-4bit"): b for p, b in BUILD.items()}
    _put(tmp_path, BUILD | other)
    mine, gone = _specs(BUILD) + _specs(other, "b")
    views.tend(tmp_path, [mine, gone], [])
    # A run that stopped: one view half built, one half taken away.
    hidden = tmp_path / VIEWS_HIDDEN
    (hidden / "new-1/extra").mkdir(parents=True)
    views.make_link(f"../../{DEEP}/mlx-8bit/config.json", hidden / "new-1/config.json")
    (hidden / "away-2").mkdir()
    views.make_link("../../hf/nowhere", hidden / "away-2/config.json")
    (tmp_path / DEEP / "mlx-4bit/config.json").unlink()   # by hand
    assert views.hide_broken(tmp_path) is True
    assert list(_seen(tmp_path)) == [mine.name]
    assert views.hide_broken(tmp_path) is False
    assert views.tend(tmp_path, [mine], [gone.name]).made == [mine.name]
    assert not hidden.exists()
    assert {p for p in BUILD if not (tmp_path / DEEP / p).is_file()} == set()
    assert (tmp_path / DEEP / "mlx-4bit/model.safetensors").is_file()


def test_a_view_stays_while_it_is_kept_and_goes_when_it_is_not(tmp_path, links):
    _put(tmp_path, BUILD)
    spec, = _specs(BUILD)
    views.tend(tmp_path, [spec], [])
    views.tend(tmp_path, [], [spec.name])
    assert list(_seen(tmp_path)) == [spec.name]
    views.tend(tmp_path, [], [])
    assert _seen(tmp_path) == {} and (tmp_path / DEEP / "mlx-8bit/config.json").is_file()


def test_a_folder_of_files_is_nobodys_view(tmp_path, links):
    """Something the user put there: it is not deleted, and no view replaces it."""
    _put(tmp_path, BUILD)
    spec, = _specs(BUILD)
    mine = _file(tmp_path / VIEWS_ROOT / spec.name / "notes.txt", b"mine")
    done = views.tend(tmp_path, [spec], [])
    assert done.made == [] and "is not a view" in done.problems[spec.name]
    views.hide_for(tmp_path, [f"{DEEP}/{p}" for p in BUILD])
    assert mine.read_bytes() == b"mine"


def test_finder_litter_does_not_spoil_a_view(tmp_path, links):
    _put(tmp_path, BUILD)
    spec, = _specs(BUILD)
    views.tend(tmp_path, [spec], [])
    _file(tmp_path / VIEWS_ROOT / spec.name / ".DS_Store", b"x")
    assert views.source_of(tmp_path, f"{VIEWS_ROOT}/{spec.name}") == f"{DEEP}/mlx-8bit"
    assert views.tend(tmp_path, [spec], []).made == [spec.name]
    views.hide_for(tmp_path, [f"{DEEP}/mlx-8bit/config.json"])
    assert not (tmp_path / VIEWS_ROOT / spec.name).exists()
    assert not (tmp_path / VIEWS_HIDDEN).exists()


# ------------------------------------------------------------------ one job, step by step
class Killed(BaseException):
    """The process stops here."""


class Steps:
    """Looks at the views folder after every change to the file system, and stops the run
    after the `last` of them."""

    CALLS = ("rename", "replace", "unlink", "remove", "rmdir", "mkdir", "symlink")

    def __init__(self, monkeypatch, root: Path, last: int | None = None):
        self.root, self.last, self.n, self.states = root, last, 0, []
        self._busy = False
        for name in self.CALLS:
            monkeypatch.setattr(os, name, self._step(getattr(os, name)))

    def _step(self, real):
        def call(*args, **kw):
            out = real(*args, **kw)
            if not self._busy:
                self._busy = True
                try:
                    self.states.append(_seen(self.root))
                finally:
                    self._busy = False
                self.n += 1
                if self.n == self.last:
                    raise Killed
            return out
        return call


class Quiet:
    def progress(self, n): pass
    def status(self, text): pass
    def checkpoint(self): pass
    def confirm(self): return True


NEW = {"mlx-8bit/config.json": b"{ }", "mlx-8bit/model.safetensors": b"W" * 64,
       "mlx-8bit/tokenizer.json": b"plain"}   # one file changed, two gone


def _spec(op: str, files: dict[str, bytes], **kw) -> JobSpec:
    return JobSpec(job=1, claim="c", op=op, dest=Place("ssd", DEEP), files=[
        FileSpec(p, len(b), hashlib.sha256(b).hexdigest()) for p, b in files.items()], **kw)


def _job(kind: str, root: Path) -> JobSpec:
    if kind == "removal":
        return _spec("remove", BUILD)
    if kind == "trim":   # reaches the agent as a removal that lists only the extra files
        return _spec("remove", {"mlx-8bit/extra/vision.safetensors": b"v" * 8})
    gone = sorted(set(BUILD) - set(NEW))
    if kind == "import":
        for path, data in NEW.items():
            _file(root / "loose" / path, data)
        return _spec("import", NEW, source=Place("ssd", "loose"), delete_after=gone,
                     on_disk={p: p for p in NEW})
    _put(root.parent / "flash", NEW)
    return _spec("copy", NEW, source=Place("flash", DEEP), delete_after=gone,
                 staging=".modelharbor-staging/job1-c")


KINDS = ["removal", "update", "trim", "import"]


def _start(base: Path, kind: str) -> tuple[Path, JobSpec, dict]:
    root = base / "ssd"
    _put(root, BUILD)
    other = {p.replace("mlx-8bit", "mlx-4bit"): b for p, b in BUILD.items()}
    _put(root, other)
    keep, = _specs(other, "b")
    views.tend(root, [*_specs(BUILD), keep], [])
    return root, _job(kind, root), {keep.name: _seen(root)[keep.name]}


def _run(root: Path, spec: JobSpec):
    return executor.run(spec, {"ssd": root, "flash": root.parent / "flash"}, Quiet())


@pytest.mark.parametrize("kind", KINDS)
def test_a_view_goes_whole_before_any_file_it_leads_to(tmp_path, links, monkeypatch, kind):
    """Looked at after each step: the old view, then none, and the other build's all along."""
    root, spec, other = _start(tmp_path, kind)
    old = _seen(root)
    with monkeypatch.context() as m:
        steps = Steps(m, root)
        result = _run(root, spec)
    assert result.status == "done", result.reason
    assert [s for i, s in enumerate(steps.states) if not i or s != steps.states[i - 1]] == \
        [old, other]
    assert steps.n > 5


@pytest.mark.parametrize("kind", KINDS)
def test_a_run_stopped_at_any_step_leaves_no_broken_view(tmp_path, links, monkeypatch, kind):
    root, spec, _ = _start(tmp_path / "whole", kind)
    with monkeypatch.context() as m:
        steps = Steps(m, root)
        _run(root, spec)
    for last in range(1, steps.n + 1):
        root, spec, other = _start(tmp_path / str(last), kind)
        with monkeypatch.context() as m, pytest.raises(Killed):
            Steps(m, root, last)
            _run(root, spec)
        assert _seen(root).items() >= other.items()
        # The agent starts again. The service does not know the copy as verified any more.
        with monkeypatch.context() as m:
            Steps(m, root)
            views.hide_broken(root)
            views.tend(root, [], [s.name for s in _specs(BUILD)] + list(other))
        assert _seen(root).items() >= other.items()
        assert not (root / VIEWS_HIDDEN).exists()


@pytest.mark.parametrize("kind", KINDS)
def test_a_view_that_cannot_go_stops_the_job_before_any_file(tmp_path, links, monkeypatch, kind):
    root, spec, _ = _start(tmp_path, kind)
    before = _seen(root)
    real = os.rename

    def refuse(src, dst, **kw):
        if VIEWS_HIDDEN in str(dst):
            raise PermissionError(13, "refused")
        return real(src, dst, **kw)

    monkeypatch.setattr(os, "rename", refuse)
    result = _run(root, spec)
    assert (result.status, result.touched) == ("failed", False)
    assert "could not be taken away first" in result.reason
    assert _seen(root) == before


@pytest.mark.parametrize("kind", KINDS)
def test_no_view_goes_when_the_job_may_not_change_files(tmp_path, links, monkeypatch, kind):
    root, spec, _ = _start(tmp_path, kind)
    before = _seen(root)
    monkeypatch.setattr(Quiet, "confirm", lambda self: False)
    assert _run(root, spec).status == "lost"
    assert _seen(root) == before
    monkeypatch.setattr(Quiet, "confirm", lambda self: True)
    spec.guard_serving = True
    held = executor.run(spec, {"ssd": root, "flash": root.parent / "flash"}, Quiet(),
                        in_use=lambda _folder: True)
    assert held.status == "released" and _seen(root) == before


def test_making_a_view_stopped_at_any_step_shows_it_whole_or_not_at_all(
        tmp_path, links, monkeypatch):
    spec, = _specs(BUILD)
    root = tmp_path / "whole"
    _put(root, BUILD)
    with monkeypatch.context() as m:
        steps = Steps(m, root)
        views.tend(root, [spec], [])
    whole = _seen(root)[spec.name]
    assert steps.n > len(whole)
    for last in range(1, steps.n + 1):
        root = tmp_path / str(last)
        _put(root, BUILD)
        with monkeypatch.context() as m, pytest.raises(Killed):
            Steps(m, root, last)
            views.tend(root, [spec], [])
        assert _seen(root) in ({}, {spec.name: whole})
        assert views.tend(root, [spec], []).made == [spec.name]
        assert _seen(root) == {spec.name: whole} and not (root / VIEWS_HIDDEN).exists()


def test_a_view_does_not_appear_once_the_tier_is_no_longer_held(tmp_path, links):
    _put(tmp_path, BUILD)
    spec, = _specs(BUILD)
    claimed = {"views": [spec.to_dict()], "keep": [], "lease_s": 100.0}
    stop = threading.Event()
    late = views.run_pass(tmp_path, claimed, time.monotonic() - 81, stop)
    assert late.made == [] and _seen(tmp_path) == {}
    assert views.run_pass(tmp_path, claimed, time.monotonic(), stop).made == [spec.name]


@pytest.mark.parametrize("folder", [VIEWS_ROOT, VIEWS_ROOT.upper() + "/x", VIEWS_HIDDEN])
def test_no_job_works_in_the_views_folder(tmp_path, folder):
    kept = _file(tmp_path / "ssd" / folder / "mlx-8bit/config.json", b"{}")
    spec = _spec("remove", {"mlx-8bit/config.json": b"{}"})
    spec.dest = Place("ssd", folder)
    assert _run(tmp_path / "ssd", spec).status == "failed" and kept.is_file()


# ------------------------------------------------------------------ scans and engines
def test_a_scan_does_not_see_views(tmp_path, links):
    _put(tmp_path, BUILD)
    before = list_tier(tmp_path)
    spec, = _specs(BUILD)
    views.tend(tmp_path, [spec], [])
    assert list_tier(tmp_path) == before
    listed = [(f"{VIEWS_ROOT}/{spec.name}/{p}", 9) for p in ("config.json", "model.safetensors")]
    assert recognise(listed) == []   # nor from another listing


def test_the_service_drops_a_found_model_in_the_views_folder(world):  # noqa: F811
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        rows = [Found(p, "default", "folder", "mlx", None, files=[FoundFile("m.safetensors", 1)])
                for p in (f"{VIEWS_ROOT}/x", "real/x")]
        assert found_models.record(session, tier, rows)[0] == 1
        session.commit()
        assert [r.path for r in session.scalars(select(FoundModel))] == ["real/x"]


def _listed(root: Path, path: str, loaded: bool = True) -> dict:
    server = OmlxInventory()
    server.inventory = [{"id": "v", "loaded": loaded, "model_path": str(root / path)}]
    engine = engine_io.Engine.from_dict({"name": "mlx", "type": "omlx", "url": "http://x"})
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        return engine_io.ADAPTERS["omlx"](engine, {"ssd": root}, http)["models"][0]


def test_a_view_stands_for_the_build_it_shows(tmp_path, links):
    _put(tmp_path, BUILD | MTP)
    main, mtp = _specs(BUILD | MTP)
    views.tend(tmp_path, [main, mtp], [])
    engine_io._load_adapters()
    said = _listed(tmp_path, f"{VIEWS_ROOT}/{main.name}")
    assert (said["tier"], said["dir"], said["view"]) == ("ssd", f"{DEEP}/mlx-8bit", main.name)
    assert _listed(tmp_path, f"{VIEWS_ROOT}/{mtp.name}")["dir"] == f"{DEEP}/mlx-8bit-mtp"
    assert "view" not in _listed(tmp_path, f"{DEEP}/mlx-8bit")
    # And as Berth names it, for a model it did not load (issue 321).
    for path in (f"{VIEWS_ROOT}/{main.name}", f"{VIEWS_ROOT}/{mtp.name}", f"{DEEP}/mlx-8bit"):
        direct = _listed(tmp_path, path)
        found, = adapters._berth_others([{"model": "v", "path": str(tmp_path / path)}],
                                        {"ssd": tmp_path})
        assert found == {k: direct[k] for k in ("model", "tier", "dir", "file", "view")
                         if k in direct}


@pytest.mark.parametrize("spoil", ["gone", "broken", "file", "two builds", "outside", "nested"])
def test_a_view_that_does_not_say_what_it_shows_is_an_unknown_model(tmp_path, links, spoil):
    """Reported under its own path, where no copy is, so the in-use guard stays in force."""
    root = tmp_path / "tier"
    _put(root, BUILD)
    spec, = _specs(BUILD)
    views.tend(root, [spec], [])
    view = root / VIEWS_ROOT / spec.name
    if spoil == "gone":
        views.hide_for(root, [f"{DEEP}/mlx-8bit/config.json"])
    elif spoil == "broken":
        (root / DEEP / "mlx-8bit/config.json").unlink()
    elif spoil == "file":
        _file(view / "weights.bin", b"x")
    elif spoil == "two builds":
        _file(root / "hf/org/other/b/w.safetensors", b"x")
        views.make_link("../../hf/org/other/b/w.safetensors", view / "w.safetensors")
    elif spoil == "outside":
        _file(tmp_path / "w.safetensors", b"x")
        views.make_link("../../../w.safetensors", view / "w.safetensors")
    else:
        view = view / "extra"
    engine_io._load_adapters()
    path = view.relative_to(root).as_posix()
    said = _listed(root, path)
    assert (said["tier"], said["dir"], said.get("view")) == ("ssd", path, None)


# ------------------------------------------------------------------ with the service
@pytest.fixture
def host(world, links):  # noqa: F811
    """A host agent for ssd and flash, which has started."""
    client, settings, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.client = Service("http://testserver", token, http=client)
    agent.hello()
    agent.once()
    return client, agent, settings, roots


def _catalog(roots, on: tuple[str, ...], files=None, **kw) -> int:
    files = files or BUILD | MTP
    with new_session() as session:
        art = _artifact(files, **kw)
        session.add(art)
        for name in on:
            _put(roots[name], files, art.library_folder)
            session.add(Copy(artifact=art, path=art.library_folder, state=CopyState.verified,
                             tier=session.scalars(select(Tier).where(Tier.name == name)).one()))
        session.commit()
        return art.id


def _names(files=None, **kw) -> list[str]:
    return list(wanted_views.names(_artifact(files or BUILD | MTP, **kw)).values())


def _ask(agent, alias: str = "m", draft: str | None = None) -> tuple[int, dict]:
    return agent.client.serving_prepare({"alias": alias, "draft": draft, "request_id": "t"})


def _offer(agent) -> dict[str, dict]:
    r = agent.client._http.get("/api/agent/serving/inventory", headers=agent.client._headers)
    assert r.status_code == 200, r.text
    return {m["alias"]: m for m in r.json()["models"]}


def _kept(artifact: int, tier: str = "ssd") -> dict | None:
    with new_session() as session:
        row = session.scalars(select(Copy).join(Tier).where(
            Copy.artifact_id == artifact, Tier.name == tier)).first()
        return row.views if row else None


def _library(client, alias: str = "m") -> dict:
    return next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)


def test_a_build_is_offered_by_its_view_once_that_exists(host):
    client, agent, settings, roots = host
    art = _catalog(roots, ("flash",))
    for draft in (None, "m"):             # no view yet, but one can be made (issue 443)
        assert _ask(agent, draft=draft)[0] == 202
    listed = _offer(agent)["m"]
    assert listed["on_serving_tier"] is False and "files" not in listed
    assert [d["on_serving_tier"] for d in listed["drafts"]] == [False]
    with new_session() as session:        # what the front door asked for is queued
        jobq.reconcile(session, settings.policy.idle_days)
    assert _jobs(client)[-1][:3] == ("copy", "ssd", "queued") and _ask(agent)[0] == 202
    with new_session() as session:   # as the agent would, but without its pass afterwards
        seen = []
        agent.tend_views, real = lambda force=False: seen.append(_ask(agent)[0]), agent.tend_views
        assert agent.once() is True
        session.rollback()
    assert _copies(client) == {"flash": "verified", "ssd": "verified"}
    assert seen == [202, 202]              # verified, and still waiting for its view
    assert _offer(agent)["m"]["on_serving_tier"] is False
    assert _ask(agent, draft="m")[0] == 202
    agent.tend_views = real
    agent.tend_views()

    main, mtp = _names()
    assert list(_seen(roots["ssd"])) == [main, mtp]
    where = f"models/{VIEWS_ROOT}"
    status, body = _ask(agent, draft="m")
    assert (status, body["files"]) == (200, {"model": f"{where}/{main}", "draft": f"{where}/{mtp}"})
    listed = _offer(agent)["m"]
    assert listed["files"] == {"model": f"{where}/{main}"}
    assert listed["drafts"][0]["file"] == f"{where}/{mtp}"
    assert _kept(art)["ready"] == ["mlx-8bit", "mlx-8bit-mtp"]
    assert _kept(art, "flash") is None and not (roots["flash"] / VIEWS_ROOT).exists()


def test_a_linked_draft_is_offered_by_its_view(host):
    client, agent, _, roots = host
    model = _catalog(roots, ("ssd",), {"config.json": b"{}", "model.safetensors": b"x"})
    draft = _catalog(roots, ("ssd",), BUILD, alias="d", repo="org/d", format="safetensors")
    alone = _catalog(roots, ("ssd",), BUILD, alias="e", repo="org/e", format="safetensors")
    with new_session() as session:
        session.add(Dependency(artifact_id=model, requires_id=draft, kind=DependencyKind.draft))
        session.commit()
    assert _ask(agent, draft="d")[0] == 202
    assert _offer(agent)["m"]["drafts"][0]["on_serving_tier"] is False
    agent.once()
    name, = _names(BUILD, alias="d", repo="org/d")
    assert list(_seen(roots["ssd"])) == [name]   # not one for a model oMLX finds, or never gets
    assert _kept(model) is None and _kept(alone) is None
    assert _ask(agent, draft="d")[1]["files"] == {
        "model": "models/hf/org/m", "draft": f"models/{VIEWS_ROOT}/{name}"}
    assert _offer(agent)["m"]["drafts"][0]["file"] == f"models/{VIEWS_ROOT}/{name}"


def _to_flash(client, settings) -> None:
    r = client.post("/api/moves", json={"artifact": "m", "tier": "flash"})
    assert r.status_code == 201, r.text
    with new_session() as session:
        jobq.reconcile(session, settings.policy.idle_days)
    assert _jobs(client)[-1][:3] == ("remove", "ssd", "queued")


def _deletions(monkeypatch, look) -> None:
    remove = executor.remove_files

    def deleting(directory, files, stop_at, removed=lambda path: None, **kw):
        look()
        return remove(directory, files, stop_at, lambda p: (removed(p), look()), **kw)

    monkeypatch.setattr(executor, "remove_files", deleting)


def test_a_removal_takes_the_view_first_and_offers_no_path(host, monkeypatch):
    client, agent, settings, roots = host
    _catalog(roots, ("ssd", "flash"))
    agent.once()
    _to_flash(client, settings)
    assert _ask(agent)[0] == 200           # queued: nothing is touched yet
    seen = []
    _deletions(monkeypatch, lambda: seen.append((_seen(roots["ssd"]), _ask(agent)[0])))
    assert agent.once() is True
    assert seen and all(s == ({}, 202) for s in seen)
    assert _copies(client) == {"flash": "verified"}
    listed = _offer(agent)["m"]            # to be asked for again, as any model
    assert listed["on_serving_tier"] is False and "files" not in listed


def test_a_build_stays_listed_while_its_update_has_no_copy_yet(host):
    """oMLX reaches the build only by its view. That of the older revision is still there, and
    the newer one gets its own once its files are (issue 368)."""
    _, agent, _, roots = host
    old = _catalog(roots, ("ssd",), BUILD)
    agent.once()
    assert _offer(agent)["m"]["on_serving_tier"] is True
    new = _catalog(roots, (), NEW, alias="new", revision="b" * 40)
    with new_session() as session:
        session.get(Artifact, old).superseded_by_id = new
        session.flush()
        session.get(Artifact, new).alias = "m"
        session.commit()
    model = _offer(agent)["m"]
    assert (model["revision"], model["on_serving_tier"]) == ("m@" + "b" * 40, False)
    assert "files" not in model


def test_an_update_takes_the_view_and_makes_it_again_under_its_name(host, monkeypatch):
    client, agent, settings, roots = host
    old = _catalog(roots, ("ssd",), BUILD)
    agent.once()
    name, = _names(BUILD)
    assert _ask(agent)[1]["files"] == {"model": f"models/{VIEWS_ROOT}/{name}"}
    new = _catalog(roots, ("flash",), NEW, alias="new", revision="b" * 40)
    with new_session() as session:
        session.get(Artifact, old).superseded_by_id = new
        session.flush()
        session.get(Artifact, new).alias = "m"
        session.commit()
    before = _seen(roots["ssd"])
    agent.tend_views(force=True)      # the older revision may be loaded: its view stays
    assert _seen(roots["ssd"]) == before and list(before) == [name]
    _assign(client, new, "ssd")
    seen = []
    _deletions(monkeypatch, lambda: seen.append((_seen(roots["ssd"]), _ask(agent)[0])))
    tend = agent.tend_views
    agent.tend_views = lambda force=False: (seen.append((_seen(roots["ssd"]), _ask(agent)[0]))
                                            if force else None)
    assert agent.once() is True, _jobs(client)
    assert _jobs(client)[-1][:3] == ("copy", "ssd", "done")
    # Not refused meanwhile, nor while the new files wait for their view.
    assert len(seen) >= 3 and all(s == ({}, 202) for s in seen)
    tend(force=True)
    assert _seen(roots["ssd"]) == {name: {
        "config.json": b"{ }", "model.safetensors": b"W" * 64, "tokenizer.json": b"plain"}}
    status, body = _ask(agent)
    assert (status, body["files"]) == (200, {"model": f"models/{VIEWS_ROOT}/{name}"})
    assert body["revisions"] == {"model": "m@" + "b" * 40}


def test_an_agent_killed_in_a_removal_offers_no_view_until_it_is_back(host, monkeypatch):
    """After the view went, before the first file: nothing is lost, and the restarted agent
    makes it again when the removal is no longer wanted."""
    client, agent, settings, roots = host
    art = _catalog(roots, ("ssd", "flash"))
    agent.once()
    _to_flash(client, settings)

    def killed(*_a, **_k):
        raise Killed

    monkeypatch.setattr(executor, "remove_files", killed)
    with pytest.raises(Killed):
        agent.once()
    monkeypatch.undo()
    assert _seen_after(monkeypatch, roots) == {}
    assert _ask(agent)[0] == 202 and _kept(art)["ready"] == []


def _seen_after(monkeypatch, roots) -> list[str]:
    top = roots["ssd"] / VIEWS_ROOT
    return {p.name: 1 for p in top.iterdir()} if top.is_dir() else {}


def test_a_service_lost_before_the_first_file_leaves_the_view(host):
    client, agent, settings, roots = host
    art = _catalog(roots, ("ssd", "flash"))
    agent.once()
    _to_flash(client, settings)
    before = _seen(roots["ssd"])
    in_use = agent._in_use

    def cut(folder):
        out = in_use(folder)
        agent.client.down, agent.lease_s = True, 0.0
        agent._answered -= 60
        return out

    agent._in_use = cut
    with pytest.raises(Unreachable):   # the job stopped, then the next call
        agent.once()
        agent.client.claim_scan()
    assert _seen(roots["ssd"]) == before
    assert _ask_up(agent)[0] == 202       # told to go ahead: not known to be there now
    agent.client.down = False
    agent.hello()
    with new_session() as session:   # the user keeps it after all
        for job in session.scalars(select(TransferJob)):
            job.state = "cancelled"
        session.commit()
    _assign(client, art, "ssd")
    agent._in_use = in_use
    agent.once()
    assert _ask(agent)[0] == 200


def _ask_up(agent):
    agent.client.down = False
    return _ask(agent)


def test_views_broken_by_hand_go_and_come_back_with_their_files(host):
    client, agent, _, roots = host
    _catalog(roots, ("ssd",), BUILD)
    agent.once()
    file = roots["ssd"] / DEEP / "mlx-8bit/config.json"
    file.unlink()
    agent.once()
    why = "no view of it could be made: mlx-8bit/config.json cannot be read"
    status, body = _ask(agent)
    assert _seen(roots["ssd"]) == {} and status == 409 and why in body["reason"]
    # The Library speaks of the front door only where an agent lists one.
    agent.client.engines([{"name": "berth", "type": "berth", "reachable": False, "models": []}],
                         15)
    assert why in _library(client)["not_offered"]
    file.write_bytes(b"{}")
    agent.tend_views(force=True)
    assert _ask(agent)[0] == 200 and _library(client)["not_offered"] is None


# ------------------------------------------------------------------ offered before the copy
TOO_DEEP = "oMLX looks for models at most 2 folders below hf"


def _refused(agent, alias: str = "m", draft: str | None = None) -> str:
    status, body = _ask(agent, alias, draft)
    assert (status, body["state"]) == (409, "refused"), body
    return body["reason"]


def _edit(name: str, **values) -> None:
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == name)).one()
        for key, value in values.items():
            setattr(tier, key, value)
        session.commit()


def test_a_linked_draft_with_only_a_colder_copy_is_brought_with_its_view(host):
    client, agent, settings, roots = host
    model = _catalog(roots, ("ssd",), {"config.json": b"{}", "model.safetensors": b"x"})
    draft = _catalog(roots, ("flash",), BUILD, alias="d", repo="org/d", format="safetensors")
    with new_session() as session:
        session.add(Dependency(artifact_id=model, requires_id=draft, kind=DependencyKind.draft))
        session.commit()
    listed, = _offer(agent)["m"]["drafts"]
    assert (listed["alias"], listed["on_serving_tier"]) == ("d", False) and "file" not in listed
    assert _ask(agent, draft="d")[0] == 202
    with new_session() as session:
        jobq.reconcile(session, settings.policy.idle_days)
    seen, tend = [], agent.tend_views
    agent.tend_views = lambda force=False: seen.append(_ask(agent, draft="d")[0])
    assert agent.once() is True
    assert _copies(client, "d")["ssd"] == "verified" and seen and set(seen) == {202}
    tend(force=True)
    name, = _names(BUILD, alias="d", repo="org/d")
    assert _ask(agent, draft="d")[1]["files"] == {
        "model": "models/hf/org/m", "draft": f"models/{VIEWS_ROOT}/{name}"}


@pytest.mark.parametrize("on", [("flash",), ("ssd", "flash")])
@pytest.mark.parametrize("how", ["older", "read-only", "read-only here", "dry run",
                                 "write refused", "protocol", "revoked", "nobody"])
def test_a_build_nobody_can_make_a_view_of_is_refused_at_once(world, on, how):  # noqa: F811
    """With a copy on the serving tier too: a `202` for it would never end."""
    client, settings, roots = world
    agent_id, token = _add_agent(client)
    _markers(client, token, roots)
    art = _catalog(roots, on)
    agent = _host(client, token, roots, execute=how != "dry run",
                  read_only=("ssd",) if how == "read-only" else ())
    if how == "older":
        hello = agent.client.hello
        agent.client.hello = lambda body: hello(body | {"ops": [o for o in OPS if o != VIEWS]})
    agent.hello()
    with new_session() as session:
        host, tier = session.get(AgentRow, agent_id), session.scalars(
            select(Tier).where(Tier.name == "ssd")).one()
        if how == "read-only here":
            session.add(TierReadOnly(tier_id=tier.id, agent_id=agent_id))
        elif how == "write refused":
            ssd = host.tiers["ssd"] | {"write": False, "write_why": "Permission denied"}
            host.tiers = host.tiers | {"ssd": ssd}
        elif how == "nobody":
            tier.agent_id = None
        session.commit()
        if how in ("protocol", "revoked"):   # refused before it can ask anything
            host.protocol = 4 if how == "protocol" else host.protocol
            host.revoked = how == "revoked"
            with pytest.raises(MoveError, match=TOO_DEEP):
                serving.describe(session.get(Artifact, art), tier, settings)
            return
    assert _offer(agent) == {}
    for draft in (None, "m"):
        assert TOO_DEEP in _refused(agent, draft=draft)
    with new_session() as session:   # nothing is copied for it
        assert session.scalars(select(MoveRequest)).all() == []


@pytest.mark.parametrize("on", [("flash",), ("ssd", "flash")])
def test_an_agent_that_is_only_away_is_waited_for(host, on):
    client, agent, settings, roots = host
    art = _catalog(roots, on)
    with new_session() as session:
        row = session.scalars(select(AgentRow)).one()
        row.active, row.last_ping = False, utcnow() - dt.timedelta(days=1)
        assert not dispatch.connected(row, settings)
        # It asks the service here, which would count as contact: look at the rule itself.
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        model = serving.describe(session.get(Artifact, art), tier, settings)
        assert serving.awaiting_view(tier, model.required, settings) == (
            {art} if "ssd" in on else set())


def test_the_local_agent_must_be_able_to_write_there(world):  # noqa: F811
    client, settings, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    _catalog(roots, ("flash",))
    _edit("ssd", agent_id=None, local_agent=True, local_root=None)
    settings.local_roots = {}
    assert TOO_DEEP in _refused(agent)                         # no root on this machine
    settings.local_roots = {"ssd": str(roots["ssd"].parent)}
    assert _offer(agent)["m"]["on_serving_tier"] is False
    _edit("ssd", local_access={"read": True, "write": False, "write_why": "Permission denied"})
    assert TOO_DEEP in _refused(agent)
    _edit("ssd", local_access=None, local_read_only=True)
    assert TOO_DEEP in _refused(agent) and _offer(agent) == {}


def test_a_serving_copy_recorded_outside_the_tier_is_refused(host):
    _, agent, _, roots = host
    art = _catalog(roots, ("ssd", "flash"))
    with new_session() as session:
        session.scalars(select(Copy).join(Tier).where(
            Copy.artifact_id == art, Tier.name == "ssd")).one().path_mismatch = True
        session.commit()
    agent.once()
    assert _kept(art) is None            # the pass does not look at it
    assert TOO_DEEP in _refused(agent) and _offer(agent) == {}


def test_a_view_that_failed_is_refused_while_its_copy_is_there(host, monkeypatch):
    client, agent, settings, roots = host
    _catalog(roots, ("flash",))
    monkeypatch.setattr(views, "make_link", lambda *_: (_ for _ in ()).throw(
        OSError(1, "Operation not permitted")))
    assert _ask(agent)[0] == 202
    with new_session() as session:
        jobq.reconcile(session, settings.policy.idle_days)
    assert agent.once() is True and _copies(client)["ssd"] == "verified"
    assert "no view of it could be made: " in _refused(agent) and _offer(agent) == {}
    _to_flash(client, settings)
    assert agent.once() is True and _copies(client) == {"flash": "verified"}
    assert _offer(agent)["m"]["on_serving_tier"] is False   # the reason went with the copy
    assert _ask(agent)[0] == 202


def test_a_drafter_without_its_view_is_withheld_and_the_model_is_not(host):
    _, agent, _, roots = host
    _catalog(roots, ("ssd",))
    main, mtp = _names()
    claimed = agent.client.claim_views(True)
    agent.client.report_views(claimed["claim"], [main], {mtp: "it broke"})
    assert _ask(agent)[0] == 200 and _offer(agent)["m"]["drafts"] == []
    assert "no view of it could be made: it broke" in _refused(agent, draft="m")


def test_an_update_that_can_have_no_view_is_refused(host):
    """The older revision had one. That says nothing of files a view cannot show."""
    _, agent, _, roots = host
    old = _catalog(roots, ("ssd",), BUILD)
    agent.once()
    new = _catalog(roots, ("flash",), NEW | {"LICENSE": b""}, alias="new", revision="b" * 40)
    with new_session() as session:
        session.get(Artifact, old).superseded_by_id = new
        session.flush()
        session.get(Artifact, new).alias = "m"
        session.commit()
    assert TOO_DEEP in _refused(agent) and _offer(agent) == {}


def test_a_part_that_never_gets_a_view_is_not_waited_for(host):
    """Views are made for MLX models and their drafts, not for what else a model needs."""
    _, agent, _, roots = host
    model = _catalog(roots, ("ssd",), {"config.json": b"{}", "model.safetensors": b"x"})
    needs = _catalog(roots, ("ssd",), BUILD, alias="t", repo="org/t", format="safetensors")
    with new_session() as session:
        session.add(Dependency(artifact_id=model, requires_id=needs,
                               kind=DependencyKind.tokenizer))
        session.commit()
    agent.once()
    assert _kept(needs) is None and TOO_DEEP in _refused(agent)


@pytest.mark.parametrize("begun", [False, True])
def test_a_copy_that_ends_while_prepare_answers_is_a_wait(host, monkeypatch, begun):
    """Its view comes next: after the first look at the views, before the answer."""
    _, agent, _, roots = host
    art = _catalog(roots, ("flash",))
    _put(roots["ssd"], BUILD | MTP)
    if begun:   # prepare has then read the copy's record before it changes
        with new_session() as session:
            session.add(Copy(artifact_id=art, path=DEEP, state=CopyState.transferring,
                             tier=session.scalars(select(Tier).where(Tier.name == "ssd")).one()))
            session.commit()
    real, phases = moves.status, []

    def ended(session, req, *args):
        with new_session() as other:
            tier = other.scalars(select(Tier).where(Tier.name == "ssd")).one()
            row = other.scalars(select(Copy).where(
                Copy.artifact_id == art, Copy.tier_id == tier.id)).first()
            if row is None:
                row = Copy(artifact_id=art, tier=tier, path=DEEP)
                other.add(row)
            row.state = CopyState.verified
            other.get(MoveRequest, req.id).state = "done"
            other.commit()
        session.refresh(req)
        phases.append((out := real(session, req, *args)).phase)
        return out

    monkeypatch.setattr(moves, "status", ended)
    assert _ask(agent)[0] == 202 and phases == ["done"]
    assert _ask(agent)[0] == 202 and phases == ["done"]   # and now from the start
    agent.tend_views(force=True)
    assert _ask(agent)[0] == 200


# ------------------------------------------------------------------ who makes them, and when
def test_an_older_agent_keeps_step_one_and_changes_no_build_that_has_a_view(host):
    client, agent, settings, roots = host
    _catalog(roots, ("ssd", "flash"))
    agent.once()
    assert _ask(agent)[0] == 200
    older = [op for op in OPS if op != VIEWS]
    hello = agent.client.hello
    agent.client.hello = lambda body: hello(body | {"ops": older})
    agent.hello()
    assert agent.client.claim_views(True) is None
    _to_flash(client, settings)
    assert agent.client.claim([]) is None
    waits = client.get("/api/jobs").json()["jobs"][0]["waits_for"]
    assert "does not know the view of m on ssd" in waits and "upgrade it" in waits
    assert list(_seen(roots["ssd"])) == _names()
    agent.client.hello = hello
    agent.hello()
    assert agent.once() is True
    assert _copies(client) == {"flash": "verified"}


def test_an_older_agent_changes_no_build_with_a_view_in_another_recorded_folder(host):
    """A removal works in the folder the copy is recorded in, not in the library folder a new
    copy would get."""
    client, agent, settings, roots = host
    art, old = _catalog(roots, ("ssd", "flash")), "hf/org/m-before"
    os.rename(roots["ssd"] / "hf/org/m", roots["ssd"] / old)
    with new_session() as session:
        session.scalars(select(Copy).join(Tier).where(
            Copy.artifact_id == art, Tier.name == "ssd")).one().path = old
        session.commit()
    agent.once()
    assert list(_seen(roots["ssd"])) and _kept(art)["ready"]
    hello = agent.client.hello
    agent.client.hello = lambda body: hello(body | {"ops": [o for o in OPS if o != VIEWS]})
    agent.hello()
    _to_flash(client, settings)
    assert agent.client.claim([]) is None
    assert "does not know the view of m on ssd" in (
        client.get("/api/jobs").json()["jobs"][0]["waits_for"])
    agent.client.hello = hello
    agent.hello()
    assert agent.once() is True
    assert _copies(client) == {"flash": "verified"} and _seen(roots["ssd"]) == {}


def test_an_agent_that_never_made_a_view_serves_as_before(host):
    client, agent, settings, roots = host
    hello = agent.client.hello
    agent.client.hello = lambda body: hello(body | {"ops": [o for o in OPS if o != VIEWS]})
    agent.hello()
    art = _catalog(roots, ("ssd", "flash"))
    agent.once()
    assert _seen(roots["ssd"]) == {} and _kept(art) is None and _offer(agent) == {}
    assert _ask(agent) == (409, {"state": "refused", "reason": (
        "m cannot be served: its model files are in hf/org/m/mlx-8bit, and oMLX looks for "
        "models at most 2 folders below hf")})
    _to_flash(client, settings)
    assert agent.once() is True and _copies(client) == {"flash": "verified"}


def test_an_older_service_is_asked_once(host, monkeypatch):
    from modelharbor.agent.client import Refused

    _, agent, _, _ = host
    asked = []

    def none(force):
        asked.append(force)
        raise Refused(404, "Not Found")

    monkeypatch.setattr(agent.client, "claim_views", none)
    agent.hello()
    agent.once()
    agent.once()
    assert asked == [True]


def test_a_dry_run_and_a_read_only_agent_make_no_view(world, links):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    _catalog(roots, ("ssd",))
    for kw in ({"execute": False}, {"read_only": ("ssd",)}):
        agent = _host(client, token, roots, **kw)
        agent.hello()
        agent.once()
        assert not (roots["ssd"] / VIEWS_ROOT).exists()


def test_no_job_starts_while_views_are_made_and_no_pass_while_one_runs(host):
    client, agent, settings, roots = host
    art = _catalog(roots, ("ssd", "flash"))
    claimed = agent.client.claim_views(True)
    assert claimed["tier"] == "ssd" and [v["name"] for v in claimed["views"]] == _names()
    assert agent.client.claim_views(True) is None        # held already
    _to_flash(client, settings)
    assert agent.client.claim([]) is None                # the removal waits
    agent.client.report_views(claimed["claim"], [], {})
    job = agent.client.claim([])
    assert job["spec"]["op"] == "remove"
    assert agent.client.claim_views(True) is None        # and now the pass does
    assert _kept(art)["ready"] == []


def test_a_report_after_the_tier_was_let_go_is_not_kept(host):
    from modelharbor.agent.client import Refused

    _, agent, _, roots = host
    art = _catalog(roots, ("ssd",))
    claimed = agent.client.claim_views(True)
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        tier.views_until = utcnow() - dt.timedelta(seconds=1)
        session.commit()
        assert wanted_views.held(session) == set()
    for claim in (claimed["claim"], "", "other"):
        with pytest.raises(Refused, match="409"):
            agent.client.report_views(claim, _names(), {})
    assert _kept(art)["ready"] == [] and _ask(agent)[0] == 202   # the next pass looks again


def test_the_local_agent_follows_the_same_rules(world, links, monkeypatch):  # noqa: F811
    client, settings, roots = world
    for name in roots:
        r = client.patch(f"/api/tiers/{_tier_id(client, name)}", json={"local_agent": True})
        assert r.status_code == 200, r.text
    settings.local_roots = {n: str(p.parent) for n, p in roots.items()}
    art = _catalog(roots, ("flash",))
    _assign(client, art, "ssd")
    worker = Worker(settings)
    worker.tick()
    assert _copies(client)["ssd"] == "verified"
    assert list(_seen(roots["ssd"])) == _names()
    assert _kept(art)["ready"] == ["mlx-8bit", "mlx-8bit-mtp"]
    seen = []
    _deletions(monkeypatch, lambda: seen.append((_seen(roots["ssd"]), _kept(art)["ready"])))
    _assign(client, art, "flash")
    worker.tick()
    assert seen and all(s == ({}, []) for s in seen)
    assert _copies(client) == {"flash": "verified"}
    # Cleaned when the service starts, with nothing left to do.
    hidden = roots["ssd"] / VIEWS_HIDDEN / "away-1"
    hidden.mkdir(parents=True)
    Worker(settings).tick()
    assert not hidden.parent.exists()


# ------------------------------------------------------------------ the in-use guard
def _report(agent, roots, name: str) -> dict:
    engine_io._load_adapters()
    return {"name": "mlx", "type": "omlx", "url": "http://x",
            "models": [_listed(roots["ssd"], f"{VIEWS_ROOT}/{name}")]}


def _with_omlx(agent) -> None:
    agent.cfg.engines = [{"name": "mlx", "type": "omlx", "url": "http://x"}]
    agent.hello()


def test_a_loaded_view_guards_its_artifact_and_one_that_is_gone_guards_all(host, monkeypatch):
    from modelharbor.agent import runner

    client, agent, settings, roots = host
    art = _catalog(roots, ("ssd", "flash"))
    _with_omlx(agent)
    agent.once()
    main = _names()[0]
    loaded = _report(agent, roots, main)
    agent.client.engines([loaded], 15)
    in_use = client.get("/api/engines").json()["hosts"][0]["engines"][0]["models"][0]
    assert (in_use["artifact_id"], in_use["loaded"]) == (art, True)

    # The view was loaded after the claim: only the fresh read sees it.
    agent.client.engines([loaded | {"models": []}], 15)
    _to_flash(client, settings)
    before = _seen(roots["ssd"])
    for report in (loaded, loaded | {"models": [
            {"model": "v", "tier": "ssd", "dir": f"{VIEWS_ROOT}/{main}", "loaded": True}]}):
        monkeypatch.setattr(runner.engine_io, "read_all", lambda *_a, _r=report, **_k: [_r])
        with new_session() as session:
            for job in session.scalars(select(TransferJob)):
                job.not_before = None
            session.commit()
        agent.once()
        assert _jobs(client)[-1][:3] == ("remove", "ssd", "queued")
        assert _seen(roots["ssd"]) == before
    assert "unknown loaded model" in client.get("/api/jobs").json()["jobs"][0]["detail"]


def test_two_aliases_of_one_build_are_told_apart_by_the_view(host):
    _, agent, _, roots = host
    first = _catalog(roots, ("ssd",), BUILD)
    second = _catalog(roots, ("ssd",), BUILD, alias="n")
    agent.once()
    assert len(_seen(roots["ssd"])) == 2
    for art, alias in ((first, "m"), (second, "n")):
        name, = _names(BUILD, alias=alias)
        said = _report(agent, roots, name)["models"][0]
        fields = {k: v for k, v in said.items() if k in ModelReport.__dataclass_fields__}
        with new_session() as session:
            assert resolve_model(session, ModelReport(**fields))[0].id == art
            assert resolve_model(session, ModelReport(**fields | {"view": None}))[0] is None


# ------------------------------------------------------------------ oMLX without the folder
def test_the_engines_page_names_the_folder_omlx_was_not_given(host):
    client, agent, _, roots = host
    _with_omlx(agent)
    art = _catalog(roots, ("flash",))
    _assign(client, art, "ssd")
    agent.once()

    def page() -> dict:
        return client.get("/api/engines").json()["hosts"][0]["engines"][0]

    server = OmlxInventory()
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        agent.poll_engines(http)          # refreshed once the view is there
        assert server.reloads == ["POST"] and page()["pending_refresh"] is None
        assert page()["unlisted_views"] == {
            "folder": str(roots["ssd"] / VIEWS_ROOT), "aliases": ["m"]}
        server.inventory = [{"id": "v", "loaded": False,
                             "model_path": str(roots["ssd"] / VIEWS_ROOT / _names()[0])}]
        agent.poll_engines(http)
        agent.poll_engines(http)
        assert page()["unlisted_views"] is None and page()["undiscovered"] == []


def test_a_target_is_the_text_a_link_needs_in_either_folder():
    file = views.ViewFile("a/b.json", "mlx-8bit/a/b.json", 1)
    text = views._target(DEEP, file)
    for top in (VIEWS_ROOT, VIEWS_HIDDEN):
        assert posixpath.normpath(posixpath.join(top, "v", "a", text)) == \
            f"{DEEP}/mlx-8bit/a/b.json"
    assert views._leads_to("v", "a/b.json", text) == f"{DEEP}/mlx-8bit/a/b.json"
