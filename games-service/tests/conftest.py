import httpx
import network_guard
import pytest
from network_guard import no_sockets  # noqa: F401  (autouse: fails a test that reached a socket)

from src.services import (
    exchange_rates,
    games,
    http,
    single_flight,
    stats,
    steam_charts,
    steam_store,
    steamspy_client,
)

# From here to the end of the process no socket reaches outside (see testkit/network_guard.py).
network_guard.install()

_RealAsyncClient = httpx.AsyncClient


def _refuse_network(request: httpx.Request) -> httpx.Response:
    raise RuntimeError(
        f"test tried to reach the network: {request.method} {request.url.host}{request.url.path}"
        " (use the mock_http fixture or patch the fetch function)"
    )


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests never talk to Steam: a request nobody mocked fails loudly instead of
    going out from the developer's IP (Steam blocks IPs that send bursts)."""
    monkeypatch.setattr(http, "_http", _RealAsyncClient(transport=httpx.MockTransport(_refuse_network)))


@pytest.fixture(autouse=True)
def no_pacing_no_cache(monkeypatch):
    """Tests neither wait for the Steam / SteamSPY pacing nor share in-memory caches."""
    monkeypatch.setattr(steamspy_client, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(steamspy_client, "_next_slot", 0.0)
    monkeypatch.setattr(steam_store, "steam_pacer", http.Pacer(0.0))
    monkeypatch.setattr(steam_store, "prices_pacer", http.Pacer(0.0))
    monkeypatch.setattr(steam_charts, "_top_games", None)
    monkeypatch.setattr(stats, "_no_data", {})
    monkeypatch.setattr(games, "_players", {})
    monkeypatch.setattr(games, "_no_store_page", {})
    monkeypatch.setattr(games, "_prices_failed", {})
    monkeypatch.setattr(exchange_rates, "_rates", None)
    monkeypatch.setattr(exchange_rates, "_failed_at", None)
    monkeypatch.setattr(single_flight, "_inflight", {})


@pytest.fixture
def mock_http(monkeypatch):
    """Route every outgoing request to a handler instead of the network.

    Usage: requests = mock_http(lambda request: httpx.Response(200, json=...))
    Returns the list of requests that were made.
    """

    def install(handler):
        requests: list[httpx.Request] = []

        def recording_handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return handler(request)

        transport = httpx.MockTransport(recording_handler)
        monkeypatch.setattr(http, "_http", _RealAsyncClient(transport=transport))
        return requests

    return install
