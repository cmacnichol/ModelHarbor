"""What ModelHarbor reads from ModelKnots: the latest results for a model's page, and which
requests were tests and so no use. ModelKnots is a small stand-in with the same answers."""

from __future__ import annotations

import datetime as dt
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from test_automation import _add, _jobs, _set, env  # noqa: F401  (a fixture)

from modelharbor.catalog.models import Artifact, UsageEvent, UsageHour, utcnow
from modelharbor.config import ModelKnotsConfig
from modelharbor.db import new_session
from modelharbor.tiers import engines

TOKEN = "a-token-that-only-reads"
HOUR = dt.timedelta(hours=1)


@dataclass
class FakeModelKnots:
    results: list[dict] = field(default_factory=list)
    tests: list[dict] = field(default_factory=list)
    status: int = 200
    asked: list[str] = field(default_factory=list)

    def answer(self, path: str, shown: str | None) -> tuple[int, object]:
        self.asked.append(path)
        if shown != f"Bearer {TOKEN}":
            return 401, {"error": "a token or a login is needed"}
        if self.status != 200:
            return self.status, {"error": "the results cannot be read"}
        return 200, {"/api/latest": {"results": self.results},
                     "/api/tests": {"tests": self.tests}}[urlsplit(path).path]

    def test(self, alias: str = "m", requests: int = 5, started: dt.datetime | None = None,
             ended: dt.datetime | None = None, going_on: bool = False, **other) -> dict:
        started = started or utcnow() - dt.timedelta(minutes=3)
        ended = None if going_on else ended or started + dt.timedelta(minutes=2)
        self.tests.append({
            "model": alias, "alias": alias, "source_repository": f"org/{alias}",
            "revision": "a" * 40, "started": started.isoformat(),
            "ended": ended and ended.isoformat(), "requests": requests} | other)
        return self.tests[-1]


@pytest.fixture
def knots(env, monkeypatch):  # noqa: F811
    """A ModelKnots that this ModelHarbor is set up with."""
    fake = FakeModelKnots()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = fake.answer(self.path, self.headers.get("Authorization"))
            sent = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(sent)))
            self.end_headers()
            self.wfile.write(sent)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("MODELHARBOR_MODELKNOTS_TOKEN", TOKEN)
    client, worker, _ = env
    client.app.state.settings.modelknots = worker.settings.modelknots = ModelKnotsConfig(
        url=f"http://127.0.0.1:{server.server_port}/", ui_url="https://knots.example.lan")
    yield fake
    server.shutdown()
    server.server_close()


def _use(alias: str, requests: int, at: dt.datetime | None = None, engine: str = "omlx") -> None:
    """As an agent's report counts it, which cannot tell a test from any other request."""
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.alias == alias)).one()
        engines.add_usage(session, art, engine, "ai-01", at or utcnow(), requests=requests)
        session.commit()


def _view(client, alias: str = "m") -> dict:
    return next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)


def _hour(at: dt.datetime) -> dt.datetime:
    return at.replace(minute=0, second=0, microsecond=0)


# ------------------------------------------------------------------ tests are no use
def test_a_test_does_not_make_a_model_wanted(env, knots):  # noqa: F811
    client, worker, _ = env
    _set(client, demand="propose", demand_uses=1)
    art = _add("m")
    knots.test(requests=5)
    _use("m", 5)
    worker.tick()
    assert _jobs(client) == []
    shown = _view(client)
    assert shown["requests_30d"] == 0 and shown["last_used"] is None
    usage = client.get(f"/api/catalog/artifacts/{art}/usage").json()
    assert usage["tests"] == 5 and sum(usage["by_hour"]) == 0
    assert sum(day["requests"] for day in usage["by_day"]) == 0

    _use("m", 1)   # somebody else, a moment later
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "demand", "proposed")]
    shown = _view(client)
    assert shown["requests_30d"] == 1 and shown["last_used"]


def test_the_housekeeping_thread_leaves_tests_out_too(env, knots):  # noqa: F811
    client, worker, _ = env
    _set(client, demand="propose", demand_uses=1)
    _add("m")
    knots.test(requests=5)
    _use("m", 5)
    worker._housekeep()   # what the running service does; tick() is for tests
    assert _jobs(client) == [] and _view(client)["requests_30d"] == 0


def test_without_a_modelknots_every_request_counts(env):  # noqa: F811
    client, worker, _ = env
    _add("m")
    _use("m", 5)
    worker.tick()
    assert _view(client)["requests_30d"] == 5
    assert _jobs(client) == [("copy", "m", "ssd", "demand", "proposed")]


