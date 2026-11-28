"""The game page: store info, players, prices and SteamSPY stats, all without network."""

import asyncio
import json
import logging
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routers import router
from src.db import queries
from src.db.connection import get_session
from src.services import exchange_rates, games, steam_charts, steam_store
from src.services.http import Pacer, UpstreamError
from src.services.single_flight import single_flight

ELDEN_RING = 1245620
DEADLOCK = 1422450  # GetNumberOfCurrentPlayers answers 404 for it (seen on prod)


def no_store_page_item(app_id: int) -> dict:
    """GetItems' item for an app the store has no page for, as Steam really answers it
    (seen live for 999999999): the asked number only in `id`, appid 0, an empty name."""
    return {
        "item_type": 0,
        "id": app_id,
        "success": 15,
        "visible": False,
        "name": "",
        "store_url_path": "app/0/",
        "store_url_slug": "",
        "appid": 0,
    }


def run(coro):
    return asyncio.run(coro)


class FakeSteam:
    """Answers like Steam, SteamSPY and the exchange rate service; records what was asked."""

    def __init__(self):
        self.store_item = {
            "id": ELDEN_RING,
            "appid": ELDEN_RING,
            "success": 1,
            "name": "ELDEN RING",
            "is_free": False,
            "basic_info": {"developers": [{"name": "FromSoftware, Inc."}]},
            "release": {"steam_release_date": 1645744078},
            "reviews": {
                "summary_filtered": {
                    "review_count": 800_000,
                    "percent_positive": 93,
                    "review_score_label": "Very Positive",
                }
            },
        }
        self.appdetails = {
            "success": True,
            "data": {
                "genres": [{"id": "1", "description": "Action"}, {"id": "3", "description": "RPG"}],
                "release_date": {"coming_soon": False, "date": "Feb 24, 2022"},
            },
        }
        self.players = {"player_count": 42_000, "result": 1}
        # country -> best_purchase_option (None: not sold there)
        self.prices = {
            "US": {"final_price_in_cents": "5999", "formatted_final_price": "$59.99"},
            "JP": {"final_price_in_cents": "902000", "formatted_final_price": "¥9,020"},
            "RU": {
                "final_price_in_cents": "179900",
                "original_price_in_cents": "359900",
                "discount_pct": 50,
                "formatted_final_price": "1799 руб",
            },
        }
        self.price_failures: set[str] = set()  # countries answering 502
        self.empty_price_answers: set[str] = set()  # countries answering {"response": {}}
        self.appdetails_fails = False  # the genres call answers 429
        self.steamspy = {
            "appid": ELDEN_RING,
            "name": "ELDEN RING",
            "owners": "20,000,000 .. 50,000,000",
            "average_forever": 4000,
            "median_forever": 2500,
        }
        self.rates = {"USD": 1.0, "JPY": 160.0, "RUB": 90.0}
        self.requests: list[httpx.Request] = []

    def asked(self, path_end: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(path_end)]

    def price_calls(self) -> list[httpx.Request]:
        """GetItems calls for a price (the store info one asks for basic info)."""
        return [
            r
            for r in self.asked("/GetItems/v1/")
            if "include_basic_info" not in json.loads(r.url.params["input_json"])["data_request"]
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/GetItems/v1/"):
            asked = json.loads(request.url.params["input_json"])
            country = asked["context"]["country_code"]
            if "include_basic_info" in asked["data_request"]:
                return httpx.Response(200, json={"response": {"store_items": [self.store_item]}})
            if country in self.price_failures:
                return httpx.Response(502)
            if country in self.empty_price_answers:
                return httpx.Response(200, json={"response": {}})
            item = {"id": ELDEN_RING, "appid": ELDEN_RING, "success": 1, "name": "ELDEN RING"}
            if self.prices.get(country):
                item["best_purchase_option"] = self.prices[country]
            return httpx.Response(200, json={"response": {"store_items": [item]}})
        if path.endswith("/api/appdetails"):
            if self.appdetails_fails:
                return httpx.Response(429)
            return httpx.Response(200, json={str(ELDEN_RING): self.appdetails})
        if path.endswith("/GetNumberOfCurrentPlayers/v1/"):
            return httpx.Response(200, json={"response": self.players})
        if request.url.host == "steamspy.com":
            return httpx.Response(200, json=self.steamspy)
        if request.url.host == "open.er-api.com":
            return httpx.Response(200, json={"result": "success", "rates": self.rates})
        return httpx.Response(404)


@pytest.fixture
def steam(mock_http):
    fake = FakeSteam()
    mock_http(fake.handler)
    return fake


class FakeDb:
    """Stands in for src.db.queries."""

    def __init__(self):
        self.info: dict[int, SimpleNamespace] = {}
        self.prices: dict[tuple[int, str], SimpleNamespace] = {}
        self.stats: dict[int, SimpleNamespace] = {}

    async def get_game_info(self, session, app_id):
        return self.info.get(app_id)

    async def upsert_game_info(self, session, row):
        self.info[row["app_id"]] = SimpleNamespace(**row)

    async def get_game_prices(self, session, app_id):
        return [row for (a, _), row in self.prices.items() if a == app_id]

    async def upsert_game_prices(self, session, rows):
        for row in rows:
            self.prices[(row["app_id"], row["currency"])] = SimpleNamespace(**row)

    async def get_game_stats(self, session, app_id):
        return self.stats.get(app_id)

    async def upsert_game_stats(self, session, row):
        self.stats[row["app_id"]] = SimpleNamespace(**row)


@pytest.fixture
def db(monkeypatch):
    fake = FakeDb()
    for name in (
        "get_game_info",
        "upsert_game_info",
        "get_game_prices",
        "upsert_game_prices",
        "get_game_stats",
        "upsert_game_stats",
    ):
        monkeypatch.setattr(queries, name, getattr(fake, name))
    return fake


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router)

    async def no_session():
        yield None

    app.dependency_overrides[get_session] = no_session
    return TestClient(app)


