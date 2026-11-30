"""Steam's chart: the top games list, its cache, and the players fallback for games that
GetNumberOfCurrentPlayers does not count (Deadlock)."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from conftest import DEADLOCK, ELDEN_RING, run, serve_chart

from src.chart import CHART_MAX_AGE, ChartKeeper, fetch_chart, players_now
from src.limiter import Priority, SteamError


class Now:
    def __init__(self):
        self.when = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.when


def ctx(gateway):
    return gateway.context(Priority.USER)


def test_top_games_come_from_the_chart_in_rank_order(steam, gateway):
    serve_chart(steam)

    chart = run(fetch_chart(gateway, ctx(gateway)))

    assert chart.games == [
        {"app_id": 730, "name": "Counter-Strike 2", "players": 1_153_388, "positive_percent": 85},
        {"app_id": 570, "name": "Dota 2", "players": 853_696, "positive_percent": 82},
        # 999 has no store page and no name: left out of the list...
        {"app_id": DEADLOCK, "name": "Deadlock", "players": 178_000, "positive_percent": None},
    ]
    # ...but its players are still counted, for the history.
    assert chart.ranks == [(730, 1_153_388), (570, 853_696), (999, 5_000), (DEADLOCK, 178_000)]
    assert chart.steam_last_update == 1764500000
    asked = json.loads(steam.asked("/GetItems/v1/")[0].url.params["input_json"])
    assert [i["appid"] for i in asked["ids"]] == [730, 570, 999, DEADLOCK]
    assert asked["data_request"] == {"include_reviews": True}


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"response": {}}),
        httpx.Response(200, json={"response": {"ranks": [{"rank": 1}]}}),
        httpx.Response(503),
    ],
)
def test_a_broken_chart_is_a_steam_error(steam, gateway, answer):
    steam.on("/GetGamesByConcurrentPlayers/v1/", answer)

    with pytest.raises(SteamError):
        run(fetch_chart(gateway, ctx(gateway)))


def test_the_chart_is_kept_and_asked_again_when_old(steam, gateway, store):
    serve_chart(steam)
    now = Now()
    charts = ChartKeeper(gateway, store, now=now)

    run(charts.get(ctx(gateway)))
    run(charts.get(ctx(gateway)))
    assert len(steam.requests) == 2  # the chart and its store names, once

    now.when += CHART_MAX_AGE
    run(charts.get(ctx(gateway)))
    assert len(steam.requests) == 4


def test_an_old_chart_is_served_when_steam_fails(steam, gateway, store):
    serve_chart(steam)
    now = Now()
    charts = ChartKeeper(gateway, store, now=now)
    run(charts.get(ctx(gateway)))
    now.when += timedelta(hours=2)
    steam.on("/GetGamesByConcurrentPlayers/v1/", httpx.Response(502))

    assert [g["app_id"] for g in run(charts.get(ctx(gateway))).games] == [730, 570, DEADLOCK]


def test_no_chart_at_all_is_an_error(steam, gateway, store):
    steam.on("/GetGamesByConcurrentPlayers/v1/", httpx.Response(502))

    with pytest.raises(SteamError):
        run(ChartKeeper(gateway, store).get(ctx(gateway)))


def test_the_chart_survives_a_restart(steam, gateway, store):
    serve_chart(steam)
    now = Now()
    run(ChartKeeper(gateway, store, now=now).get(ctx(gateway)))

    again = ChartKeeper(gateway, store, now=now)

    assert again.latest is not None and again.latest.games[0]["name"] == "Counter-Strike 2"
    run(again.get(ctx(gateway)))
    assert len(steam.requests) == 2  # served from the saved copy


def test_an_unreadable_saved_chart_is_ignored(gateway, store):
    store.put_json(ChartKeeper.STORE_KEY, {"taken_at": "yesterday"})

    assert ChartKeeper(gateway, store).latest is None


# --- players now ----------------------------------------------------------------------

COUNTED = httpx.Response(200, json={"response": {"player_count": 42_000, "result": 1}})
NOT_COUNTED = httpx.Response(404)


def players(gateway, charts, app_id):
    return run(players_now(gateway, charts, app_id, ctx(gateway)))


def test_counted_players_do_not_ask_the_chart(steam, gateway, charts):
    steam.on("/GetNumberOfCurrentPlayers/v1/", COUNTED)

    assert players(gateway, charts, ELDEN_RING) == (42_000, "players_api")
    assert steam.asked("/GetGamesByConcurrentPlayers/v1/") == []


@pytest.mark.parametrize(
    "answer",
    [NOT_COUNTED, httpx.Response(200, json={"response": {"result": 42}}), httpx.Response(503)],
)
def test_players_steam_does_not_give_come_from_the_chart(steam, gateway, charts, answer):
    steam.on("/GetNumberOfCurrentPlayers/v1/", answer)
    serve_chart(steam)

    assert players(gateway, charts, DEADLOCK) == (178_000, "chart")
    assert players(gateway, charts, 999) == (5_000, "chart")  # in the chart, no store name
    assert len(steam.asked("/GetGamesByConcurrentPlayers/v1/")) == 1  # the chart is kept


def test_a_game_not_counted_and_not_in_the_chart_has_no_players(steam, gateway, charts):
    steam.on("/GetNumberOfCurrentPlayers/v1/", NOT_COUNTED)
    serve_chart(steam)

    assert players(gateway, charts, ELDEN_RING) == (None, None)


def test_not_counted_with_the_chart_down_too_is_none_not_an_error(steam, gateway, charts):
    steam.on("/GetNumberOfCurrentPlayers/v1/", NOT_COUNTED)
    steam.on("/GetGamesByConcurrentPlayers/v1/", httpx.Response(502))

    assert players(gateway, charts, DEADLOCK) == (None, None)


def test_a_failure_with_nothing_to_fall_back_on_is_an_error(steam, gateway, charts):
    steam.on("/GetNumberOfCurrentPlayers/v1/", httpx.Response(503))
    serve_chart(steam)

    with pytest.raises(SteamError):
        players(gateway, charts, ELDEN_RING)


def test_players_are_not_taken_from_an_hour_old_chart(steam, gateway, store):
    serve_chart(steam)
    now = Now()
    charts = ChartKeeper(gateway, store, now=now)
    run(charts.get(ctx(gateway)))
    now.when += timedelta(hours=1, minutes=1)
    steam.on("/GetGamesByConcurrentPlayers/v1/", httpx.Response(502))  # so the old one stays
    steam.on("/GetNumberOfCurrentPlayers/v1/", NOT_COUNTED)

    assert players(gateway, charts, DEADLOCK) == (None, None)
