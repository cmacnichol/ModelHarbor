"""Files the front door must not load because a job is about to change them (issue 276).

Gap 2: while a claimed job removes or replaces a serving-tier copy, prepare does not say
`ready` for it and inventory does not list its path. Gap 1: a change the front door has not
heard of, with the service or the agent gone after the first changed file. The front door is
asked to release the alias first, and then no longer uses the paths it kept.

`FrontDoor` stands in for Berth by its hook contract: it keeps the last inventory it could
use, asks prepare for each load, and falls back to the inventory's paths only when prepare
gives no answer and nothing put them in doubt. It answers state and release on a listener of
its own, which only the tests that list it as an engine use. The service, the agent, its
listener and the files are real, on temporary data.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from test_host_agent import (  # noqa: F401  (world is a fixture)
    FILES,
    _add_agent,
    _artifact,
    _assign,
    _auth,
    _copies,
    _host,
    _jobs,
    _markers,
    _tier_id,
    _updated,
    world,
)

from modelharbor.agent import executor, transfer
from modelharbor.agent.client import ServiceClient, Unreachable
from modelharbor.agent.listener import ReadyListener
from modelharbor.agent.local import Worker
from modelharbor.agent.spec import JobResult
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    EngineState,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session
from modelharbor.tiers import dispatch
from modelharbor.tiers import jobs as jobq

TOKEN = "test-hook"
R1, R2 = "m@" + "a" * 40, "m@" + "b" * 40


class FrontDoor:
    """Berth's side of the hook contract, as far as files go."""

    def __init__(self, base: str):
        self.base, self.inventory = base, {}
        self.doubted: set[str] = set()   # aliases whose kept paths it must not use
        self.loaded: list[tuple[str, str]] = []   # (alias, revision), as state lists them
        self.asked = 0
        self.released: list[str] = []    # each alias a release named, whatever the answer
        self.answers: dict[str, tuple[int, object] | None] = {}   # None: no answer
        self.after_release = lambda alias: None
        door = self

        class Hooks(BaseHTTPRequestHandler):
            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _allowed(self):
                return self.headers.get("Authorization") == f"Bearer {TOKEN}"

            def do_GET(self):  # noqa: N802
                if not self._allowed() or self.path != "/v1/state":
                    return self._send(401, {})
                self._send(*door.state())

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if not self._allowed() or self.path != "/v1/release":
                    return self._send(401, {})
                alias = body["alias"]
                door.released.append(alias)
                answer = door.release(alias)
                if answer is None:
                    return self.connection.close()
                if answer == (200, {"state": "released"}):
                    door.doubted.add(alias)
                    door.after_release(alias)
                self._send(*answer)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Hooks)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def state(self) -> tuple[int, dict]:
        """The answer to `GET /v1/state`."""
        return 200, {"workloads": [], "loading": [], "loaded": [
            {"id": f"l{n}", "names": [a], "alias": a, "revision": r, "engine": "omlx",
             "in_flight": 0, "queued": 0, "last_request_at": None, "dependencies": []}
            for n, (a, r) in enumerate(self.loaded)]}

    def release(self, alias: str) -> tuple[int, object] | None:
        """The answer to `POST /v1/release`; None drops the connection."""
        return self.answers.get(alias, (200, {"state": "released"}))

    @property
    def engine(self) -> dict:
        """Its entry in the agent's list of engines."""
        return {"name": "berth", "type": "berth", "key_env": "BERTH_TEST_TOKEN",
                "url": f"http://127.0.0.1:{self.server.server_port}"}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _ask(self, method: str, path: str, **kw) -> httpx.Response:
        return httpx.request(method, self.base + path, trust_env=False, timeout=30,
                             headers=_auth(TOKEN), **kw)

    def poll(self) -> dict:
        r = self._ask("GET", "/v1/inventory")
        if r.status_code == 200:
            models = {m["alias"]: m for m in r.json()["models"]}
            self.doubted -= {a for a, m in models.items() if a in self.inventory
                             and m["revision"] != self.inventory[a]["revision"]}
            self.inventory = models
        return self.inventory

    def prepare(self, alias: str, draft: str | None = None) -> httpx.Response:
        self.asked += 1
        return self._ask("POST", "/v1/prepare",
                         json={"alias": alias, "draft": draft, "request_id": "t"})

    def load(self, alias: str) -> tuple[str, Path] | None:
        """The revision and path a load would open now, or None when it must wait."""
        try:
            r = self.prepare(alias)
        except httpx.TransportError:                  # the agent is gone
            r = httpx.Response(502)
        if r.status_code == 200:
            self.doubted.discard(alias)
            return r.json()["revisions"]["model"], Path(r.json()["files"]["model"])
        if r.status_code == 202:
            self.doubted.add(alias)
        if r.status_code in (202, 409):
            return None
        listed = self.inventory.get(alias) or {}      # no answer: the last inventory
        parts = {alias, *(d["alias"] for d in listed.get("dependencies", ()))}
        if "files" not in listed or parts & self.doubted:
            return None
        return listed["revision"], Path(listed["files"]["model"])

    def report(self, *loads: tuple[str, str]) -> dict:
        return {"name": "berth", "type": "berth", "url": "http://127.0.0.1:8767",
                "models": [{"model": a, "alias": a, "revision": r, "loaded": True}
                           for a, r in loads], "workloads": []}