# --- store info -------------------------------------------------------------------


def test_store_info_comes_from_two_store_calls(steam):
    info = run(steam_store.fetch_store_info(ELDEN_RING))

    assert info == {
        "name": "ELDEN RING",
        "developers": ["FromSoftware, Inc."],
        "genres": ["Action", "RPG"],
        "release_date": "Feb 24, 2022",
        "is_free": False,
        "review_count": 800_000,
        "review_percent": 93,
        "review_label": "Very Positive",
    }
    asked = json.loads(steam.asked("/GetItems/v1/")[0].url.params["input_json"])
    assert asked["context"]["country_code"] == "US"
    assert len(steam.asked("/api/appdetails")) == 1


def test_release_date_falls_back_to_the_store_timestamp(steam):
    steam.appdetails = {"success": False}

    info = run(steam_store.fetch_store_info(ELDEN_RING))

    assert info["release_date"] == "Feb 24, 2022"
    assert info["genres"] == []


def test_app_without_a_store_page_has_no_info(steam):
    steam.store_item = no_store_page_item(ELDEN_RING)

    assert run(steam_store.fetch_store_info(ELDEN_RING)) is None
    assert steam.asked("/api/appdetails") == []  # no second call for nothing


def test_game_without_reviews_has_no_percent(steam):
    steam.store_item["reviews"] = {"summary_filtered": {"review_count": 0, "percent_positive": 0}}

    info = run(steam_store.fetch_store_info(ELDEN_RING))

    assert (info["review_count"], info["review_percent"], info["review_label"]) == (0, None, None)


def test_genres_failure_keeps_the_rest_of_the_store_info(steam):
    steam.appdetails_fails = True

    info = run(steam_store.fetch_store_info(ELDEN_RING))

    assert info["genres"] is None  # unknown, not "has no genres"
    assert (info["name"], info["review_percent"]) == ("ELDEN RING", 93)
    assert info["release_date"] == "Feb 24, 2022"  # from the store's timestamp


