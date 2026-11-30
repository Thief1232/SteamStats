"""The socket-level network guard (testkit/network_guard.py) is on for this service too.

Only addresses that can never answer are used: 192.0.2.1 is TEST-NET-1 (RFC 5737), and
*.invalid never resolves (RFC 6761).
"""

import socket

import network_guard
import pytest
from conftest import run
from network_guard import NetworkBlockedError

from src import http_client


@pytest.fixture(autouse=True)
def forgive_provoked_attempts():
    """These tests reach for the network on purpose; no_sockets must not fail them for it."""
    yield
    network_guard.acknowledge()


def test_sockets_are_blocked():
    with pytest.raises(NetworkBlockedError), socket.socket() as sock:
        sock.connect(("192.0.2.1", 80))


def test_name_resolution_is_blocked():
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("api.steam.invalid", 443)


def test_a_client_nobody_mocked_cannot_reach_steam():
    async def call():
        async with http_client.new_client() as client:
            await client.get("https://api.steampowered.com/ISteamWebAPIUtil/GetServerInfo/v1/")

    with pytest.raises(RuntimeError, match="tried to reach the network"):
        run(call())
