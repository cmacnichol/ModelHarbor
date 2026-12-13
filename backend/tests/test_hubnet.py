"""The address-family check for requests to the source (issue 96)."""

from __future__ import annotations

import socket

import httpx2
import pytest

from modelharbor.agent import hubnet
from modelharbor.agent.hubnet import FamilyFallback
from modelharbor.sources.base import SourceUnavailable
from modelharbor.sources.huggingface import source_error

V6 = (socket.AF_INET6, ("2001:db8::1", 443, 0, 0))
V6B = (socket.AF_INET6, ("2001:db8::2", 443, 0, 0))
V4 = (socket.AF_INET, ("192.0.2.1", 443))
V4B = (socket.AF_INET, ("192.0.2.2", 443))


class Net:
    """A stand-in network: which addresses a name has, and which families connect."""

    def __init__(self, addresses, up=()):
        self.addresses, self.up = list(addresses), set(up)
        self.probes: list[tuple] = []
        self.now = 0.0

    def resolve(self, host, port):
        if not self.addresses:
            raise socket.gaierror("no such host")
        return self.addresses

    def connect(self, address, timeout):
        self.probes.append((address[0], timeout))
        return address[0] in self.up or address in self.up

    def clock(self):
        return self.now


def transports(net: Net):
    used: list[str] = []

    def named(name):
        def handler(request):
            used.append(name)
            return httpx2.Response(200, text=name)
        return httpx2.MockTransport(handler)

    t = FamilyFallback(named("default"), named("ipv4"), resolve=net.resolve,
                       connect=net.connect, clock=net.clock)
    return httpx2.Client(transport=t), used


def test_ipv6_that_does_not_connect_falls_back_to_ipv4(caplog):
    net = Net([V6, V4], up={socket.AF_INET})
    client, used = transports(net)
    with caplog.at_level("WARNING"):
        assert client.get("https://hub.example.test/api/models").text == "ipv4"
        client.get("https://hub.example.test/api/models/x")
    assert used == ["ipv4", "ipv4"]
    # One test connection per family, each bounded, and only for the first request.
    assert net.probes == [(socket.AF_INET6, hubnet.PROBE_S), (socket.AF_INET, hubnet.PROBE_S)]
    assert [r.message for r in caplog.records].count(
        "hub.example.test does not connect over IPv6 from this machine; using IPv4 for it "
        "(checked again in 10 minutes)") == 1


def test_working_ipv6_keeps_the_default_transport():
    net = Net([V6, V4], up={socket.AF_INET6, socket.AF_INET})
    client, used = transports(net)
    client.get("https://hub.example.test/")
    client.get("https://hub.example.test/")
    assert used == ["default", "default"]
    assert net.probes == [(socket.AF_INET6, hubnet.PROBE_S)]


@pytest.mark.parametrize("addresses", [[V4], [V6]])
def test_a_host_with_one_family_is_not_probed(addresses):
    net = Net(addresses)
    client, used = transports(net)
    client.get("https://hub.example.test/")
    assert used == ["default"] and net.probes == []


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000/", "http://[::1]:8000/"])
def test_an_address_is_not_resolved_or_probed(url):
    net = Net([])
    client, used = transports(net)
    client.get(url)
    assert used == ["default"] and net.probes == []


def test_a_name_that_does_not_resolve_is_left_to_the_request():
    net = Net([])
    client, used = transports(net)
    client.get("https://hub.example.test/")
    assert used == ["default"]


def test_neither_family_connecting_fails_at_once_with_a_reason():
    net = Net([V6, V4])
    client, used = transports(net)
    with pytest.raises(httpx2.ConnectError) as e:
        client.get("https://hub.example.test/api/models")
    assert str(e.value) == ("could not connect to hub.example.test over IPv6 or IPv4 "
                            "(2 addresses tried, 3 seconds each)")
    assert used == []
    # The Discover page and a download's reason get it as the source being unavailable.
    mapped = source_error(e.value, None, None)
    assert isinstance(mapped, SourceUnavailable)
    assert "could not connect to hub.example.test over IPv6 or IPv4" in str(mapped)
    # Nothing is remembered: the next request checks again.
    net.up = {socket.AF_INET}
    assert client.get("https://hub.example.test/").text == "ipv4"