def test_info_without_genres_is_asked_again_in_minutes_not_tomorrow(steam, db):
    steam.appdetails_fails = True

    async def two_views():
        return await asyncio.gather(
            games.get_or_refresh_info(None, ELDEN_RING), games.get_or_refresh_info(None, ELDEN_RING)
        )

    assert [info.genres for info in run(two_views())] == [[], []]
    run(games.get_or_refresh_info(None, ELDEN_RING))
    assert len(steam.asked("/api/appdetails")) == 1  # kept for a while...

    db.info[ELDEN_RING].fetched_at -= games.GENRES_RETRY + timedelta(minutes=1)  # ...not a day
    steam.appdetails_fails = False
    assert run(games.get_or_refresh_info(None, ELDEN_RING)).genres == ["Action", "RPG"]
    assert not games._is_stale(db.info[ELDEN_RING].fetched_at, games.INFO_TTL - timedelta(hours=1))


def test_genres_failure_on_a_refresh_keeps_the_known_genres(steam, db):
    run(games.get_or_refresh_info(None, ELDEN_RING))
    db.info[ELDEN_RING].fetched_at -= timedelta(days=2)
    steam.appdetails_fails = True
    steam.store_item["reviews"]["summary_filtered"]["percent_positive"] = 94

    info = run(games.get_or_refresh_info(None, ELDEN_RING))

    assert info.genres == ["Action", "RPG"]
    assert info.release_date == "Feb 24, 2022"
    assert info.review_percent == 94  # the rest is refreshed


def test_empty_store_answer_is_a_failure_not_no_page(mock_http):
    mock_http(lambda r: httpx.Response(200, json={"response": {}}))

    with pytest.raises(UpstreamError):
        run(steam_store.fetch_store_info(ELDEN_RING))


def test_app_without_a_store_page_is_not_asked_about_again(steam, db, monkeypatch):
    steam.store_item = no_store_page_item(ELDEN_RING)

    assert run(games.get_or_refresh_info(None, ELDEN_RING)) is None
    assert run(games.get_or_refresh_info(None, ELDEN_RING)) is None
    assert len(steam.asked("/GetItems/v1/")) == 1

    monkeypatch.setattr(games, "INFO_TTL", timedelta(0))  # a day later
    run(games.get_or_refresh_info(None, ELDEN_RING))
    assert len(steam.asked("/GetItems/v1/")) == 2


def test_store_info_is_kept_for_a_day(steam, db):
    run(games.get_or_refresh_info(None, ELDEN_RING))
    run(games.get_or_refresh_info(None, ELDEN_RING))
    assert len(steam.asked("/GetItems/v1/")) == 1

    db.info[ELDEN_RING].fetched_at -= timedelta(days=2)
    run(games.get_or_refresh_info(None, ELDEN_RING))
    assert len(steam.asked("/GetItems/v1/")) == 2


def test_stale_store_info_is_served_when_steam_fails(steam, db, mock_http):
    run(games.get_or_refresh_info(None, ELDEN_RING))
    db.info[ELDEN_RING].fetched_at -= timedelta(days=2)
    mock_http(lambda r: httpx.Response(503))

    assert run(games.get_or_refresh_info(None, ELDEN_RING)).name == "ELDEN RING"


# --- players ----------------------------------------------------------------------


def test_players_are_kept_for_ten_minutes(steam):
    assert run(games.get_players(ELDEN_RING)) == 42_000
    assert run(games.get_players(ELDEN_RING)) == 42_000
    assert len(steam.asked("/GetNumberOfCurrentPlayers/v1/")) == 1


