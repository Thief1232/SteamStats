"""games-service's Steam calls, with the answers Steam really gives (ported from
games-service's tests of its old steam_store, steam_charts and steam_search)."""

import json

import httpx
import pytest
from conftest import DEADLOCK, ELDEN_RING, no_store_page_item, run

from src import steam_store
from src.gateway import STORE_LANE
from src.limiter import Priority, RateLimited, SteamError

STORE_ITEM = {
    "id": ELDEN_RING,
    "appid": ELDEN_RING,
    "success": 1,
    "name": "ELDEN RING",
    "is_free": False,
    "basic_info": {"developers": [{"name": "FromSoftware, Inc."}]},
    "release": {"steam_release_date": 1645744078},
    "reviews": {
        "summary_filtered": {"review_count": 800_000, "percent_positive": 93, "review_score_label": "Very Positive"}
    },
}
APPDETAILS = {
    "success": True,
    "data": {
        "genres": [{"id": "1", "description": "Action"}, {"id": "3", "description": "RPG"}],
        "release_date": {"coming_soon": False, "date": "Feb 24, 2022"},
    },
}


def ctx(gateway, priority=Priority.USER):
    return gateway.context(priority)


def items(*store_items):
    return httpx.Response(200, json={"response": {"store_items": list(store_items)}})


def serve_store(steam, item=STORE_ITEM, appdetails=APPDETAILS):
    steam.on("/GetItems/v1/", items(item))
    steam.on("/api/appdetails", httpx.Response(200, json={str(ELDEN_RING): appdetails}))


# --- store info -----------------------------------------------------------------------


def test_store_info_comes_from_two_store_calls(steam, gateway):
    serve_store(steam)

    info = run(steam_store.store_info(gateway, ELDEN_RING, ctx(gateway)))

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
    assert asked["data_request"] == {"include_basic_info": True, "include_release": True, "include_reviews": True}
    assert steam.asked("/api/appdetails")[0].url.params["appids"] == str(ELDEN_RING)


def test_release_date_falls_back_to_the_store_timestamp(steam, gateway):
    serve_store(steam, appdetails={"success": True, "data": {}})

    assert run(steam_store.store_info(gateway, ELDEN_RING, ctx(gateway)))["release_date"] == "Feb 24, 2022"


def test_app_without_a_store_page_has_no_info(steam, gateway):
    steam.on("/GetItems/v1/", items(no_store_page_item(ELDEN_RING)))

    assert run(steam_store.store_info(gateway, ELDEN_RING, ctx(gateway))) is None
    assert steam.asked("/api/appdetails") == []


def test_game_without_reviews_has_no_percent(steam, gateway):
    serve_store(steam, item={**STORE_ITEM, "reviews": {"summary_filtered": {"review_count": 0}}})

    info = run(steam_store.store_info(gateway, ELDEN_RING, ctx(gateway)))

    assert (info["review_count"], info["review_percent"], info["review_label"]) == (0, None, None)


def test_genres_failure_keeps_the_rest_of_the_store_info(steam, gateway):
    serve_store(steam)
    steam.on("/api/appdetails", httpx.Response(429))  # the store limits appdetails hardest

    info = run(steam_store.store_info(gateway, ELDEN_RING, ctx(gateway)))

    assert info["genres"] is None
    assert info["name"] == "ELDEN RING" and info["release_date"] == "Feb 24, 2022"
    # The 429 paused the store lane: the next game's genres are not even asked for.
    run(steam_store.store_info(gateway, ELDEN_RING, ctx(gateway)))
    assert len(steam.asked("/api/appdetails")) == 1
    assert gateway.lanes[STORE_LANE].paused_for() > 0


def test_empty_store_answer_is_a_failure_not_no_page(steam, gateway):
    steam.on("/GetItems/v1/", httpx.Response(200, json={"response": {}}))

    with pytest.raises(SteamError):
        run(steam_store.store_info(gateway, ELDEN_RING, ctx(gateway)))


# --- prices ---------------------------------------------------------------------------

PRICES = {
    "US": {"final_price_in_cents": "5999", "formatted_final_price": "$59.99"},
    "JP": {"final_price_in_cents": "902000", "formatted_final_price": "¥9,020"},
    "RU": {
        "final_price_in_cents": "179900",
        "original_price_in_cents": "359900",
        "discount_pct": 50,
        "formatted_final_price": "1799 руб",
    },
}