def test_a_test_that_is_going_on_is_no_use_before_its_number_is_known(env, knots):  # noqa: F811
    client, worker, _ = env
    _add("m")
    test = knots.test(requests=1, going_on=True)
    _use("m", 2)
    worker.tick()
    assert _jobs(client) == [] and _view(client)["requests_30d"] == 0
    test |= {"requests": 5, "ended": utcnow().isoformat()}
    _use("m", 4)   # with one that was not the test's
    worker.tick()
    assert _view(client)["requests_30d"] == 1


def test_a_count_that_arrives_after_the_test_is_left_out_too(env, knots):  # noqa: F811
    client, worker, _ = env
    _add("m")
    knots.test(requests=5)
    worker.tick()
    _use("m", 5)
    worker.tick()
    assert _view(client)["requests_30d"] == 0 and _view(client)["last_used"] is None


def test_the_time_of_the_last_use_is_that_before_the_test(env, knots):  # noqa: F811
    client, worker, _ = env
    art = _add("m")
    before = utcnow() - dt.timedelta(days=20)
    _use("m", 3, before)
    knots.test()
    _use("m", 5)
    worker.tick()
    assert dt.datetime.fromisoformat(_view(client)["last_used"]) == _hour(before)
    # A use that a client has reported is as good as one that an engine has counted.
    event = utcnow() - dt.timedelta(days=2)
    with new_session() as session:
        session.add(UsageEvent(artifact_id=art, engine="gateway", at=event))
        session.commit()
    worker.tick()
    assert dt.datetime.fromisoformat(_view(client)["last_used"]) == event


def test_a_use_in_the_hour_of_the_test_keeps_its_exact_time(env, knots):  # noqa: F811
    client, worker, _ = env
    _add("m")
    now = utcnow()
    knots.test(requests=2, started=now, ended=now)
    _use("m", 3, now)
    worker.tick()
    assert dt.datetime.fromisoformat(_view(client)["last_used"]) == now


def test_a_test_over_two_hours_and_two_engines_is_left_out_once(env, knots):  # noqa: F811
    client, worker, _ = env
    art = _add("m")
    hour = _hour(utcnow()) - 5 * HOUR
    knots.test(requests=6, started=hour + 0.9 * HOUR, ended=hour + 1.1 * HOUR)
    _use("m", 7, hour - HOUR)
    _use("m", 2, hour)
    _use("m", 3, hour + HOUR)
    _use("m", 4, hour + HOUR, engine="llama")
    _use("m", 8, hour + 2 * HOUR)
    worker.tick()
    worker.tick()   # it works out the same again
    with new_session() as session:
        rows = session.scalars(select(UsageHour).where(UsageHour.artifact_id == art)
                               .order_by(UsageHour.hour, UsageHour.id)).all()
        assert [(r.requests, r.tests) for r in rows] == [(7, 0), (2, 2), (3, 3), (4, 1), (8, 0)]


def test_a_count_after_the_full_hour_is_still_that_of_the_test(env, knots):  # noqa: F811
    client, worker, _ = env
    _add("m")
    hour = _hour(utcnow())
    knots.test(requests=2, started=hour - 5 * HOUR / 60, ended=hour - HOUR / 60)
    _use("m", 2, hour)
    worker.tick()
    assert _view(client)["requests_30d"] == 0


def test_an_estimate_below_the_number_of_tests_leaves_other_hours_alone(env, knots):  # noqa: F811
    """An engine without a request counter counts at most one for each report."""
    client, worker, _ = env
    _add("m")
    hour = _hour(utcnow()) - 5 * HOUR
    knots.test(requests=9, started=hour, ended=hour + 0.5 * HOUR)
    _use("m", 3, hour)
    _use("m", 2, hour + 3 * HOUR)
    worker.tick()
    assert _view(client)["requests_30d"] == 2


@pytest.mark.parametrize("other", [
    {"revision": "b" * 40}, {"source_repository": "someone/m"}, {"alias": "n"}, {"alias": None},
])
def test_only_tests_of_that_exact_artifact_are_left_out(env, knots, other):  # noqa: F811
    client, worker, _ = env
    _add("m")
    knots.test(**other)
    _use("m", 5)
    worker.tick()
    assert _view(client)["requests_30d"] == 5


def test_what_was_left_out_stays_so_when_modelknots_is_away(
        env, knots, caplog):  # noqa: F811
    client, worker, _ = env
    _add("m")
    knots.test()
    _use("m", 5)
    worker.tick()
    knots.status = 503
    _use("m", 1)
    worker.tick()
    worker.tick()
    assert _view(client)["requests_30d"] == 1
    said = [r.getMessage() for r in caplog.records if r.name == "modelharbor.modelknots"]
    assert said == ["the requests of ModelKnots' tests count as use for now: "
                    "ModelKnots answered with status 503"]
    knots.status, knots.tests = 200, []
    worker.tick()
    assert _view(client)["requests_30d"] == 1