def players_handler(players, chart_status: int = 200):
    """GetNumberOfCurrentPlayers answers players(); Steam's chart has only Deadlock."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/GetNumberOfCurrentPlayers/v1/"):
            return players()
        if path.endswith("/GetGamesByConcurrentPlayers/v1/"):
            if chart_status != 200:
                return httpx.Response(chart_status)
            ranks = [{"rank": 1, "appid": DEADLOCK, "concurrent_in_game": 178_000}]
            return httpx.Response(200, json={"response": {"ranks": ranks}})
        if path.endswith("/GetItems/v1/"):  # the chart's names and reviews
            item = {"id": DEADLOCK, "appid": DEADLOCK, "name": "Deadlock"}
            return httpx.Response(200, json={"response": {"store_items": [item]}})
        return httpx.Response(404)

    return handler


def _chart_calls(requests):
    return [r for r in requests if r.url.path.endswith("/GetGamesByConcurrentPlayers/v1/")]


NOT_COUNTED = {
    "404": lambda: httpx.Response(404),
    "503": lambda: httpx.Response(503),
    "not counted": lambda: httpx.Response(200, json={"response": {"result": 42}}),
}


@pytest.mark.parametrize("why", NOT_COUNTED)
def test_players_not_counted_come_from_the_chart(mock_http, caplog, why):
    requests = mock_http(players_handler(NOT_COUNTED[why]))

    with caplog.at_level(logging.INFO):
        assert run(games.get_players(DEADLOCK)) == 178_000
    assert run(games.get_players(DEADLOCK)) == 178_000  # kept for ten minutes
    assert len(requests) == 3  # players, chart, chart names
    run(steam_charts.get_top_games())
    assert len(requests) == 3  # the chart is the top games list, cached once for both
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r.name == games.__name__]


@pytest.mark.parametrize("why", NOT_COUNTED)
def test_players_of_a_game_not_counted_and_not_in_the_chart_are_none(mock_http, why):
    requests = mock_http(players_handler(NOT_COUNTED[why]))

    assert run(games.get_players(ELDEN_RING)) is None
    assert run(games.get_players(ELDEN_RING)) is None
    assert len(requests) == 3  # None is kept for ten minutes too


def test_players_with_the_chart_down_too_are_none_not_an_error(mock_http):
    requests = mock_http(players_handler(NOT_COUNTED["404"], chart_status=503))

    assert run(games.get_players(DEADLOCK)) is None
    assert run(games.get_players(DEADLOCK)) is None
    assert len(requests) == 2


def test_counted_players_do_not_ask_the_chart(mock_http):
    counted = {"response": {"player_count": 42_000, "result": 1}}
    requests = mock_http(players_handler(lambda: httpx.Response(200, json=counted)))

    assert run(games.get_players(DEADLOCK)) == 42_000
    assert _chart_calls(requests) == []


def test_players_failure_is_none_not_an_error(mock_http):
    mock_http(lambda r: httpx.Response(503))

    assert run(games.get_players(ELDEN_RING)) is None


# --- prices -----------------------------------------------------------------------


def test_prices_are_asked_in_every_currency_of_the_table(steam, db):
    rows = {r.currency: r for r in run(games.get_or_refresh_prices(None, ELDEN_RING))}

    countries = [
        json.loads(r.url.params["input_json"])["context"]["country_code"]
        for r in steam.asked("/GetItems/v1/")
    ]
    assert sorted(countries) == sorted(country for _, country, _ in steam_store.CURRENCIES)
    assert len(rows) == len(steam_store.CURRENCIES)
    assert (rows["USD"].final_cents, rows["USD"].formatted) == (5999, "$59.99")
    assert (rows["RUB"].final_cents, rows["RUB"].initial_cents, rows["RUB"].discount_pct) == (
        179900,
        359900,
        50,
    )
    assert rows["USD"].discount_pct == 0
    assert rows["GBP"].final_cents is None  # not sold there


def test_fresh_prices_are_not_asked_again(steam, db):
    run(games.get_or_refresh_prices(None, ELDEN_RING))
    run(games.get_or_refresh_prices(None, ELDEN_RING))

    assert len(steam.asked("/GetItems/v1/")) == len(steam_store.CURRENCIES)


def test_only_failed_and_stale_currencies_are_asked_again(steam, db, monkeypatch):
    monkeypatch.setattr(games, "PRICES_RETRY_SECONDS", 0)  # no pause after the failure
    steam.price_failures = {"JP"}
    rows = {r.currency for r in run(games.get_or_refresh_prices(None, ELDEN_RING))}
    assert "JPY" not in rows
    db.prices[(ELDEN_RING, "USD")].fetched_at -= timedelta(days=2)
    steam.price_failures = set()
    steam.requests.clear()

    rows = {r.currency: r for r in run(games.get_or_refresh_prices(None, ELDEN_RING))}

    countries = sorted(
        json.loads(r.url.params["input_json"])["context"]["country_code"]
        for r in steam.asked("/GetItems/v1/")
    )
    assert countries == ["JP", "US"]
    assert rows["JPY"].final_cents == 902000


def _make_prices_stale(db):
    for row in db.prices.values():
        row.fetched_at -= timedelta(days=2)


def test_failed_price_refresh_is_not_tried_again_for_a_few_minutes(steam, db, monkeypatch):
    run(games.get_or_refresh_prices(None, ELDEN_RING))
    _make_prices_stale(db)
    steam.price_failures = set(steam_store.COUNTRY_OF.values())
    steam.requests.clear()

    rows = {r.currency: r for r in run(games.get_or_refresh_prices(None, ELDEN_RING))}
    assert rows["USD"].final_cents == 5999  # the stale price is served
    run(games.get_or_refresh_prices(None, ELDEN_RING))
    assert len(steam.price_calls()) == len(steam_store.CURRENCIES)  # the second view asked nothing

    monkeypatch.setattr(games, "PRICES_RETRY_SECONDS", 0)  # the few minutes are over
    steam.price_failures = set()
    run(games.get_or_refresh_prices(None, ELDEN_RING))
    assert len(steam.price_calls()) == 2 * len(steam_store.CURRENCIES)


def test_no_prices_and_a_recent_failure_is_an_error_without_asking_again(db, mock_http):
    requests = mock_http(lambda r: httpx.Response(503))

    for _ in range(2):
        with pytest.raises(UpstreamError):
            run(games.get_or_refresh_prices(None, ELDEN_RING))

    assert len(requests) == len(steam_store.CURRENCIES)


def test_empty_price_answer_is_a_failure_not_not_sold(steam, db):
    run(games.get_or_refresh_prices(None, ELDEN_RING))
    _make_prices_stale(db)
    steam.empty_price_answers = {"US"}

    rows = {r.currency: r for r in run(games.get_or_refresh_prices(None, ELDEN_RING))}

    assert rows["USD"].final_cents == 5999  # the old price stays...
    assert games._is_stale(rows["USD"].fetched_at, games.PRICES_TTL)  # ...and is asked again later
    assert not games._is_stale(rows["JPY"].fetched_at, games.PRICES_TTL)


def test_prices_have_their_own_steam_queue(steam, db, monkeypatch):
    # Both queues slow: 20 currencies in one queue would take ~10 s.
    monkeypatch.setattr(steam_store, "steam_pacer", Pacer(0.5))
    monkeypatch.setattr(steam_store, "prices_pacer", Pacer(0.5))

    async def page_call_during_a_price_refresh():
        refresh = asyncio.ensure_future(games.get_or_refresh_prices(None, ELDEN_RING))
        await asyncio.sleep(0.05)  # the refresh has taken its slots
        start = asyncio.get_running_loop().time()
        players = await steam_store.fetch_players(ELDEN_RING)
        elapsed = asyncio.get_running_loop().time() - start
        refresh.cancel()
        with suppress(asyncio.CancelledError):
            await refresh
        return players, elapsed

    players, elapsed = run(page_call_during_a_price_refresh())

    assert players == 42_000
    assert elapsed < 0.3


def test_the_two_steam_queues_stay_within_five_calls_a_second():
    # The pacers themselves are replaced by conftest.py; their rates are these.
    assert steam_store.PAGE_CALLS_PER_SECOND + steam_store.PRICE_CALLS_PER_SECOND <= 5


def test_no_prices_at_all_is_an_upstream_error(db, mock_http):
    mock_http(lambda r: httpx.Response(503))

    with pytest.raises(UpstreamError):
        run(games.get_or_refresh_prices(None, ELDEN_RING))


@pytest.mark.parametrize(
    ("cents", "currency", "expected"),
    [
        (5999, "USD", 59.99),
        (902000, "JPY", 56.38),  # ¥9,020 at 160 yen per dollar
        (None, "USD", None),
        (5999, "XYZ", None),  # no rate for it
    ],
)
def test_prices_convert_to_dollars(cents, currency, expected):
    assert exchange_rates.to_usd(cents, currency, {"USD": 1.0, "JPY": 160.0}) == expected


def test_exchange_rates_are_kept_and_stale_ones_served_on_failure(steam, mock_http, monkeypatch):
    assert run(exchange_rates.get_usd_rates())["JPY"] == 160.0
    run(exchange_rates.get_usd_rates())
    assert len([r for r in steam.requests if r.url.host == "open.er-api.com"]) == 1

    monkeypatch.setattr(exchange_rates, "RATES_TTL_SECONDS", 0)
    mock_http(lambda r: httpx.Response(503))
    assert run(exchange_rates.get_usd_rates())["JPY"] == 160.0


def test_no_exchange_rates_ever_is_none(mock_http):
    mock_http(lambda r: httpx.Response(503))

    assert run(exchange_rates.get_usd_rates()) is None


def test_failed_exchange_rates_are_not_asked_again_for_a_few_minutes(mock_http, monkeypatch):
    requests = mock_http(lambda r: httpx.Response(503))

    assert run(exchange_rates.get_usd_rates()) is None
    assert run(exchange_rates.get_usd_rates()) is None
    assert len(requests) == 1

    monkeypatch.setattr(exchange_rates, "RATES_RETRY_SECONDS", 0)  # the few minutes are over
    run(exchange_rates.get_usd_rates())
    assert len(requests) == 2


# --- shared pieces ----------------------------------------------------------------


def test_single_flight_runs_concurrent_calls_once():
    calls = 0

    async def work():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return "done"

    async def two_at_once():
        return await asyncio.gather(single_flight("k", work), single_flight("k", work))

    assert run(two_at_once()) == ["done", "done"]
    assert calls == 1


def test_pacer_spaces_out_calls():
    pacer = Pacer(0.05)

    async def three_calls():
        start = asyncio.get_running_loop().time()
        await asyncio.gather(*(pacer.wait() for _ in range(3)))
        return asyncio.get_running_loop().time() - start

    assert 0.08 <= run(three_calls()) < 0.5


# --- routes -----------------------------------------------------------------------


def test_game_page_combines_store_players_and_steamspy(steam, client):
    resp = client.get(f"/api/games/{ELDEN_RING}")

    assert resp.status_code == 200
    assert resp.json() == {
        "app_id": ELDEN_RING,
        "name": "ELDEN RING",
        "developers": ["FromSoftware, Inc."],
        "genres": ["Action", "RPG"],
        "release_date": "Feb 24, 2022",
        "is_free": False,
        "review_count": 800_000,
        "review_percent": 93,
        "review_label": "Very Positive",
        "players": 42_000,
        "owners_min": 20_000_000,
        "owners_max": 50_000_000,
        "average_playtime": 4000,
        "median_playtime": 2500,
    }


def test_game_page_without_steamspy_still_works(steam, client, mock_http):
    def steamspy_down(request):
        if request.url.host == "steamspy.com":
            return httpx.Response(503)
        return steam.handler(request)

    mock_http(steamspy_down)

    resp = client.get(f"/api/games/{ELDEN_RING}")

    assert resp.status_code == 200
    assert resp.json()["owners_min"] is None
    assert resp.json()["name"] == "ELDEN RING"


def test_unknown_game_as_steam_really_answers_is_404_and_remembered(steam, client):
    # Its item has appid 0: matched by appid, it was "missing" and the page got 503
    # with a Steam call on every view.
    unknown = 999999999
    steam.store_item = no_store_page_item(unknown)
    steam.steamspy = {"appid": unknown, "name": ""}

    assert client.get(f"/api/games/{unknown}").status_code == 404
    assert client.get(f"/api/games/{unknown}").status_code == 404
    assert len(steam.asked("/GetItems/v1/")) == 1


def test_unknown_game_is_404(steam, client):
    steam.store_item = no_store_page_item(ELDEN_RING)
    steam.steamspy = {"appid": ELDEN_RING, "name": ""}

    assert client.get(f"/api/games/{ELDEN_RING}").status_code == 404


def test_prices_route_lists_every_currency_with_dollars(steam, client):
    resp = client.get(f"/api/games/{ELDEN_RING}/prices")

    assert resp.status_code == 200
    rows = resp.json()
    assert [r["currency"] for r in rows] == [code for code, _, _ in steam_store.CURRENCIES]
    by_code = {r["currency"]: r for r in rows}
    assert by_code["JPY"]["usd"] == 56.38
    assert by_code["RUB"]["usd"] == 19.99  # 1799 rubles at 90 per dollar
    assert by_code["RUB"]["discount_pct"] == 50
    assert by_code["GBP"]["formatted"] is None and by_code["GBP"]["usd"] is None
    assert by_code["USD"]["currency_name"] == "U.S. Dollar"


def test_prices_for_a_fresh_db_row_need_no_steam(steam, client, db):
    run(games.get_or_refresh_info(None, ELDEN_RING))  # the game page has just loaded it
    steam.requests.clear()
    now = datetime.now(timezone.utc)
    for code, _, _ in steam_store.CURRENCIES:
        db.prices[(ELDEN_RING, code)] = SimpleNamespace(
            app_id=ELDEN_RING, currency=code, final_cents=None, initial_cents=None,
            discount_pct=None, formatted=None, fetched_at=now,
        )

    assert client.get(f"/api/games/{ELDEN_RING}/prices").status_code == 200
    assert [r for r in steam.requests if r.url.host != "open.er-api.com"] == []


def test_game_page_without_genres_when_their_call_fails(steam, client):
    steam.appdetails_fails = True

    resp = client.get(f"/api/games/{ELDEN_RING}")

    assert resp.status_code == 200
    assert resp.json()["genres"] == []
    assert resp.json()["review_label"] == "Very Positive"


def test_prices_of_a_game_without_a_store_page_need_no_price_calls(steam, client):
    steam.store_item = no_store_page_item(ELDEN_RING)  # delisted

    resp = client.get(f"/api/games/{ELDEN_RING}/prices")

    assert resp.status_code == 200
    rows = resp.json()
    assert [r["currency"] for r in rows] == [code for code, _, _ in steam_store.CURRENCIES]
    assert all(r["formatted"] is None and r["usd"] is None for r in rows)
    assert steam.price_calls() == []


@pytest.mark.parametrize("app_id", [99999999999, 2**31, 0, -5])
@pytest.mark.parametrize("suffix", ["", "/prices"])
def test_app_id_out_of_range_is_404_without_asking_anyone(steam, client, app_id, suffix):
    assert client.get(f"/api/games/{app_id}{suffix}").status_code == 404
    assert steam.requests == []