class Service(ServiceClient):
    """The agent's client, which the test can cut off from the service."""

    down = False

    def _call(self, *args, **kw):
        if self.down:
            raise Unreachable("the service went away", self.service)
        return super()._call(*args, **kw)


@pytest.fixture(autouse=True)
def _within_reach(monkeypatch):
    """A `config.json` at the top, so the MLX model is one that oMLX finds (issue 268)."""
    monkeypatch.setitem(FILES, "config.json", b"{}")


@pytest.fixture
def door(world):  # noqa: F811
    """A host agent with its listener, and the front door that asks it."""
    client, settings, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.client = Service("http://testserver", token, http=client)
    agent.hello()
    listener = ReadyListener(("127.0.0.1", 0), agent.client, berth_token=TOKEN,
                             roots={n: p.parent for n, p in roots.items()}).start()
    front = FrontDoor(f"http://127.0.0.1:{listener.port}")
    front.stop_agent = listener.stop
    try:
        yield front, agent, client, settings, roots
    finally:
        front.close()
        listener.stop()


@pytest.fixture
def listed(door, monkeypatch):
    """The same, with the front door among the agent's engines and read once."""
    front, agent, *_ = door
    monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    agent.cfg.engines = [front.engine]
    agent.hello()
    agent.poll_engines()
    return door


def _on_both(roots, alias: str = "m") -> int:
    """`alias` with verified copies on ssd and flash."""
    art = _artifact(roots, on="flash", alias=alias)
    for path, data in FILES.items():
        target = roots["ssd"] / "hf/org" / alias / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    with new_session() as session:
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(Copy(artifact_id=art, tier=ssd, path=f"hf/org/{alias}",
                         state=CopyState.verified))
        session.commit()
    return art


def _remove_from_ssd(client, settings, alias: str = "m") -> None:
    """Queue the removal of the ssd copy: a one-time move to flash, where a copy is."""
    r = client.post("/api/moves", json={"artifact": alias, "tier": "flash"})
    assert r.status_code == 201, r.text
    with new_session() as session:
        jobq.reconcile(session, settings.policy.idle_days)
    assert _jobs(client)[-1][:3] == ("remove", "ssd", "queued")


def _claim(client, agent) -> dict:
    out = agent.client.claim([])
    assert out is not None
    return out["spec"]


def _offered(front: FrontDoor, alias: str = "m") -> tuple[int, bool]:
    """Prepare's status, and whether inventory lists a path."""
    listed = front.poll()[alias]
    assert listed["on_serving_tier"] is ("files" in listed)
    return front.prepare(alias).status_code, "files" in listed


def _state(artifact: int, tier: str = "ssd") -> str | None:
    with new_session() as session:
        row = session.scalars(select(Copy).join(Tier).where(
            Copy.artifact_id == artifact, Tier.name == tier)).first()
        return row.state.value if row is not None else None


