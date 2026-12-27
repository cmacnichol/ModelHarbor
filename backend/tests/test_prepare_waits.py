"""Which waits prepare answers with `202 preparing`, and which are refusals (issue 334), which of
them only an unload ends, and that a model stays in the inventory through its update (issue 368).

An update waits while the older revision is loaded. The front door unloads it, and a client asks
for the model again before the next engine report: the wait ends by itself, so the request is to be
held. What needs somebody, or more room, is still refused at once. Every question goes through the
host agent's listener, with a host agent or the local agent doing the file work.
"""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from sqlalchemy import delete, select
from test_apply_updates import NEW, OLD, REV2, _check, _download, _set
from test_changing_files import TOKEN
from test_host_agent import _tier_id
from test_release_loaded import R1, R2, _other, host, world  # noqa: F401  (fixtures)

from modelharbor.agent import executor
from modelharbor.agent.client import ServiceClient
from modelharbor.agent.listener import ReadyListener
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    EngineProfile,
    EngineState,
    JobState,
    MoveRequest,
    Scan,
    ScanState,
    Tier,
    TransferJob,
    UsageHour,
    utcnow,
)
from modelharbor.config import GB
from modelharbor.db import new_session


class Asking:
    """The front door's question, through the listener of the inference host's agent."""

    def __init__(self, world):  # noqa: F811
        if world.agent is not None:
            client = world.agent.client
        else:   # it only asks: the local agent does the file work
            token = world.client.post("/api/agents", json={"name": "ai-01"}).json()["token"]
            client = ServiceClient("http://testserver", token, http=world.client)
            marker = client.tiers(["ssd"])["tiers"]["ssd"]["marker_id"]
            (world.root / "ssd").mkdir(exist_ok=True)
            executor.write_marker(world.root / "ssd", marker, "ssd")
            client.hello({"protocol": 5, "tiers": {
                "ssd": {"path": "/x/ssd", "present": True, "marker": marker}}})
        self.listener = ReadyListener(("127.0.0.1", 0), client, berth_token=TOKEN,
                                      roots={"ssd": world.root}).start()

    def __call__(self, alias: str = "m", draft: str | None = None) -> tuple[int, dict]:
        r = httpx.post(f"http://127.0.0.1:{self.listener.port}/v1/prepare", trust_env=False,
                       timeout=30, headers={"Authorization": f"Bearer {TOKEN}"},
                       json={"alias": alias, "draft": draft, "request_id": "t"})
        return r.status_code, r.json()

    def listed(self) -> dict[str, dict]:
        """The inventory, by alias."""
        r = httpx.get(f"http://127.0.0.1:{self.listener.port}/v1/inventory", trust_env=False,
                      timeout=30, headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200, r.text
        return {m["alias"]: m for m in r.json()["models"]}

    def unload(self, *args) -> bool:
        """Whether a request that is held waits for an unload alone."""
        status, answer = self(*args)
        assert (status, answer["state"]) == (202, "preparing"), answer
        return answer["waits_for_unload"]

    def refused(self, *args) -> str:
        status, answer = self(*args)
        assert (status, answer.get("state")) == (409, "refused"), answer
        return answer["reason"]


@pytest.fixture
def ask(request):
    world = request.getfixturevalue(  # noqa: F811
        "world" if "world" in request.fixturenames else "host")
    asking = Asking(world)
    yield asking
    asking.listener.stop()


def _waiting(world) -> None:  # noqa: F811
    """`m` is loaded from ssd, and the copy that brings its newer revision there waits."""
    world.installed("ssd", "archive")   # so that the download replaces nothing
    world.berth.load()
    world.watch()
    world.hub.commit(REV2)
    _check(world.client)
    _set(world.client, update="auto")
    world.run(3)
    job = world.ssd_job()
    assert (job["op"], job["state"]) == ("copy", "queued") and "is in use" in job["detail"]


# ------------------------------------------------------------------ the wait that ends by itself
def test_a_request_is_held_while_an_update_waits_for_the_older_revision(world, ask):  # noqa: F811
    """The front door has unloaded it and the last report still says loaded. The next report
    lets the copy run, and the same question is then answered with the files."""
    _waiting(world)
    world.berth.loads.clear()
    size = sum(len(data) for data in world.hub.commits[REV2].values())
    held = {"state": "preparing", "done_bytes": 0, "total_bytes": size, "retry_after_s": 5,
            "waits_for_unload": True}
    assert [ask() for _ in range(3)] == [(202, held)] * 3     # nothing has been reported yet
    assert world.weights() == OLD
    with new_session() as session:   # asking again makes neither requests nor jobs
        (move,) = session.scalars(select(MoveRequest)).all()
        assert (move.source, move.state) == ("front_door", "approved")
        assert session.scalar(select(TransferJob).where(TransferJob.rule == "request")) is None
        move = move.id
    shown = world.client.get(f"/api/moves/{move}").json()     # as before, for who follows it
    assert shown["phase"] == "blocked" and "is in use" in shown["reason"]

    world.run(2)
    status, answer = ask()
    assert (status, answer["revisions"]) == (200, {"model": R2})
    assert world.weights() == NEW


def test_the_files_stay_while_the_model_is_really_loaded(world, ask):  # noqa: F811
    """`preparing` is only an answer: with a load that goes on, nothing is released or
    changed however often it is asked."""
    _waiting(world)
    for _ in range(3):
        assert ask()[0] == 202
        world.run()
    assert world.berth.released == [] and world.weights() == OLD


def test_a_request_is_held_while_a_users_update_waits_for_a_busy_model(host, ask):  # noqa: F811
    art = host.installed()
    load = host.berth.load(in_flight=1)
    host.watch()
    host.update(art)
    host.run(2)
    assert "answering requests" in host.ssd_job()["detail"]
    assert ask()[0] == 202
    load.update(in_flight=0, resident=True)
    host.watch()
    assert "clear its resident mark" in ask.refused()   # only the user can
    load["resident"] = False
    host.run(2)
    assert ask()[0] == 200 and host.weights() == NEW


@pytest.mark.parametrize("kind", ["projector", "draft"])
def test_a_request_is_held_while_a_part_of_the_model_waits(host, ask, kind):  # noqa: F811
    """The model is on the serving tier; what waits is the update of its dependency or draft."""
    art = host.installed("ssd", "archive")
    big = _other(host, "big", needs=art, kind=DependencyKind(kind))
    _real_file(host, big)
    host.berth.load("big", f"big@{'c' * 40}", dependencies=[
        {"alias": "m", "revision": R1, "role": "draft" if kind == "draft" else "mmproj"}])
    host.watch()
    host.hub.commit(REV2)
    _check(host.client)
    _set(host.client, update="auto")
    host.run(3)
    assert "is in use" in host.ssd_job()["detail"]
    host.berth.loads.clear()
    draft = "m" if kind == "draft" else None
    status, answer = ask("big", draft)
    assert (status, answer["state"]) == (202, "preparing"), answer
    if draft:   # without it nothing is missing
        assert ask("big")[0] == 200
    host.run(2)
    assert ask("big", draft)[0] == 200 and host.weights() == NEW


def _real_file(world, artifact: int) -> None:  # noqa: F811
    with new_session() as session:
        art = session.get(Artifact, artifact)
        art.files.append(ArtifactFile(path="big-Q4.gguf", size=1, sha256="c" * 64))
        session.commit()


# ------------------------------------------------------------------ a copy a rule proposed (351)
def _off_ssd(world, artifact: int) -> None:  # noqa: F811
    """No copy on ssd, so that a promotion is what makes it ready."""
    with new_session() as session:
        for copy in session.get(Artifact, artifact).copies:
            if copy.tier.name == "ssd":
                session.delete(copy)
        session.commit()


def _proposed(world, artifact: int) -> int:  # noqa: F811
    """The `demand` rule, which only proposes, wants `artifact` on ssd."""
    _set(world.client, demand="propose", demand_uses=1)
    with new_session() as session:
        session.add(UsageHour(artifact_id=artifact, agent="ai-01", engine="llama",
                              requests=5, hour=utcnow().replace(minute=0, second=0, microsecond=0)))
        session.commit()
    world.worker.tick()
    (job,) = _ssd_jobs(artifact)
    assert (job.op, job.state, job.rule) == ("copy", JobState.proposed, "demand")
    return job.id


def _ssd_jobs(*artifacts: int) -> list[TransferJob]:
    with new_session() as session:
        return list(session.scalars(select(TransferJob).join(Tier, TransferJob.tier_id == Tier.id)
                                    .where(TransferJob.artifact_id.in_(artifacts),
                                           Tier.name == "ssd").order_by(TransferJob.id)))


def test_a_copy_a_rule_only_proposed_is_approved_by_the_front_doors_request(
        world, ask):  # noqa: F811
    """The next worker pass queues the proposed job, so nobody has to approve it."""
    art = world.installed("flash", "archive")
    job = _proposed(world, art)
    assert [ask()[0] for _ in range(2)] == [202, 202]
    with new_session() as session:
        (move,) = session.scalars(select(MoveRequest)).all()
        assert (move.source, move.state) == ("front_door", "approved")
        move = move.id
    assert world.client.get(f"/api/moves/{move}").json()["phase"] == "queued"
    world.run(2)
    assert ask()[0] == 200 and world.weights() == OLD
    assert [(j.id, j.state) for j in _ssd_jobs(art)] == [(job, JobState.done)]   # copied once


def test_a_proposed_copy_stays_a_refusal_when_the_front_door_may_not_approve(
        host, ask):  # noqa: F811
    art = host.installed("flash", "archive")
    job = _proposed(host, art)
    _set(host.client, requests={"front_door": "propose"})
    for _ in range(2):
        assert "waits for the user's approval" in ask.refused()
        host.run()
    assert [(j.id, j.state) for j in _ssd_jobs(art)] == [(job, JobState.proposed)]
    _set(host.client, requests={"front_door": "off"})
    with new_session() as session:
        session.execute(delete(MoveRequest))
        session.commit()
    assert "turned off" in ask.refused()


def test_a_proposed_copy_that_has_no_room_is_refused_with_that_reason(host, ask):  # noqa: F811
    art = host.installed("flash", "archive")
    _proposed(host, art)
    _budget(host, "ssd", len(OLD) - 4)
    assert "not enough room on ssd" in ask.refused()


def test_a_proposed_download_still_needs_the_user(host, ask):  # noqa: F811
    """A request brings copies that exist. A download is approved by the user alone."""
    art = host.installed("flash", "archive")
    with new_session() as session:
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(TransferJob(op="download", artifact_id=art, tier=ssd, rule="download-request",
                                reason="asked for", state=JobState.proposed))
        session.commit()
    assert "waits for the user's approval" in ask.refused()


# ------------------------------------------------------------------ another open transfer (351)
def _archiving(artifact: int, running: bool = True) -> None:
    """The host agent copies `artifact` to the archive tier, or has done so."""
    with new_session() as session:
        copy = session.scalars(select(Copy).join(Tier).where(
            Copy.artifact_id == artifact, Tier.name == "archive")).one()
        if running:
            copy.state = CopyState.transferring
            session.add(TransferJob(op="copy", artifact_id=artifact, tier=copy.tier,
                                    rule="download", reason="test", claim_id="c1",
                                    state=JobState.running,
                                    agent_id=session.scalars(select(Agent.id)).one(),
                                    lease_until=utcnow() + dt.timedelta(minutes=10)))
        else:
            copy.state = CopyState.verified
            session.scalars(select(TransferJob).where(
                TransferJob.claim_id == "c1")).one().state = JobState.done
        session.commit()


@pytest.fixture
def pair(host):  # noqa: F811
    """`big`, which needs `m` in a given way, neither of them on ssd."""
    def make(kind: str) -> tuple[int, int]:
        art = host.installed("flash", "archive")
        big = _other(host, "big", needs=art, kind=DependencyKind(kind))
        _real_file(host, big)
        _off_ssd(host, big)
        return big, art
    return make


@pytest.mark.parametrize("kind", ["projector", "draft"])
def test_a_request_is_held_while_a_part_has_another_transfer(host, ask, pair, kind):  # noqa: F811
    """After a download its archive copy runs first. It ends by itself, and the request is then
    carried on without another one."""
    big, art = pair(kind)
    draft = "m" if kind == "draft" else None
    _archiving(art)
    for _ in range(2):
        status, answer = ask("big", draft)
        assert (status, answer["state"]) == (202, "preparing"), answer
        host.worker.tick()
        assert _ssd_jobs(art, big) == []       # nothing is copied beside the open transfer
    _archiving(art, running=False)
    host.worker.tick()
    assert {(j.artifact_id, j.state) for j in _ssd_jobs(art, big)} == {
        (art, JobState.queued), (big, JobState.queued)}
    with new_session() as session:
        assert len(session.scalars(select(MoveRequest)).all()) == 1


@pytest.mark.parametrize("busy", ["m", "big"])
def test_a_request_is_held_when_the_transfer_starts_after_the_copy_was_queued(
        host, ask, pair, busy):  # noqa: F811
    """The queued copy then has no source for a while, which nobody has to do anything about."""
    big, art = pair("draft")
    assert ask("big", "m")[0] == 202
    host.worker.tick()
    assert [j.state for j in _ssd_jobs(art, big)] == [JobState.queued] * 2
    one = art if busy == "m" else big
    _archiving(one)
    for _ in range(2):
        host.worker.tick()
        assert ask("big", "m")[0] == 202
    _archiving(one, running=False)
    assert ask("big", "m")[0] == 202           # also before the next pass finds the source again
    host.worker.tick()
    open_ = [j for j in _ssd_jobs(art, big) if j.state == JobState.queued]
    assert sorted(j.artifact_id for j in open_) == sorted([art, big])
    assert all(j.source_tier_id is not None for j in open_)


def test_a_wait_for_a_transfer_does_not_hide_a_part_that_cannot_come(
        host, ask, pair):  # noqa: F811
    """The draft's transfer ends by itself, and the projector has no copy to be made from."""
    big, art = pair("draft")
    eyes = _other(host, "eyes")
    with new_session() as session:
        session.execute(delete(Copy).where(Copy.artifact_id == eyes))
        session.add(Dependency(artifact_id=big, requires_id=eyes, kind=DependencyKind.projector))
        session.commit()
    _archiving(art)
    assert "dependency eyes cannot be promoted" in ask.refused("big", "m")


# ------------------------------------------------------------------ what stays a refusal
def _budget(world, tier: str, bytes_: int) -> None:  # noqa: F811
    r = world.client.patch(f"/api/tiers/{_tier_id(world.client, tier)}",
                           json={"budget_gb": bytes_ / GB})
    assert r.status_code == 200, r.text


def _no_room(world) -> str:  # noqa: F811
    _budget(world, "ssd", len(OLD) + 4)
    return "not enough room on ssd"


def _approval(world) -> str:  # noqa: F811
    _set(world.client, requests={"front_door": "propose"})
    return "waits for the user's approval"


def _resident(world) -> str:  # noqa: F811
    world.berth.loads[0]["resident"] = True
    world.watch()
    return "is in use"


def _profile(world) -> str:  # noqa: F811
    """An engine profile written by hand: no report ends it."""
    with new_session() as session:
        session.add(EngineProfile(host="ai-01", engine="splash", name="default", active=True,
                                  artifact_id=_older(session).id))
        session.commit()
    return "is in use"


def _quiet_engine(world) -> str:  # noqa: F811
    """An engine that stopped answering keeps its last report, and no other will come."""
    with new_session() as session:
        session.add(EngineState(engine="lms", model="m", loaded=True,
                                artifact_id=_older(session).id,
                                seen=utcnow() - dt.timedelta(minutes=5)))
        session.commit()
    return "is in use"


def _unknown_load(world) -> str:  # noqa: F811
    with new_session() as session:
        session.add(EngineState(engine="lms", model="what", loaded=True))
        session.commit()
    return "unknown loaded model (what)"


def _silent_front_door(world) -> str:  # noqa: F811
    world.berth.down = True
    world.watch()
    return "berth cannot be read"


def _failed(world) -> str:  # noqa: F811
    with new_session() as session:
        job = session.get(TransferJob, world.ssd_job()["id"])
        job.state, job.detail = JobState.failed, "disk full"
        session.commit()
    return "disk full"


def _bad_record(world) -> str:  # noqa: F811
    """The newer revision's record on ssd is at a path no job can use."""
    with new_session() as session:
        job = session.get(TransferJob, world.ssd_job()["id"])
        session.add(Copy(artifact_id=job.artifact_id, tier_id=job.tier_id, path="/elsewhere",
                         state="missing", path_mismatch=True))
        session.commit()
    return "recorded at a path outside the tier root"


def _older(session) -> Artifact:
    return session.scalars(select(Artifact).where(
        Artifact.alias == "m", Artifact.superseded_by_id.is_not(None))).one()


@pytest.mark.parametrize("also", [
    _no_room, _approval, _resident, _profile, _quiet_engine, _unknown_load, _silent_front_door,
    _failed, _bad_record])
def test_a_wait_that_also_needs_somebody_is_a_refusal(host, ask, also):  # noqa: F811
    """Each beside the in-use guard, which alone would hold the request."""
    _waiting(host)
    reason = also(host)
    assert reason in ask.refused()
    assert reason in ask.refused()   # the next question gets the same answer
    assert host.weights() == OLD


def test_a_download_that_waits_for_the_older_revision_and_for_room_is_refused(
        host, ask):  # noqa: F811
    """An update that lands on the serving tier: the older copy counts until it is replaced."""
    host.installed()
    host.berth.load(in_flight=1)
    host.watch()
    host.hub.commit(REV2)
    r = _download(host.client, tier_id=_tier_id(host.client, "ssd"))
    assert r.status_code == 201, r.text
    job = host.ssd_job()
    assert (job["op"], job["state"]) == ("download", "queued")
    assert ask()[0] == 202
    _budget(host, "ssd", len(OLD) + 4)
    assert "under its budget" in ask.refused()


def test_one_part_that_needs_somebody_makes_the_answer_a_refusal(host, ask):  # noqa: F811
    """The model's own update waits for the in-use guard alone, and the copy of its projector
    has failed. The answer names what needs somebody."""
    _waiting(host)
    host.berth.loads.clear()
    needed = _other(host, "eyes")
    with new_session() as session:
        for copy in session.get(Artifact, needed).copies:
            if copy.tier.name == "ssd":
                session.delete(copy)
        job = TransferJob(op="copy", artifact_id=needed, rule="request", reason="test",
                          state=JobState.failed,
                          tier=session.scalars(select(Tier).where(Tier.name == "ssd")).one(),
                          detail="disk full")
        new = session.scalars(select(Artifact).where(
            Artifact.alias == "m", Artifact.superseded_by_id.is_(None))).one()
        session.add_all([job, Dependency(artifact_id=new.id, requires_id=needed,
                                         kind=DependencyKind.projector)])
        session.commit()
    assert "dependency eyes" in ask.refused()


def test_a_quiet_engine_is_waited_for_a_while(host, ask):  # noqa: F811
    """Up to three engine intervals after its last answer, as the Engines page counts."""
    _waiting(host)
    host.berth.loads.clear()
    with new_session() as session:
        (row,) = session.scalars(select(EngineState))
        row.seen = utcnow() - dt.timedelta(seconds=2.5 * host.settings.agents.engine_interval_s)
        session.commit()
    assert ask()[0] == 202
    with new_session() as session:
        (row,) = session.scalars(select(EngineState))
        row.seen = utcnow() - dt.timedelta(seconds=3.5 * host.settings.agents.engine_interval_s)
        session.commit()
    assert "is in use" in ask.refused()


# ------------------------------------------------------------------ listed through an update (368)
def _coming(ask, alias: str = "m") -> tuple[str, bool, bool]:
    """The listed revision, whether it is on the serving tier, and whether it has files."""
    model = ask.listed()[alias]
    return model["revision"], model["on_serving_tier"], "files" in model


@pytest.mark.parametrize("tiers", [("ssd", "flash", "archive"), ("ssd",), ("flash",)])
def test_a_model_stays_listed_and_is_held_through_its_update(world, ask, tiers):  # noqa: F811
    """From the click until the files are there, also while no copy of the newer revision is
    verified, and while the download replaces the only copy of the older one."""
    art = world.installed(*tiers)
    assert _coming(ask)[0] == R1
    seen = []
    world.hub.on_fetch = lambda: seen.append((_coming(ask), ask()[0]))
    world.update(art)
    assert (_coming(ask), ask()[0]) == ((R2, False, False), 202)      # nothing has run yet
    world.run(3)
    assert seen and set(seen) == {((R2, False, False), 202)}          # while it downloads
    assert ask()[0] == 200 and _coming(ask) == (R2, True, True)


def test_an_update_that_failed_is_listed_and_refused_with_the_reason(host, ask):  # noqa: F811
    """Somebody has to retry the download, so a request is not held. The older revision's files
    may be half replaced by then: it had a verified copy, and has none."""
    art = host.installed("flash")

    def full() -> None:
        raise OSError("disk full")

    host.hub.on_fetch = full
    host.update(art)
    host.run(1)
    with new_session() as session:
        (job,) = session.scalars(select(TransferJob).where(TransferJob.op == "download"))
        assert job.state == JobState.failed
        session.scalars(select(Copy).where(Copy.artifact_id == art)).one().state = \
            CopyState.partial
        session.commit()
        job = job.id
    assert _coming(ask) == (R2, False, False)
    reason = ask.refused()
    assert reason.startswith("its download to flash failed: ") and "disk full" in reason

    host.hub.on_fetch = None
    assert host.client.post(f"/api/jobs/{job}/retry").status_code == 200
    assert ask()[0] == 202
    host.run(3)
    assert ask()[0] == 200 and host.weights() == NEW


def test_a_model_that_was_never_here_is_not_listed(host, ask):  # noqa: F811
    """Its first download runs."""
    seen = []
    host.hub.on_fetch = lambda: seen.append(ask.listed())
    r = _download(host.client, tier_id=_tier_id(host.client, "flash"))
    assert r.status_code == 201, r.text
    assert ask.listed() == {}
    host.run(1)
    assert seen and all(models == {} for models in seen)
    assert set(ask.listed()) == {r.json()["artifact"]["alias"]}


@pytest.mark.parametrize("action", ["retire", "remove"])
def test_a_model_the_user_retired_or_removed_during_its_update_is_not_listed(
        host, ask, action):  # noqa: F811
    art = host.installed("ssd", "flash")
    new = host.update(art)
    assert set(ask.listed()) == {"m"}
    with new_session() as session:
        if action == "retire":
            session.get(Artifact, new).assigned_tier = session.scalars(
                select(Tier).where(Tier.name == "archive")).one()
        else:
            session.get(Artifact, new).removed_at = utcnow()
        session.commit()
    assert ask.listed() == {}
    assert ask()[0] == 409


def test_a_draft_stays_listed_through_its_update(host, ask):  # noqa: F811
    art = host.installed("ssd", "flash")
    big = _other(host, "big", needs=art, kind=DependencyKind.draft)
    _real_file(host, big)
    host.update(art)
    (draft,) = ask.listed()["big"]["drafts"]
    assert (draft["revision"], draft["on_serving_tier"], "file" in draft) == (R2, False, False)
    assert ask.unload("big", "m") is False
    host.run(3)
    (draft,) = ask.listed()["big"]["drafts"]
    assert draft["revision"] == R2 and "file" in draft


# ------------------------------------------------------------------ what only an unload ends (368)
def test_a_load_that_goes_on_is_said_to_be_all_that_is_waited_for(world, ask):  # noqa: F811
    """Two workloads use `m` with other load settings. The first keeps the older revision
    loaded, so nothing but its unload ends the wait of the second."""
    _waiting(world)
    for _ in range(3):
        assert ask.unload() is True
        world.run()
    world.berth.loads.clear()      # the front door unloads it, because it was told
    world.run(2)
    assert ask()[0] == 200 and world.weights() == NEW


def _agent_gone(world) -> None:  # noqa: F811
    with new_session() as session:
        for agent in session.scalars(select(Agent)):
            agent.last_ping, agent.active = utcnow() - dt.timedelta(hours=1), False
        session.commit()


def _agent_busy(world) -> None:  # noqa: F811
    """The host agent copies another model, and it runs one job at a time."""
    _archiving(_other(world, "else"))


def _agent_scans(world) -> None:  # noqa: F811
    with new_session() as session:
        session.add(Scan(tier=session.scalars(select(Tier).where(Tier.name == "flash")).one(),
                         state=ScanState.running.value, claim_id="s1",
                         agent_id=session.scalars(select(Agent.id)).one(),
                         lease_until=utcnow() + dt.timedelta(minutes=10)))
        session.commit()


def _resting(world) -> None:  # noqa: F811
    """The agent gave the job back, and it is not handed out again yet."""
    with new_session() as session:
        session.get(TransferJob, world.ssd_job()["id"]).not_before = \
            utcnow() + dt.timedelta(minutes=5)
        session.commit()


def _another(world) -> int:  # noqa: F811
    """Another host's agent, which does not run the copy."""
    return world.client.post("/api/agents", json={"name": "nas-01"}).json()["agent"]["id"]


def _another_scans(tier: str):
    def also(world) -> None:  # noqa: F811
        """The copy's own agent is idle, but a scan holds the whole tier for everybody."""
        other = _another(world)
        with new_session() as session:
            session.add(Scan(
                tier=session.scalars(select(Tier).where(Tier.name == tier)).one(),
                state=ScanState.running.value, claim_id="s1", agent_id=other,
                lease_until=utcnow() + dt.timedelta(minutes=10)))
            session.commit()
    also.__name__ = f"_another_scans_{tier}"
    return also


def _views_are_made(world) -> None:  # noqa: F811
    with new_session() as session:
        session.scalars(select(Tier).where(Tier.name == "ssd")).one().views_until = \
            utcnow() + dt.timedelta(minutes=5)
        session.commit()


def _another_uses_the_folder(world) -> None:  # noqa: F811
    """Another agent copies the older revision out of the folder that the copy writes."""
    other = _another(world)
    with new_session() as session:
        old = _older(session)
        tiers = {t.name: t for t in session.scalars(select(Tier))}
        session.add(TransferJob(
            artifact=old, tier=tiers["archive"], source_tier=tiers["ssd"], op="copy",
            rule="archive", reason="test", state=JobState.running, claim_id="c2", agent_id=other,
            lease_until=utcnow() + dt.timedelta(minutes=10)))
        session.commit()


@pytest.mark.parametrize("also", [
    _agent_gone, _agent_busy, _agent_scans, _resting, _another_scans("ssd"),
    _another_scans("flash"), _views_are_made, _another_uses_the_folder])
def test_a_model_is_not_to_be_unloaded_for_a_copy_that_could_not_run(
        host, ask, also):  # noqa: F811
    """The older revision is loaded, and the copy would not start without it either. The request
    is held as before."""
    _waiting(host)
    assert ask.unload() is True
    also(host)
    assert ask.unload() is False


@pytest.mark.parametrize("part", ["queued", "running", "in use"])
@pytest.mark.parametrize("kind", ["projector", "draft"])
def test_every_missing_part_has_to_wait_for_the_unload_alone(host, ask, kind, part):  # noqa: F811
    """`m` waits for its older revision, and so does the answer as a whole: the state of the move
    hides that another part is being copied, which needs no unload."""
    art = host.installed("ssd", "archive")
    big = _other(host, "big", needs=art, kind=DependencyKind(kind))
    _real_file(host, big)
    if part != "in use":
        _off_ssd(host, big)
    host.berth.load()
    host.watch()
    host.hub.commit(REV2)
    _check(host.client)
    _set(host.client, update="auto")
    host.run(3)
    assert "is in use" in host.ssd_job()["detail"]
    draft = "m" if kind == "draft" else None
    first = ask.unload("big", draft)
    if part == "in use":
        assert first is True
        return
    host.worker.tick()
    (job,) = _ssd_jobs(big)
    assert job.state == JobState.queued
    if part == "running":
        with new_session() as session:
            row = session.get(TransferJob, job.id)
            row.state, row.claim_id = JobState.running, "c1"
            row.agent_id = session.scalars(select(Agent.id)).one()
            row.lease_until = utcnow() + dt.timedelta(minutes=10)
            session.commit()
    assert [first, ask.unload("big", draft)] == [False, False]
    if draft:      # `big` alone waits for no unload at all
        assert ask.unload("big") is False


def test_files_a_job_is_changing_need_no_unload(host, ask):  # noqa: F811
    """The job has begun: it ends by itself, with the model unloaded already."""
    art = host.installed()
    host.update(art)
    seen = []
    host.berth.after_release = lambda alias: seen.append(ask.unload())
    host.run(3)
    assert seen and not any(seen)
    assert ask()[0] == 200 and host.weights() == NEW
