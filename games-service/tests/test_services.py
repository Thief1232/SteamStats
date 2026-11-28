import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.services import stats, steam_charts, steam_search, steam_store, steamspy_client
from src.services.http import UpstreamError
from src.services.cache import TTL, is_stale
from src.services.stats import parse_owners


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0 .. 20,000", (0, 20_000)),
        ("1,000,000 .. 2,000,000", (1_000_000, 2_000_000)),
        ("50,000,000 .. 100,000,000", (50_000_000, 100_000_000)),
    ],
)
def test_parse_owners(raw, expected):
    assert parse_owners(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "unknown", "1,000 .. many", "1 .. 2 .. 3"])
def test_parse_owners_unexpected_value_gives_none(raw):
    assert parse_owners(raw) == (None, None)


def test_cache_ttl():
    now = datetime.now(timezone.utc)
    assert not is_stale(now - TTL + timedelta(minutes=1))
    assert is_stale(now - TTL - timedelta(minutes=1))


def test_fetch_all_stats_returns_data(mock_http):
    payload = {"appid": 730, "name": "Counter-Strike 2", "owners": "0 .. 20,000"}
    requests = mock_http(lambda r: httpx.Response(200, json=payload))

    assert run(steamspy_client.fetch_all_stats(730)) == payload
    assert requests[0].url.params["request"] == "appdetails"
    assert requests[0].url.params["appid"] == "730"


def test_fetch_all_stats_unknown_app_returns_none(mock_http):
    # SteamSPY answers unknown app ids with an object whose name is empty.
    mock_http(lambda r: httpx.Response(200, json={"appid": 999999999, "name": ""}))

    assert run(steamspy_client.fetch_all_stats(999999999)) is None


def _review(percent, count=1000):
    return {"summary_filtered": {"review_count": count, "percent_positive": percent}}


CHART = [
    {"rank": 1, "appid": 730, "concurrent_in_game": 1_153_388, "peak_in_game": 1_281_718},
    {"rank": 2, "appid": 570, "concurrent_in_game": 853_696, "peak_in_game": 865_927},
    {"rank": 3, "appid": 999, "concurrent_in_game": 5_000, "peak_in_game": 6_000},
    {"rank": 4, "appid": 4262460, "concurrent_in_game": 416_870, "peak_in_game": 500_000},
]
STORE_ITEMS = [
    # The store answers in its own order, not the chart's.
    {"id": 570, "appid": 570, "name": "Dota 2", "reviews": _review(82)},
    {"id": 730, "appid": 730, "name": "Counter-Strike 2", "reviews": _review(85)},
    # No store page: how Steam really answers it (seen live), no name and appid 0.
    {"item_type": 0, "id": 999, "success": 15, "visible": False, "name": "", "appid": 0},
    {"id": 4262460, "appid": 4262460, "name": "ROB RUN", "reviews": _review(0, count=0)},
]


def chart_handler(chart=CHART, items=STORE_ITEMS):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/GetGamesByConcurrentPlayers/v1/"):
            return httpx.Response(200, json={"response": {"last_update": 1, "ranks": chart}})
        if request.url.path.endswith("/GetItems/v1/"):
            return httpx.Response(200, json={"response": {"store_items": items}})
        return httpx.Response(404)

    return handler


def test_top_games_come_from_steam_chart_in_rank_order(mock_http):
    requests = mock_http(chart_handler())

    games = run(steam_charts.get_top_games())

    assert games == [
        {"app_id": 730, "name": "Counter-Strike 2", "players": 1_153_388, "positive_percent": 85},
        {"app_id": 570, "name": "Dota 2", "players": 853_696, "positive_percent": 82},
        # 999 has no store name and is left out; ROB RUN has no reviews yet.
        {"app_id": 4262460, "name": "ROB RUN", "players": 416_870, "positive_percent": None},
    ]
    asked = json.loads(requests[1].url.params["input_json"])
    assert [i["appid"] for i in asked["ids"]] == [730, 570, 999, 4262460]
    assert asked["data_request"] == {"include_reviews": True}


def test_top_games_http_error_is_upstream_error(mock_http):
    mock_http(lambda r: httpx.Response(503))

    with pytest.raises(UpstreamError):
        run(steam_charts.get_top_games())


def test_top_games_unexpected_answer_is_upstream_error(mock_http):
    mock_http(lambda r: httpx.Response(200, json={"response": {}}))

    with pytest.raises(UpstreamError):
        run(steam_charts.get_top_games())


def test_top_games_are_cached(mock_http):
    requests = mock_http(chart_handler())

    run(steam_charts.get_top_games())
    run(steam_charts.get_top_games())

    assert len(requests) == 2  # the chart and the store names, once


def test_stale_top_games_are_served_when_steam_fails(mock_http, monkeypatch):
    mock_http(chart_handler())
    run(steam_charts.get_top_games())
    monkeypatch.setattr(steam_charts, "TOP_GAMES_TTL_SECONDS", 0)
    mock_http(lambda r: httpx.Response(503))

    assert [g["app_id"] for g in run(steam_charts.get_top_games())] == [730, 570, 4262460]


def test_steamspy_requests_are_spaced_out(monkeypatch):
    monkeypatch.setattr(steamspy_client, "MIN_INTERVAL", 0.05)

    async def three_slots():
        start = asyncio.get_running_loop().time()
        await asyncio.gather(*(steamspy_client._wait_for_slot() for _ in range(3)))
        return asyncio.get_running_loop().time() - start

    assert 0.08 <= run(three_slots()) < 0.5


def test_search_games_maps_store_results(mock_http):
    requests = mock_http(
        lambda r: httpx.Response(
            200,
            json={"total": 1, "items": [{"id": 730, "name": "Counter-Strike 2", "type": "app"}]},
        )
    )

    assert run(steam_search.search_games("counter")) == [
        {"app_id": 730, "name": "Counter-Strike 2"}
    ]
    assert requests[0].url.params["term"] == "counter"


def test_search_goes_through_the_steam_queue(mock_http, monkeypatch):
    waits = []

    class CountingPacer:
        async def wait(self):
            waits.append(1)

    monkeypatch.setattr(steam_store, "steam_pacer", CountingPacer())
    mock_http(lambda r: httpx.Response(200, json={"total": 0}))

    run(steam_search.search_games("counter"))

    assert len(waits) == 1


def test_search_games_no_items(mock_http):
    mock_http(lambda r: httpx.Response(200, json={"total": 0}))

    assert run(steam_search.search_games("zzzz")) == []


def test_unmocked_request_fails_instead_of_reaching_steamspy():
    # The autouse no_network fixture (conftest.py) is what makes this raise.
    with pytest.raises(RuntimeError, match="tried to reach the network"):
        run(steamspy_client.fetch_all_stats(730))


class _NoRows:
    """Stands in for src.db.queries: an empty game_stats table."""

    async def get_game_stats(self, session, app_id):
        return None


def test_app_without_steamspy_data_is_not_asked_about_again(mock_http, monkeypatch):
    monkeypatch.setattr(stats.queries, "get_game_stats", _NoRows().get_game_stats)
    requests = mock_http(lambda r: httpx.Response(200, json={"appid": 1, "name": ""}))

    assert run(stats.get_or_refresh_stats(None, 1)) is None
    assert run(stats.get_or_refresh_stats(None, 1)) is None

    assert len(requests) == 1  # the second view used the remembered "no data"