# ------------------------------------------------------------------ gap 2: a removal
def test_a_copy_is_not_offered_while_its_removal_runs(door, monkeypatch):
    """The whole path: at the fresh read, at the first deleted file and until the end, Berth
    is told to wait. Afterwards the copy is brought back for it."""
    front, agent, client, settings, roots = door
    _on_both(roots)
    assert _offered(front) == (200, True)
    _remove_from_ssd(client, settings)
    assert _offered(front) == (200, True)          # queued: nothing is touched yet

    seen = []
    in_use, remove = agent._in_use, executor.remove_files

    def fresh_read(folder):
        seen.append(("fresh read", *_offered(front)))
        return in_use(folder)

    def deleting(directory, files, stop_at, removed=lambda path: None):
        def gone(path):
            removed(path)
            seen.append((path, *_offered(front)))
        remove(directory, files, stop_at, gone)

    monkeypatch.setattr(agent, "_in_use", fresh_read)
    monkeypatch.setattr(executor, "remove_files", deleting)
    assert agent.once() is True
    assert seen == [(what, 202, False) for what in ("fresh read", *FILES)]
    assert _copies(client) == {"flash": "verified"}
    assert front.prepare("m").status_code == 202   # asked for again: a new copy
    monkeypatch.undo()
    with new_session() as session:
        jobq.reconcile(session, settings.policy.idle_days)
    assert agent.once() is True
    assert _offered(front) == (200, True)


def test_a_load_told_ready_before_the_claim_stops_the_removal(door, monkeypatch):
    """The other order: Berth has its `ready`, so the fresh read shows the load."""
    from modelharbor.agent import runner

    front, agent, client, settings, roots = door
    art = _on_both(roots)
    _remove_from_ssd(client, settings)
    revision, path = front.load("m")
    monkeypatch.setattr(runner.engine_io, "read_all",
                        lambda *_a, **_k: [front.report(("m", revision))])
    agent.cfg.engines = [{"name": "berth", "type": "berth", "url": "http://127.0.0.1:8767"}]
    agent.once()
    assert _jobs(client)[-1][:3] == ("remove", "ssd", "queued")
    assert path.is_dir() and _state(art) == "verified"
    assert _offered(front) == (200, True)          # released: available again


def test_the_local_agents_removal_withholds_the_copy_too(world, monkeypatch):  # noqa: F811
    client, settings, roots = world
    _, token = _add_agent(client, tiers=())
    for name in roots:
        r = client.patch(f"/api/tiers/{_tier_id(client, name)}", json={"local_agent": True})
        assert r.status_code == 200, r.text
    _on_both(roots)
    sc = ServiceClient("http://testserver", token, http=client)
    marker = sc.tiers(["ssd"])["tiers"]["ssd"]["marker_id"]
    _markers(client, token, roots)
    sc.hello({"protocol": 5, "tiers": {"ssd": {"path": "/x/ssd", "present": True,
                                               "marker": marker}}})
    body = {"alias": "m", "draft": None, "request_id": "t"}
    assert sc.serving_prepare(body)[0] == 200
    _remove_from_ssd(client, settings)
    settings.local_roots = {n: str(p.parent) for n, p in roots.items()}
    worker, seen = Worker(settings), []
    remove = executor.remove_files

    def deleting(*args, **kw):
        seen.append(sc.serving_prepare(body)[0])
        remove(*args, **kw)

    monkeypatch.setattr(executor, "remove_files", deleting)
    with new_session() as session:
        job = worker.agent.run_claimed(session, *worker.agent.next_job(session))
        assert job.state == JobState.done, job.detail
    assert seen == [202]
    assert _copies(client) == {"flash": "verified"}


@pytest.mark.parametrize("kind", ["projector", "draft"])
def test_a_model_waits_for_a_dependency_that_is_being_removed(door, kind):
    """A linked projector always, a linked draft only when it is asked for."""
    front, agent, client, _, roots = door
    model, part = _on_both(roots), _on_both(roots, "part")
    with new_session() as session:
        session.add(Dependency(artifact_id=model, requires_id=part, kind=DependencyKind(kind)))
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(TransferJob(artifact_id=part, tier_id=tier.id, op="remove",
                                state=JobState.running, claim_id="c1", rule="idle", reason="t"))
        session.commit()
    draft = "part" if kind == "draft" else None
    assert front.prepare("m", draft).status_code == 202
    listed = front.poll()["m"]
    if kind == "draft":
        assert front.prepare("m").status_code == 200   # the model itself stays
        assert listed["on_serving_tier"] is True
        assert (listed["drafts"][0]["on_serving_tier"], "file" in listed["drafts"][0]) == (
            False, False)
    else:
        assert (listed["on_serving_tier"], "files" in listed) == (False, False)


