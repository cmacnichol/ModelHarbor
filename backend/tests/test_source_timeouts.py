"""Requests to a source that does not answer (issue 313; docs/model-browser.md, "Reaching
the source"). The real Hugging Face source against a stand-in on this machine that accepts
the connection and says nothing, with the timeouts made short. Nothing here calls Hugging
Face."""

from __future__ import annotations

import hashlib
import time

import httpx2
import pytest
from source_stand_in import PROXIES, standing_in

from modelharbor.agent import hubnet
from modelharbor.agent.fetch import hf_fetcher
from modelharbor.sources.base import SourceError, SourceUnavailable
from modelharbor.sources.huggingface import HuggingFaceSource

READ_S = 0.4
REV = "a" * 40


@pytest.fixture
def stand_in(monkeypatch):
    monkeypatch.setattr(hubnet, "READ_S", READ_S)
    with standing_in(monkeypatch) as server:
        yield server


READS = pytest.mark.parametrize("read", [
    lambda s: s.repo_detail("org/m"),
    lambda s: s.detail("org/m"),
    lambda s: s.search("m"),
    lambda s: s.search("m", kind="embedding"),
    lambda s: s.revisions("org/m", 5),
    lambda s: s.revisions("org/m"),
], ids=["repo-detail", "detail", "search", "typed-search", "commits", "all-commits"])


def _fails(source: HuggingFaceSource, read) -> tuple[SourceError, float]:
    began = time.monotonic()
    with pytest.raises(SourceError) as e:
        read(source)
    return e.value, time.monotonic() - began


# ------------------------------------------------------------------ the read timeout
@READS
def test_a_source_that_says_nothing_times_out_after_one_try(stand_in, read):
    error, took = _fails(HuggingFaceSource(endpoint=stand_in.url), read)
    # Not an answer about the repository: neither missing nor gated.
    assert type(error) is SourceUnavailable
    assert "did not answer" in str(error) and "timed out" in str(error)
    assert took < READ_S + 3
    assert len(stand_in.paths) == len(set(stand_in.paths))   # none of them sent again


def test_a_search_that_times_out_sends_one_request(stand_in):
    _fails(HuggingFaceSource(endpoint=stand_in.url), lambda s: s.search("m"))
    assert len(stand_in.paths) == 1


def test_an_answer_that_stops_half_way_times_out_too(stand_in):
    stand_in.answer = stand_in.half
    error, took = _fails(HuggingFaceSource(endpoint=stand_in.url), lambda s: s.search("m"))
    assert "timed out" in str(error) and took < READ_S + 3
    assert len(stand_in.paths) == 1


@READS
def test_both_timeouts_apply_through_a_proxy(stand_in, monkeypatch, read):
    # The stand-in is the proxy: a plain-HTTP request is sent to it whole.
    monkeypatch.setenv("HTTP_PROXY", stand_in.url)
    error, took = _fails(HuggingFaceSource(endpoint="http://hub.example.test"), read)
    assert type(error) is SourceUnavailable and "timed out" in str(error)
    assert took < READ_S + 3
    assert stand_in.paths and all(p.startswith("http://hub.example.test/api/models")
                                  for p in stand_in.paths)
    assert len(stand_in.paths) == len(set(stand_in.paths))


# ------------------------------------------------------------------ which timeouts a request has
def _client(monkeypatch, handler, *, proxied: bool) -> httpx2.Client:
    """The client `huggingface_hub` gets, its network replaced by `handler`: the direct
    route, or the route of a proxy from the environment."""
    for name in PROXIES:
        monkeypatch.delenv(name, raising=False)
    if proxied:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    c = hubnet.client()
    if proxied:
        assert c._mounts
        c._mounts = {k: httpx2.MockTransport(handler) for k in c._mounts}
    else:
        c._transport = httpx2.MockTransport(handler)
    return c


ROUTES = pytest.mark.parametrize("proxied", [False, True], ids=["direct", "proxy"])
URL = "https://hub.example.test/api/models"


@ROUTES
def test_a_request_that_names_no_timeout_gets_both(monkeypatch, proxied):
    seen: list[dict] = []

    def handler(request):
        seen.append(dict(request.extensions["timeout"]))
        if request.url.path == "/moved":
            return httpx2.Response(302, headers={"Location": URL})
        return httpx2.Response(200, json=[])

    with _client(monkeypatch, handler, proxied=proxied) as c:
        c.get(URL, timeout=None)          # how huggingface_hub sends a metadata request
        c.get(URL)
        c.get("https://hub.example.test/moved", timeout=None)
    assert [(t["connect"], t["read"]) for t in seen] == [(10.0, 30.0)] * 4


@ROUTES
def test_a_request_that_names_a_timeout_keeps_it(monkeypatch, proxied):
    seen: list[dict] = []

    def handler(request):
        seen.append(dict(request.extensions["timeout"]))
        raise httpx2.ReadTimeout("The read operation timed out", request=request)

    with _client(monkeypatch, handler, proxied=proxied) as c, \
            pytest.raises(httpx2.ReadTimeout):   # its own error, which the library repeats
        c.get(URL, timeout=4)
    assert (seen[0]["connect"], seen[0]["read"]) == (4, 4)


@ROUTES
def test_no_connection_in_time_says_so(monkeypatch, proxied):
    def handler(request):
        raise httpx2.ConnectTimeout("timed out", request=request)

    with _client(monkeypatch, handler, proxied=proxied) as c, \
            pytest.raises(hubnet.SourceTimeout, match="timed out.*no connection.*10 seconds"):
        c.get(URL, timeout=None)


def test_the_token_of_a_download_is_still_asked_for_again(monkeypatch):
    # The one request of a download that names no timeout carries the client's default. It
    # keeps the library's own error, so that a slow answer does not end the download.
    def handler(request):
        raise httpx2.ReadTimeout("The read operation timed out", request=request)

    with _client(monkeypatch, handler, proxied=False) as c, pytest.raises(httpx2.ReadTimeout):
        c.get(URL)


# ------------------------------------------------------------------ repeats that stay
def test_a_search_is_still_repeated_after_a_server_error(stand_in):
    stand_in.answer = lambda handler: stand_in.send_json(
        handler, [], 503 if len(stand_in.paths) == 1 else 200)
    assert HuggingFaceSource(endpoint=stand_in.url).search("m") == []
    assert len(stand_in.paths) == 2


# ------------------------------------------------------------------ downloads
def test_a_download_longer_than_the_read_timeout_is_not_cut_off(stand_in, tmp_path):
    data = b"w" * 8 * 1024

    def drip(handler):
        """The file in eight parts, each well inside the read timeout, all of them longer."""
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("ETag", f'"{hashlib.sha256(data).hexdigest()}"')
        handler.send_header("X-Repo-Commit", REV)
        handler.end_headers()
        if handler.command == "HEAD":
            return
        for at in range(0, len(data), 1024):
            time.sleep(READ_S / 4)
            handler.wfile.write(data[at:at + 1024])
            handler.wfile.flush()

    stand_in.answer = drip
    got: list[int] = []
    began = time.monotonic()
    hf_fetcher(stand_in.url, None)("org/m", REV, "model.safetensors", tmp_path, got.append)
    assert time.monotonic() - began > READ_S
    assert (tmp_path / "model.safetensors").read_bytes() == data and sum(got) == len(data)
