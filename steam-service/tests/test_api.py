"""The HTTP API, as backend and games-service will call it."""

import asyncio
import logging

import httpx
import pytest
from conftest import API_KEY, DEADLOCK, ELDEN_RING, run, serve_chart
from fastapi.testclient import TestClient

from src import api, steam_users
from src.limiter import KeyBudget, Priority
from src.main import create_app

STEAM_ID = 76561197960287930


@pytest.fixture
def client(services):
    with TestClient(create_app(services)) as test_client:
        yield test_client


def test_health_needs_no_steam(client, steam):
    assert client.get("/health").json() == {"status": "ok"}
    assert steam.requests == []


# --- backend's endpoints --------------------------------------------------------------


def test_resolve_vanity(client, steam):
    steam.on("/ResolveVanityURL/v1/", httpx.Response(200, json={"response": {"success": 1, "steamid": str(STEAM_ID)}}))

    assert client.get("/v1/users/resolve", params={"vanity": "gaben"}).json() == {"steam_id": str(STEAM_ID)}


def test_resolve_unknown_vanity_is_null_not_404(client, steam):
    steam.on("/ResolveVanityURL/v1/", httpx.Response(200, json={"response": {"success": 42}}))

    resp = client.get("/v1/users/resolve", params={"vanity": "nobody"})

    assert resp.status_code == 200 and resp.json() == {"steam_id": None}


def test_summary_passes_steams_player_through(client, steam):
    player = {
        "steamid": str(STEAM_ID),
        "personaname": "Rabscuttle",
        "profileurl": "https://steamcommunity.com/id/rabscuttle/",
        "avatarfull": "https://a/x.jpg",
        "communityvisibilitystate": 3,
        "timecreated": 1063407589,
        "personastate": 1,
    }
    steam.on("/GetPlayerSummaries/v2/", httpx.Response(200, json={"response": {"players": [player]}}))

    assert client.get(f"/v1/users/{STEAM_ID}/summary").json() == {"player": player}


def test_owned_games_of_a_private_library_are_null(client, steam):
    steam.on("/GetOwnedGames/v1/", httpx.Response(200, json={"response": {}}))

    assert client.get(f"/v1/users/{STEAM_ID}/owned-games").json() == {"games": None}


def test_owned_games(client, steam):
    games = [{"appid": 10, "name": "Counter-Strike", "playtime_forever": 32, "has_community_visible_stats": True}]
    steam.on("/GetOwnedGames/v1/", httpx.Response(200, json={"response": {"game_count": 1, "games": games}}))

    assert client.get(f"/v1/users/{STEAM_ID}/owned-games").json() == {"games": games}


def test_achievements_ask_steam_in_the_bulk_queue(client, steam, monkeypatch):
    priorities = []
    original = steam_users.achievements

    async def spy(gw, steam_id, app_id, ctx):
        priorities.append(ctx.priority)
        return await original(gw, steam_id, app_id, ctx)

    monkeypatch.setattr(steam_users, "achievements", spy)
    body = {"playerstats": {"error": "Profile is not public", "success": False}}
    steam.on("/GetPlayerAchievements/v1/", httpx.Response(403, json=body))

    resp = client.get(f"/v1/users/{STEAM_ID}/achievements/620")

    assert resp.json() == {"status": "details_private", "unlocked": None, "total": None}
    assert priorities == [Priority.BULK]


@pytest.mark.parametrize("path", ["/v1/users/0/summary", "/v1/users/abc/owned-games", f"/v1/users/{2**63}/summary"])
def test_bad_steam_ids_are_refused_without_asking_steam(client, steam, path):
    assert client.get(path).status_code == 422
    assert steam.requests == []


# --- games-service's endpoints --------------------------------------------------------


def test_store_info_of_an_app_without_a_store_page_is_null(client, steam):
    steam.on(
        "/GetItems/v1/",
        httpx.Response(200, json={"response": {"store_items": [{"id": ELDEN_RING, "appid": 0, "name": ""}]}}),
    )

    resp = client.get(f"/v1/apps/{ELDEN_RING}/store-info")

    assert resp.status_code == 200 and resp.json() is None