def test_a_removal_keeps_a_file_another_variant_shares_available(door):
    """Two variants of one repository with one projector: removing one leaves the other."""
    front, agent, client, settings, roots = door
    _on_both(roots)
    _variant(roots, "other", {"model.gguf": b"q8", "mmproj.gguf": b"p1"}, on="ssd")
    first = _variant(roots, "first", {"m-q4.gguf": b"q4", "mmproj.gguf": b"p1"}, on="ssd")
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(TransferJob(artifact_id=first, tier_id=tier.id, op="remove",
                                state=JobState.running, claim_id="c1", rule="idle", reason="t"))
        session.commit()
    assert front.prepare("other").status_code == 200
    assert front.prepare("first").status_code != 200


def _variant(roots, alias: str, files: dict[str, bytes], on: str, commit: str = "a") -> int:
    """A GGUF variant of `org/shared`: variants of one repository share its folder."""
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == on)).one()
        art = Artifact(alias=alias, repo="org/shared", format="gguf", revision=commit * 40,
                       quantization=alias, total_bytes=sum(map(len, files.values())))
        for path, data in files.items():
            art.files.append(ArtifactFile(path=path, size=len(data),
                                          sha256=hashlib.sha256(data).hexdigest()))
            target = roots[on] / "hf/org/shared" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        session.add(Copy(artifact=art, tier=tier, path="hf/org/shared",
                         state=CopyState.verified))
        session.commit()
        return art.id


# ------------------------------------------------------------------ gap 2: a replacement
@pytest.mark.parametrize(("projector", "status"), [(b"p2", 202), (b"p1", 200)])
def test_a_shared_projector_that_is_replaced_withholds_the_variant_that_uses_it(
        door, projector, status):
    """A job that writes another content over a file a second variant lists. The same content
    changes nothing for it."""
    front, agent, client, _, roots = door
    _variant(roots, "other", {"o-q8.gguf": b"q8", "mmproj.gguf": b"p1"}, on="ssd")
    new = _variant(roots, "first", {"m-q4.gguf": b"q4", "mmproj.gguf": projector}, on="flash")
    assert front.prepare("other").status_code == 200
    _assign(client, new, "ssd")
    assert _claim(client, agent)["op"] == "copy"
    assert front.prepare("other").status_code == status
    assert ("files" in front.poll()["other"]) is (status == 200)


def test_a_loaded_variant_holds_a_replacement_of_the_projector_it_uses(door, monkeypatch):
    from modelharbor.agent import runner

    front, agent, client, _, roots = door
    _variant(roots, "other", {"o-q8.gguf": b"q8", "mmproj.gguf": b"p1"}, on="ssd")
    new = _variant(roots, "first", {"m-q4.gguf": b"q4", "mmproj.gguf": b"p2"}, on="flash")
    _assign(client, new, "ssd")
    monkeypatch.setattr(runner.engine_io, "read_all",
                        lambda *_a, **_k: [front.report(("other", "other@" + "a" * 40))])
    agent.cfg.engines = [{"name": "berth", "type": "berth", "url": "http://127.0.0.1:8767"}]
    agent.once()
    assert _jobs(client)[-1][2] == "queued"
    assert (roots["ssd"] / "hf/org/shared/mmproj.gguf").read_bytes() == b"p1"


def test_a_request_is_held_while_a_loaded_variant_uses_the_projector_it_replaces(listed):
    """The wait ends once the other variant is unloaded (issue 334). A resident one stays until
    the user acts, so that is a refusal."""
    front, agent, client, settings, roots = listed
    _variant(roots, "other", {"o-q8.gguf": b"q8", "mmproj.gguf": b"p1"}, on="ssd")
    _variant(roots, "first", {"m-q4.gguf": b"q4", "mmproj.gguf": b"p2"}, on="flash")
    front.loaded = [("other", "other@" + "a" * 40)]
    agent.poll_engines()
    assert front.prepare("first").status_code == 202    # no job yet
    with new_session() as session:
        jobq.reconcile(session, settings.policy.idle_days)
        assert "is loaded" in jobq.blocked(session, session.scalars(select(TransferJob)).one())
    assert front.prepare("first").status_code == 202
    agent.once()
    assert (roots["ssd"] / "hf/org/shared/mmproj.gguf").read_bytes() == b"p1"
    with new_session() as session:
        session.scalars(select(EngineState)).one().resident = True
        session.commit()
    r = front.prepare("first")
    assert r.status_code == 409 and "other is loaded" in r.json()["reason"]
    front.loaded = []
    agent.poll_engines()
    assert agent.once() and front.prepare("first").status_code == 200