def test_one_address_that_is_down_does_not_make_the_host_down():
    # The first address of each family is down; a later IPv4 one connects.
    net = Net([V6, V6B, V4, V4B], up={V4B})
    client, used = transports(net)
    assert client.get("https://hub.example.test/").text == "ipv4"
    assert [p[0] for p in net.probes] == [socket.AF_INET6, socket.AF_INET6,
                                          socket.AF_INET, socket.AF_INET]
    # A later IPv6 address that connects keeps the default transport.
    net = Net([V6, V6B, V4], up={V6B})
    client, used = transports(net)
    assert client.get("https://hub.example.test/").text == "default"


def test_the_number_of_test_connections_is_bounded():
    many6 = [(socket.AF_INET6, (f"2001:db8::{i}", 443, 0, 0)) for i in range(1, 9)]
    many4 = [(socket.AF_INET, (f"192.0.2.{i}", 443)) for i in range(1, 9)]
    net = Net(many6 + many4)
    client, _ = transports(net)
    with pytest.raises(httpx2.ConnectError, match="6 addresses tried"):
        client.get("https://hub.example.test/")
    assert len(net.probes) == hubnet.PROBE_V6 + hubnet.PROBE_V4


def test_the_answer_expires_and_ipv6_is_used_again_once_it_connects():
    net = Net([V6, V4], up={socket.AF_INET})
    client, used = transports(net)
    client.get("https://hub.example.test/")
    net.up = {socket.AF_INET6, socket.AF_INET}
    net.now = hubnet.REMEMBER_S - 1
    client.get("https://hub.example.test/")
    net.now = hubnet.REMEMBER_S + 1
    client.get("https://hub.example.test/")
    assert used == ["ipv4", "ipv4", "default"]


def test_hosts_and_ports_are_remembered_apart():
    net = Net([V6, V4], up={socket.AF_INET})
    client, used = transports(net)
    client.get("https://hub.example.test/")
    net.up = {socket.AF_INET6, socket.AF_INET}
    client.get("https://cdn.example.test/")
    client.get("https://HUB.example.test/")
    assert used == ["ipv4", "default", "ipv4"]


def test_the_hub_client_uses_the_check_and_bounds_the_connect(monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY",
                 "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    c = hubnet.client()
    try:
        assert isinstance(c._transport, FamilyFallback)
        assert c.timeout.connect == hubnet.CONNECT_S
        assert c.follow_redirects
        assert c._transport_for_url(httpx2.URL("https://hub.example.test/")) is c._transport
    finally:
        c.close()


def test_a_proxy_from_the_environment_still_carries_the_request(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    monkeypatch.setenv("NO_PROXY", "direct.example.test")
    c = hubnet.client()
    try:
        proxied = c._transport_for_url(httpx2.URL("https://hub.example.test/api/models"))
        assert proxied is not c._transport and not isinstance(proxied, FamilyFallback)
        # A host the environment exempts goes direct, through the check.
        direct = c._transport_for_url(httpx2.URL("https://direct.example.test/"))
        assert direct is c._transport and isinstance(direct, FamilyFallback)
    finally:
        c.close()


def test_install_makes_huggingface_hub_use_it(monkeypatch):
    from huggingface_hub.utils import _http

    seen = []
    monkeypatch.setattr(hubnet, "_installed", False)
    monkeypatch.setattr("huggingface_hub.set_client_factory", seen.append)
    hubnet.install()
    hubnet.install()
    assert seen == [hubnet.client]
    assert _http is not None