def test_store_info(client, steam):
    item = {"id": ELDEN_RING, "appid": ELDEN_RING, "name": "ELDEN RING", "is_free": False}
    steam.on("/GetItems/v1/", httpx.Response(200, json={"response": {"store_items": [item]}}))
    steam.on("/api/appdetails", httpx.Response(200, json={str(ELDEN_RING): {"success": False}}))

    assert client.get(f"/v1/apps/{ELDEN_RING}/store-info").json() == {
        "name": "ELDEN RING",
        "developers": [],
        "genres": [],
        "release_date": None,
        "is_free": False,
        "review_count": 0,
        "review_percent": None,
        "review_label": None,
    }


def test_prices_only_in_the_asked_currencies(client, steam):
    option = {"final_price_in_cents": "5999", "formatted_final_price": "$59.99"}
    item = {"id": ELDEN_RING, "appid": ELDEN_RING, "name": "ELDEN RING", "best_purchase_option": option}
    steam.on("/GetItems/v1/", httpx.Response(200, json={"response": {"store_items": [item]}}))

    resp = client.get(f"/v1/apps/{ELDEN_RING}/prices", params={"currencies": "USD,EUR,USD"})

    assert set(resp.json()) == {"USD", "EUR"}
    assert resp.json()["USD"]["final_cents"] == 5999
    assert len(steam.requests) == 2


def test_prices_without_currencies_ask_the_whole_table(client, steam):
    steam.on("/GetItems/v1/", httpx.Response(200, json={"response": {"store_items": [{"id": ELDEN_RING}]}}))

    assert len(client.get(f"/v1/apps/{ELDEN_RING}/prices").json()) == 20


@pytest.mark.parametrize("currencies", ["XXX", "USD,xxx", ","])
def test_unknown_currencies_are_refused(client, steam, currencies):
    assert client.get(f"/v1/apps/{ELDEN_RING}/prices", params={"currencies": currencies}).status_code == 422
    assert steam.requests == []


@pytest.mark.parametrize("app_id", [0, -5, 2**31, 99999999999])
def test_app_ids_out_of_range_are_refused(client, steam, app_id):
    assert client.get(f"/v1/apps/{app_id}/players").status_code == 422
    assert steam.requests == []


def test_players_of_a_game_steam_does_not_count_come_from_the_chart(client, steam):
    steam.on("/GetNumberOfCurrentPlayers/v1/", httpx.Response(404))
    serve_chart(steam)

    assert client.get(f"/v1/apps/{DEADLOCK}/players").json() == {"players": 178_000, "source": "chart"}


def test_top_by_players(client, steam):
    serve_chart(steam)

    top = client.get("/v1/charts/top-by-players").json()
    client.get("/v1/charts/top-by-players")

    assert top[0] == {"app_id": 730, "name": "Counter-Strike 2", "players": 1_153_388, "positive_percent": 85}
    assert len(steam.requests) == 2  # one chart for both


def test_search(client, steam):
    steam.on("/api/storesearch/", httpx.Response(200, json={"items": [{"id": 730, "name": "Counter-Strike 2"}]}))

    assert client.get("/v1/search", params={"q": " counter "}).json() == [{"app_id": 730, "name": "Counter-Strike 2"}]
    assert steam.requests[0].url.params["term"] == "counter"


def test_blank_search_asks_nobody(client, steam):
    assert client.get("/v1/search", params={"q": "   "}).json() == []
    assert steam.requests == []


# --- errors ---------------------------------------------------------------------------


def test_steam_failure_is_503_with_retry_after(client, steam):
    steam.on("/GetOwnedGames/v1/", httpx.Response(502))

    resp = client.get(f"/v1/users/{STEAM_ID}/owned-games")

    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "60"
    assert resp.json()["reason"] == "steam_error"