def test_an_alias_moved_back_is_not_offered_while_the_newer_copy_lands(door):
    """The user goes back to r1 while r2's copy to the serving tier is running: r1 is current
    again with a verified copy, in the folder r2 is about to write."""
    front, agent, client, _, roots = door
    old, new = _two_revisions(roots)
    _assign(client, new, "ssd")
    assert _claim(client, agent)["op"] == "copy"
    with new_session() as session:
        previous, current = session.get(Artifact, old), session.get(Artifact, new)
        current.superseded_by_id = new
        session.flush()
        previous.superseded_by_id = None
        session.flush()
        current.superseded_by_id = old
        session.commit()
    assert _offered(front) == (202, False)


# ------------------------------------------------------------------ gap 2: jobs that end early
def test_a_released_or_failed_removal_that_deleted_nothing_gives_the_copy_back(door):
    front, agent, client, settings, roots = door
    _on_both(roots)
    _remove_from_ssd(client, settings)
    spec = _claim(client, agent)
    assert _offered(front) == (202, False)
    agent.client.finish(spec["job"], spec["claim"],
                        JobResult("released", "busy").to_dict())
    assert _offered(front) == (200, True)
    with new_session() as session:
        session.get(TransferJob, spec["job"]).not_before = None
        session.commit()
    spec = _claim(client, agent)
    assert _offered(front) == (202, False)
    agent.client.finish(spec["job"], spec["claim"], JobResult("failed", "in use").to_dict())
    assert _offered(front) == (200, True)


def _vanish(how: str, client, agent, settings) -> None:
    """The agent goes away: its lease runs out, or it restarts and says hello."""
    if how == "restart":
        agent.job = None
        agent.hello()
        return
    with new_session() as session:
        dispatch.expire(session, settings,
                        utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1))


@pytest.mark.parametrize("how", ["lease", "restart"])
@pytest.mark.parametrize("cleared", [False, True])
def test_a_vanished_agents_removal_blocks_nothing_for_good(door, how, cleared):
    """Before the go-ahead nothing was deleted: the copy is available again. After it, some
    files may be gone: never `ready`, and prepare brings a new copy."""
    front, agent, client, settings, roots = door
    art = _on_both(roots)
    _remove_from_ssd(client, settings)
    spec = _claim(client, agent)
    if cleared:
        assert agent.client.serving_guard(spec["job"], spec["claim"], [], []) == (None, [])
        (roots["ssd"] / "hf/org/m/model.safetensors").unlink()
    _vanish(how, client, agent, settings)
    if not cleared:
        assert _state(art) == "verified"
        assert _offered(front) == (200, True)
        return
    assert _state(art) == "partial"
    assert _offered(front) == (202, False)
    for _ in range(4):   # the removal again after a restart, then the copy prepare asked for
        with new_session() as session:
            for job in session.scalars(select(TransferJob)):
                job.not_before = None
            session.commit()
            jobq.reconcile(session, settings.policy.idle_days)
        agent.once()
    assert _offered(front) == (200, True)
    assert (roots["ssd"] / "hf/org/m/model.safetensors").is_file()


def test_no_go_ahead_after_the_lease_ran_out(door):
    """Else the copy is offered again and deleted a moment later."""
    from modelharbor.agent.client import Refused

    front, agent, client, settings, roots = door
    art = _on_both(roots)
    _remove_from_ssd(client, settings)
    spec = _claim(client, agent)
    _vanish("lease", client, agent, settings)
    with pytest.raises(Refused) as e:
        agent.client.serving_guard(spec["job"], spec["claim"], [], [])
    assert e.value.status == 409
    assert _state(art) == "verified"


@pytest.mark.parametrize("cleared", [False, True])
def test_a_service_restart_during_a_local_removal(world, cleared):  # noqa: F811
    client, settings, roots = world
    for name in roots:
        client.patch(f"/api/tiers/{_tier_id(client, name)}", json={"local_agent": True})
    art = _on_both(roots)
    _remove_from_ssd(client, settings)
    worker = Worker(settings)
    with new_session() as session:
        job, spec = worker.agent.next_job(session)
        if cleared:
            assert worker.agent._in_use(session, spec, {})(roots["ssd"]) is False
    with new_session() as session:
        jobq.fail_interrupted(session)
    assert _state(art) == ("partial" if cleared else "verified")