# ------------------------------------------------------------------ the latest results
def _result(**other) -> dict:
    return {
        "run": 7, "series": "x", "provider": "studio", "model": "m-4bit", "preset": "default",
        "engine": "oMLX", "engine_version": "0.8.9", "source_repository": "org/m",
        "quantization": "4bit", "revision": "a" * 40, "prompt": "night.txt",
        "output_tokens": 512, "prompt_tokens": 1000, "samples": "valid", "samples_used": 3,
        "prompt_tokens_per_s": 2000.0, "generation_tokens_per_s": 51.1,
        "time_to_first_token_s": 0.5, "load_s": 1.5, "end_to_end_s": 3.3,
        "started": "2026-12-25T10:00:00+00:00", "load_from_memory": False,
        "end_to_end_is_incomplete": False, "url": "/runs/7",
        "series_url": "/series?test=7%2Fm-4bit",
    } | other


def test_the_results_of_a_models_repositories_link_to_modelknots(env, knots):  # noqa: F811
    client, *_ = env
    knots.results = [_result(), _result(source_repository="Org/M-GGUF", run=6, url="/runs/6"),
                     _result(source_repository="org/other"), _result(source_repository=None)]
    answer = client.get("/api/results", params={"repo": ["org/m", "org/m-gguf"]}).json()
    assert answer["url"] == "https://knots.example.lan" and answer["problem"] is None
    first, second = answer["results"]
    assert first["url"] == "https://knots.example.lan/runs/7"
    assert first["series_url"] == "https://knots.example.lan/series?test=7%2Fm-4bit"
    assert second["url"] == "https://knots.example.lan/runs/6"
    assert first["generation_tokens_per_s"] == 51.1 and first["samples"] == "valid"
    assert TOKEN not in json.dumps(answer)


def test_a_part_that_was_not_measured_stays_unset(env, knots):  # noqa: F811
    client, *_ = env
    nothing = dict.fromkeys(["load_s", "load_from_memory", "end_to_end_s", "engine_version",
                             "end_to_end_is_incomplete", "generation_tokens_per_s", "samples"])
    knots.results = [_result(**nothing, something_new=1)]
    [result] = client.get("/api/results", params={"repo": "org/m"}).json()["results"]
    assert all(result[name] is None for name in nothing)


def test_a_link_never_leads_to_another_site(env, knots):  # noqa: F811
    client, *_ = env
    knots.results = [_result(url="//elsewhere.example.lan/x", series_url="javascript:alert(1)")]
    [result] = client.get("/api/results", params={"repo": "org/m"}).json()["results"]
    assert result["url"].startswith("https://knots.example.lan/")
    assert result["series_url"].startswith("https://knots.example.lan/")


def test_without_a_modelknots_there_are_no_results(env):  # noqa: F811
    client, *_ = env
    answer = client.get("/api/results", params={"repo": "org/m"})
    assert answer.json() == {"url": None, "problem": None, "results": []}
    assert client.get("/api/results").status_code == 422


@pytest.mark.parametrize(("change", "why"), [
    (lambda knots, patch: setattr(knots, "status", 503), "status 503"),
    (lambda knots, patch: patch.setenv("MODELHARBOR_MODELKNOTS_TOKEN", "x"), "refused the token"),
    (lambda knots, patch: patch.delenv("MODELHARBOR_MODELKNOTS_TOKEN"), "refused the token"),
    (lambda knots, patch: knots.results.append({"run": "?"}), "does not understand"),
])
def test_the_page_says_why_there_are_no_results(
        env, knots, monkeypatch, change, why):  # noqa: F811
    client, *_ = env
    change(knots, monkeypatch)
    answer = client.get("/api/results", params={"repo": "org/m"}).json()
    assert why in answer["problem"] and answer["results"] == []


def test_a_modelknots_that_is_not_there_is_named(env):  # noqa: F811
    client, worker, _ = env
    client.app.state.settings.modelknots = ModelKnotsConfig(url="http://127.0.0.1:9", timeout_s=1)
    answer = client.get("/api/results", params={"repo": "org/m"}).json()
    assert "did not answer" in answer["problem"] and answer["url"] == "http://127.0.0.1:9"


@pytest.mark.parametrize("url", [
    "knots.example.lan:8642", "ftp://knots.example.lan", "http://", "http://user:x@knots.lan",
    "http://knots.example.lan?x=1",
])
def test_an_address_that_cannot_be_one_is_refused(url):
    with pytest.raises(ValidationError, match="http://host:port"):
        ModelKnotsConfig(url=url)