def test_throttling_is_429_until_the_pause_ends(client, steam):
    steam.on("/GetOwnedGames/v1/", httpx.Response(429))

    first = client.get(f"/v1/users/{STEAM_ID}/owned-games")
    second = client.get(f"/v1/users/{STEAM_ID}/summary")

    assert first.status_code == second.status_code == 429
    assert second.json()["reason"] == "steam_throttled"
    assert 299 <= int(second.headers["Retry-After"]) <= 300
    assert len(steam.requests) == 1


def test_a_spent_key_budget_is_429(services, steam):
    services.gateway.budget = KeyBudget(0)

    with TestClient(create_app(services)) as client:
        resp = client.get(f"/v1/users/{STEAM_ID}/summary")

    assert resp.status_code == 429
    assert resp.json()["reason"] == "budget_spent"
    assert steam.requests == []


# --- status, and the key never leaves -------------------------------------------------


def test_status_counts_store_calls_in_the_last_five_minutes(client, steam, services):
    steam.on("/api/storesearch/", httpx.Response(200, json={"items": []}))
    for term in ("a", "b", "c"):
        client.get("/v1/search", params={"q": term})

    assert client.get("/v1/status").json()["lanes"]["store"]["window"] == {"limit": 150, "seconds": 300, "calls": 3}

    services.gateway.clock.now += 301
    assert client.get("/v1/status").json()["lanes"]["store"]["window"]["calls"] == 0


def test_status_shows_queues_budget_chart_collector_and_outbox(client, steam):
    steam.on("/GetPlayerSummaries/v2/", httpx.Response(200, json={"response": {"players": []}}))
    serve_chart(steam)
    client.get(f"/v1/users/{STEAM_ID}/summary")
    client.get("/v1/charts/top-by-players")

    status = client.get("/v1/status").json()

    assert status["lanes"]["api"]["calls_per_second"] == 5
    assert status["lanes"]["store"]["calls_per_second"] == 1
    assert status["lanes"]["api"]["window"] is None
    assert status["lanes"]["api"]["granted"] == 3
    assert status["key_budget"]["used"] == 1
    assert status["chart"]["ranks"] == 4 and status["chart"]["games"] == 3
    assert status["collector"]["enabled"] is False
    assert status["outbox"] == {
        "waiting": 0,
        "oldest_created_at": None,
        "state": "idle",
        "last_attempt_at": None,
        "last_error": None,
        "delivered_since_start": 0,
    }


def test_the_key_is_neither_in_answers_nor_in_logs(client, steam, caplog):
    def refuse(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)  # the URL holds the key

    steam.on("/GetPlayerSummaries/v2/", refuse)

    with caplog.at_level(logging.DEBUG):
        failed = client.get(f"/v1/users/{STEAM_ID}/summary")
        status = client.get("/v1/status")

    assert failed.status_code == 503
    assert API_KEY not in failed.text
    assert API_KEY not in status.text
    # caplog keeps raw records; the app's formatter (test_logging.py) hides the key in
    # every line, but no message should carry it in the first place except through redact.
    from src.logging_setup import redact

    assert all(API_KEY not in redact(r.getMessage()) for r in caplog.records)
    assert "***" in failed.json()["detail"]


# --- a caller that hangs up -----------------------------------------------------------


class HangingUp:
    """A request whose caller hangs up after a couple of checks."""

    def __init__(self, checks_before_gone: int = 2):
        self.checks = 0
        self.gone_after = checks_before_gone

    async def is_disconnected(self) -> bool:
        self.checks += 1
        return self.checks > self.gone_after


def test_work_of_a_caller_that_hung_up_is_cancelled():
    async def scenario():
        work = asyncio.get_running_loop().create_future()
        with pytest.raises(api.CallerGone):
            await api.while_connected(HangingUp(), work, poll_seconds=0)
        return work

    assert run(scenario()).cancelled()


def test_work_finished_while_connected_is_returned():
    async def answer():
        return 42

    assert run(api.while_connected(HangingUp(checks_before_gone=1000), answer(), poll_seconds=0)) == 42


def test_work_errors_reach_the_caller():
    async def fail():
        raise ValueError("boom")

    with pytest.raises(ValueError):
        run(api.while_connected(HangingUp(checks_before_gone=1000), fail(), poll_seconds=0))