@pytest.mark.parametrize("status", ["failed", "released", "cancelled"])
def test_a_replacement_that_stopped_half_way_spoils_the_older_copy(door, status):
    """Some of r2's files are in r1's folder: r1 is no copy any more, also when the alias
    moves back to it."""
    front, agent, client, _, roots = door
    old, new = _two_revisions(roots)
    _assign(client, new, "ssd")
    spec = _claim(client, agent)
    agent.client.finish(spec["job"], spec["claim"],
                        JobResult(status, "stopped", touched=True).to_dict())
    assert (_state(old), _state(new)) == ("partial", "partial")


def test_claims_and_prepares_at_the_same_time_never_hand_out_a_changing_copy(door):
    """However claims and prepares interleave, a prepare that began after a claim was
    answered, and ended before that claim did, never says ready."""
    front, agent, client, settings, roots = door
    _on_both(roots)
    _remove_from_ssd(client, settings)
    claim = [0]                      # the claim that is running, 0 between two
    answers: dict[int, list[int]] = {}
    stop = threading.Event()

    def ask():
        while not stop.is_set():
            before = claim[0]
            status = front.prepare("m").status_code
            if claim[0] == before:
                answers.setdefault(before, []).append(status)

    threads = [threading.Thread(target=ask) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        for n in range(1, 6):
            spec = _claim(client, agent)
            claim[0] = n
            end = time.monotonic() + 20
            while len(answers.get(n, ())) < 3 and time.monotonic() < end:
                time.sleep(0.01)
            claim[0] = 0
            agent.client.finish(spec["job"], spec["claim"],
                                JobResult("released", "again").to_dict())
            with new_session() as session:
                session.get(TransferJob, spec["job"]).not_before = None
                session.commit()
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert [set(answers.get(n, ())) for n in range(1, 6)] == [{202}] * 5


# ------------------------------------------------------------------ gap 1
def _two_revisions(roots) -> tuple[int, int]:
    """r1 of `m` on ssd and r2, the alias's current revision, on flash, with other bytes."""
    old, new = _updated(roots)
    with new_session() as session:
        art = session.get(Artifact, new)
        art.copies[0].path = "hf/org/m"
        for f in art.files:
            data = b"r2 " + f.path.encode()
            f.size, f.sha256 = len(data), hashlib.sha256(data).hexdigest()
            target = roots["flash"] / "hf/org/m" / f.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        art.total_bytes = sum(f.size for f in art.files)
        session.commit()
    return old, new


def _update_waiting(client, roots) -> int:
    """r1 of `m` on ssd is superseded by r2, which a queued copy brings from flash."""
    _, new = _two_revisions(roots)
    _assign(client, new, "ssd")
    return new


def _heard_r1(front, roots) -> None:
    """The front door's inventory lists r1 with its files, from before the change."""
    front.inventory = {"m": {"alias": "m", "revision": R1, "on_serving_tier": True, "files": {
        "model": str(roots["ssd"] / "hf/org/m")}}}


class Killed(BaseException):
    """The agent's process ended here."""


def _again(settings) -> None:
    """Past the wait a released job gets, with what is wanted queued."""
    with new_session() as session:
        for job in session.scalars(select(TransferJob)):
            job.not_before = None
        session.commit()
        jobq.reconcile(session, settings.policy.idle_days)


@pytest.mark.parametrize("gone", ["service", "agent"])
@pytest.mark.parametrize("when", ["released", "first file"])
@pytest.mark.parametrize("op", ["update", "removal"])
def test_a_change_the_front_door_has_not_heard_of(listed, monkeypatch, op, when, gone):
    """Berth's inventory lists r1. The service or the agent goes away right after the release
    or after the first changed file, and a request for `m` arrives: Berth must not load that
    folder as r1. Once the service answers, `m` can be loaded again."""
    front, agent, client, settings, roots = listed
    if op == "update":
        _update_waiting(client, roots)
    else:
        _on_both(roots)
        _remove_from_ssd(client, settings)
    _heard_r1(front, roots)
    folder, opened = roots["ssd"] / "hf/org/m", []

    def goes_away():
        if opened:
            return
        if gone == "service":
            agent.client.down = True
        else:
            front.stop_agent()
        opened.append(front.load("m"))
        if gone == "service":
            agent.client.down = False
        elif when == "first file":
            raise Killed

    replace, unlink = os.replace, Path.unlink

    def replacing(src, dst):
        replace(src, dst)
        if when == "first file" and transfer.plain_path(Path(dst)).is_relative_to(folder):
            goes_away()

    def unlinking(path, *args, **kw):
        unlink(path, *args, **kw)
        if when == "first file" and transfer.plain_path(path).is_relative_to(folder):
            goes_away()

    monkeypatch.setattr(transfer.os, "replace", replacing)
    monkeypatch.setattr(Path, "unlink", unlinking)
    if when == "released":
        front.after_release = lambda alias: goes_away()
        if gone == "agent":   # it dies before it asks for the go-ahead
            ask = agent.client.serving_guard

            def asking(job, claim, reports, released):
                if released:
                    raise Killed
                return ask(job, claim, reports, released)
            monkeypatch.setattr(agent.client, "serving_guard", asking)
    try:
        agent.once()
    except Killed:
        assert gone == "agent"
    else:
        assert gone == "service"
    monkeypatch.undo()
    monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    assert front.released == ["m"]
    assert opened == [None]

    front.after_release = lambda alias: None
    if gone == "agent":
        _vanish("restart", client, agent, settings)
        listener = ReadyListener(("127.0.0.1", 0), agent.client, berth_token=TOKEN,
                                 roots={n: p.parent for n, p in roots.items()}).start()
        front.base = f"http://127.0.0.1:{listener.port}"
        front.stop_agent = listener.stop
    try:
        found = None
        for _ in range(6):
            if (found := front.load("m")) is not None:
                break
            _again(settings)
            agent.once()
        assert found == (R2 if op == "update" else R1, folder)
        for path, data in FILES.items():
            assert (folder / path).read_bytes() == (
                b"r2 " + path.encode() if op == "update" else data)
    finally:
        front.stop_agent()


def test_without_a_release_the_kept_path_would_be_used(door):
    """What the test above guards against, so that it cannot pass for another reason."""
    front, agent, _, _, roots = door
    _heard_r1(front, roots)
    agent.client.down = True
    assert front.load("m") == (R1, roots["ssd"] / "hf/org/m")


@pytest.mark.parametrize("op", ["update", "removal"])
def test_a_released_alias_lets_the_change_run(listed, op):
    front, agent, client, settings, roots = listed
    if op == "update":
        new = _update_waiting(client, roots)
    else:
        _on_both(roots)
        _remove_from_ssd(client, settings)
    assert agent.once()
    assert _jobs(client)[-1][2] == "done"
    assert front.released == ["m"]
    if op == "update":
        assert _state(new) == "verified" and front.load("m")[0] == R2
    else:
        assert _copies(client) == {"flash": "verified"}


@pytest.mark.parametrize("answer", [
    (409, {"state": "refused", "reason": "it is resident"}), (409, {}), (404, {}), (503, {}),
    (401, {}), (200, {"state": "refused"}), (200, []), None])
def test_a_change_waits_with_the_reason_when_the_front_door_does_not_release(listed, answer):
    front, agent, client, settings, roots = listed
    art = _on_both(roots)
    _remove_from_ssd(client, settings)
    front.answers["m"] = answer
    assert agent.once()
    job = client.get("/api/jobs").json()["jobs"][0]
    assert (job["op"], job["state"]) == ("remove", "queued")
    text = json.dumps(job)
    assert "berth" in text and "release" in text and TOKEN not in text
    if answer and answer[0] == 409 and answer[1]:
        assert "it is resident" in text
    assert all((roots["ssd"] / "hf/org/m" / f).is_file() for f in FILES)
    assert _state(art) == "verified" and _offered(front) == (200, True)
    front.answers.clear()
    _again(settings)
    assert agent.once()
    assert _copies(client) == {"flash": "verified"}


def test_every_alias_that_shares_a_changed_file_is_released(listed):
    """The second of three refuses after the first released: no file is touched, and the
    first is available again. Later all are asked again."""
    front, agent, client, settings, roots = listed
    for alias in ("a", "b"):
        _variant(roots, alias, {f"{alias}.gguf": b"w", "mmproj.gguf": b"p1"}, on="ssd")
    new = _variant(roots, "first", {"m-q4.gguf": b"q4", "mmproj.gguf": b"p2"}, on="flash")
    front.poll()
    _assign(client, new, "ssd")
    front.answers["b"] = (409, {"state": "refused", "reason": "b is loading"})
    projector = roots["ssd"] / "hf/org/shared/mmproj.gguf"
    assert agent.once()
    assert front.released == ["a", "b"]
    assert _jobs(client)[-1][2] == "queued"
    assert projector.read_bytes() == b"p1"
    assert front.load("a") is not None and "a" not in front.doubted
    front.answers.clear()
    _again(settings)
    assert agent.once()
    assert front.released == ["a", "b"] * 2
    assert projector.read_bytes() == b"p2" and _state(new) == "verified"


@pytest.mark.parametrize("revision", [R1, R2])
def test_nothing_is_released_while_the_model_is_loaded(listed, revision):
    """Any revision of the alias: a release would unload it (ADR 0006)."""
    front, agent, client, settings, roots = listed
    if revision == R1:
        _on_both(roots)
        _remove_from_ssd(client, settings)
    else:
        _update_waiting(client, roots)
    front.loaded = [("m", revision)]
    assert agent.once()
    assert front.released == []
    assert _jobs(client)[-1][2] == "queued"


def test_a_load_that_starts_after_the_release_stops_the_change(listed):
    front, agent, client, settings, roots = listed
    art = _on_both(roots)
    _remove_from_ssd(client, settings)
    front.after_release = lambda alias: front.loaded.append(("m", R1))
    assert agent.once()
    assert front.released == ["m"] and _state(art) == "verified"
    assert _jobs(client)[-1][2] == "queued"
    assert all((roots["ssd"] / "hf/org/m" / f).is_file() for f in FILES)


def test_an_agent_that_does_not_list_the_front_door_sends_nothing(listed):
    """Another agent lists it: this one cannot ask it, so the job waits."""
    front, agent, client, settings, roots = listed
    _, token = _add_agent(client, name="watcher", tiers=())
    r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": [
        {**front.report(), "reachable": True, "error": None}]})
    assert r.status_code == 204, r.text
    agent.cfg.engines = []
    agent.hello()
    art = _on_both(roots)
    _remove_from_ssd(client, settings)
    assert agent.once()
    assert front.released == [] and _state(art) == "verified"
    assert _jobs(client)[-1][2] == "queued"


