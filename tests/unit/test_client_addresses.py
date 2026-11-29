import socket

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.core.config import Settings
from app.security.client_address import ClientAddressResolver


def request(peer, header="203.0.113.7", forwarded="198.51.100.99"):
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "client": (peer, 1234),
            "headers": [(b"x-real-ip", header.encode()), (b"x-forwarded-for", forwarded.encode())],
        }
    )


def test_spoofed_headers_from_an_untrusted_peer_are_ignored():
    resolver = ClientAddressResolver(Settings(_env_file=None))
    assert resolver.resolve(request("198.51.100.4")) == "198.51.100.4"


def test_only_the_configured_proxy_peer_can_supply_the_overwritten_real_ip(monkeypatch):
    settings = Settings(_env_file=None, trusted_proxy_hosts="frontend")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.30.0.4", 0))],
    )
    resolver = ClientAddressResolver(settings)
    assert resolver.resolve(request("172.30.0.4")) == "203.0.113.7"
    assert resolver.resolve(request("172.30.0.5")) == "172.30.0.5"


@pytest.mark.parametrize("header", ["203.0.113.7, 1.1.1.1", "not-an-ip", "x" * 100])
def test_invalid_forwarding_data_falls_back_to_the_actual_peer(header):
    resolver = ClientAddressResolver(Settings(_env_file=None, trusted_proxy_cidrs="10.0.0.0/24"))
    assert resolver.resolve(request("10.0.0.2", header)) == "10.0.0.2"


def test_dns_failure_cannot_make_arbitrary_peers_trusted(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("synthetic DNS failure")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    resolver = ClientAddressResolver(Settings(_env_file=None, trusted_proxy_hosts="frontend"))
    assert resolver.resolve(request("172.30.0.4")) == "172.30.0.4"


@pytest.mark.parametrize(
    "setting",
    [
        {"trusted_proxy_hosts": "*"},
        {"trusted_proxy_cidrs": "0.0.0.0/0"},
        {"trusted_proxy_cidrs": "::/0"},
    ],
)
def test_wildcard_proxy_trust_is_rejected(setting):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **setting)