def price_handler(failing=(), empty=()):
    def handler(request: httpx.Request) -> httpx.Response:
        country = json.loads(request.url.params["input_json"])["context"]["country_code"]
        if country in failing:
            return httpx.Response(502)
        if country in empty:
            return httpx.Response(200, json={"response": {}})
        item = {"id": ELDEN_RING, "appid": ELDEN_RING, "success": 1, "name": "ELDEN RING"}
        if country in PRICES:
            item["best_purchase_option"] = PRICES[country]
        return items(item)

    return handler


def test_prices_in_every_asked_currency(steam, gateway):
    steam.on("/GetItems/v1/", price_handler())
    codes = [code for code, _, _ in steam_store.CURRENCIES]

    prices = run(steam_store.prices(gateway, ELDEN_RING, codes, ctx(gateway, Priority.BULK)))

    assert set(prices) == set(codes)
    assert len(steam.requests) == 20
    assert prices["USD"] == {"final_cents": 5999, "initial_cents": 5999, "discount_pct": 0, "formatted": "$59.99"}
    assert prices["JPY"]["final_cents"] == 902000  # cents for every currency, yen too
    assert prices["RUB"] == {
        "final_cents": 179900,
        "initial_cents": 359900,
        "discount_pct": 50,
        "formatted": "1799 руб",
    }
    assert prices["EUR"] == {"final_cents": None, "initial_cents": None, "discount_pct": None, "formatted": None}


def test_failed_and_empty_price_answers_are_left_out(steam, gateway):
    steam.on("/GetItems/v1/", price_handler(failing={"JP"}, empty={"US"}))

    prices = run(steam_store.prices(gateway, ELDEN_RING, ["USD", "JPY", "RUB"], ctx(gateway, Priority.BULK)))

    assert list(prices) == ["RUB"]


# --- players --------------------------------------------------------------------------


def test_current_players(steam, gateway):
    counted = {"response": {"player_count": 42_000, "result": 1}}
    steam.on("/GetNumberOfCurrentPlayers/v1/", httpx.Response(200, json=counted))

    assert run(steam_store.current_players(gateway, ELDEN_RING, ctx(gateway))) == 42_000


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(404, json={"response": {}}),  # Deadlock, seen on prod
        httpx.Response(200, json={"response": {"result": 42}}),
    ],
)
def test_players_not_counted_by_steam_are_none(steam, gateway, answer):
    steam.on("/GetNumberOfCurrentPlayers/v1/", answer)

    assert run(steam_store.current_players(gateway, DEADLOCK, ctx(gateway))) is None


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(503), httpx.Response(200, json={"response": {"result": 1}}), httpx.Response(400)],
)
def test_players_failures_are_steam_errors(steam, gateway, answer):
    steam.on("/GetNumberOfCurrentPlayers/v1/", answer)

    with pytest.raises(SteamError):
        run(steam_store.current_players(gateway, ELDEN_RING, ctx(gateway)))


# --- search ---------------------------------------------------------------------------


def test_search_maps_store_results(steam, gateway):
    steam.on(
        "/api/storesearch/",
        httpx.Response(
            200,
            json={
                "total": 2,
                "items": [
                    {"id": 730, "name": "Counter-Strike 2", "type": "app"},
                    {"name": "no id"},  # skipped, not a crash
                ],
            },
        ),
    )

    assert run(steam_store.search(gateway, "counter", ctx(gateway))) == [{"app_id": 730, "name": "Counter-Strike 2"}]
    assert steam.requests[0].url.params["term"] == "counter"
    assert steam.requests[0].url.host == "store.steampowered.com"


def test_search_without_items(steam, gateway):
    steam.on("/api/storesearch/", httpx.Response(200, json={"total": 0}))

    assert run(steam_store.search(gateway, "zzzz", ctx(gateway))) == []


def test_search_goes_through_the_store_lane(steam, gateway):
    steam.on("/api/storesearch/", httpx.Response(429))

    with pytest.raises(RateLimited):
        run(steam_store.search(gateway, "x", ctx(gateway)))

    assert gateway.lanes[STORE_LANE].paused_for() > 0