@pytest.mark.parametrize("op", ["update", "removal"])
def test_without_a_front_door_nothing_is_sent(door, op):
    front, agent, client, settings, roots = door
    if op == "update":
        _update_waiting(client, roots)
    else:
        _on_both(roots)
        _remove_from_ssd(client, settings)
    assert agent.once()
    assert _jobs(client)[-1][2] == "done" and front.released == []


def test_an_agent_that_does_not_know_the_release_gets_no_go_ahead(listed):
    """It sends its fresh read only, and stops at the reason."""
    front, agent, client, settings, roots = listed
    _on_both(roots)
    _remove_from_ssd(client, settings)
    spec = _claim(client, agent)
    _, said = agent.client._call("POST", f"/api/agent/jobs/{spec['job']}/progress", {
        "claim": spec["claim"], "guard_reports": agent.engine_reports()})
    assert "has not released m" in said["guard"]
    with new_session() as session:
        assert session.get(TransferJob, spec["job"]).untouched is True


def test_the_local_agent_asks_for_the_release_too(world, monkeypatch):  # noqa: F811
    """The front door is on the service's own machine, in harbor.yml's engines."""
    from modelharbor.config import EngineConfig

    client, settings, roots = world
    monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    for name in roots:
        client.patch(f"/api/tiers/{_tier_id(client, name)}", json={"local_agent": True})
    settings.local_roots = {n: str(p.parent) for n, p in roots.items()}
    front = FrontDoor("http://127.0.0.1:9")
    settings.engines = [EngineConfig(**front.engine)]
    try:
        art = _on_both(roots)
        _remove_from_ssd(client, settings)
        worker = Worker(settings)
        for refused in (True, False):
            front.answers = {"m": (409, {"state": "refused", "reason": "busy"})} if refused else {}
            _again(settings)
            with new_session() as session:
                job, spec = worker.agent.next_job(session)
                check = worker.agent._in_use(session, spec, {})
                if refused:
                    with pytest.raises(executor.Released, match="busy"):
                        check(roots["ssd"])
                    dispatch.apply(session, job, spec.claim, JobResult("released", "busy"),
                                   settings)
                else:
                    assert check(roots["ssd"]) is False
                    session.refresh(job)
                    assert job.untouched is False
            assert _state(art) == "verified"
        assert front.released == ["m", "m"]
    finally:
        front.close()
