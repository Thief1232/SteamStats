"""Gateway.get(): the key, the budget, throttling, failures, one request for identical calls."""

import asyncio
import logging

import httpx
import pytest
from conftest import API_KEY, FakeClock, run, settle

from src.gateway import API_LANE, STORE_LANE, Gateway
from src.limiter import KeyBudget, Priority, RateLimited, SteamError

KEYED_URL = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/"
KEYLESS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
STORE_URL = "https://store.steampowered.com/api/appdetails"
OK = httpx.Response(200, json={"response": {}})
CDN_BLOCK = httpx.Response(
    403, text="<HTML><TITLE>Access Denied</TITLE></HTML>", headers={"content-type": "text/html"}
)


def get(gateway, url=KEYLESS_URL, params=None, lane=API_LANE, priority=Priority.USER, keyed=False):
    return gateway.get(lane, url, params or {"appid": 1}, gateway.context(priority), keyed=keyed)


def test_keyed_calls_carry_the_key_and_count_against_the_budget(steam, gateway):
    steam.on("/GetPlayerSummaries/v2/", OK)
    steam.on("/GetNumberOfCurrentPlayers/v1/", OK)

    run(get(gateway, KEYED_URL, {"steamids": "1"}, keyed=True))
    run(get(gateway))

    keyed, keyless = steam.requests
    assert keyed.url.params["key"] == API_KEY
    assert "key" not in keyless.url.params
    assert gateway.budget.used == 1


def test_a_spent_budget_stops_keyed_calls_before_they_are_made(steam, clock):
    gateway = Gateway(API_KEY, clock=clock, budget=KeyBudget(1), client=steam.client())
    steam.on("/GetPlayerSummaries/v2/", OK)
    steam.on("/GetNumberOfCurrentPlayers/v1/", OK)
    run(get(gateway, KEYED_URL, keyed=True))

    with pytest.raises(RateLimited) as spent:
        run(get(gateway, KEYED_URL, {"steamids": "2"}, keyed=True))

    assert spent.value.reason == "budget_spent"
    run(get(gateway))  # keyless calls do not use the key's budget
    assert len(steam.requests) == 2


def test_429_pauses_its_lane_only(steam, gateway):
    steam.on("/GetNumberOfCurrentPlayers/v1/", httpx.Response(429))
    steam.on("/api/appdetails", OK)

    with pytest.raises(RateLimited) as throttled:
        run(get(gateway))
    with pytest.raises(RateLimited):
        run(get(gateway, params={"appid": 2}))  # refused without a request

    assert throttled.value.reason == "steam_throttled"
    assert len(steam.asked("/GetNumberOfCurrentPlayers/v1/")) == 1
    run(get(gateway, STORE_URL, lane=STORE_LANE))  # the store lane still works


def test_a_cdn_block_pauses_every_lane_and_it_ends(steam, gateway, clock):
    steam.on("/GetNumberOfCurrentPlayers/v1/", CDN_BLOCK)
    steam.on("/api/appdetails", OK)

    with pytest.raises(RateLimited):
        run(get(gateway))
    with pytest.raises(RateLimited) as refused:
        run(get(gateway, STORE_URL, lane=STORE_LANE))

    assert 299 <= refused.value.retry_after <= 300
    assert steam.asked("/api/appdetails") == []
    clock.now += 301
    run(get(gateway, STORE_URL, lane=STORE_LANE))


def test_a_json_403_is_steams_answer_not_a_block(steam, gateway):
    steam.on("/GetNumberOfCurrentPlayers/v1/", httpx.Response(403, json={"playerstats": {"error": "x"}}))

    assert run(get(gateway)).status_code == 403
    assert gateway.ban.remaining() == 0


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(502),
        httpx.Response(503, text="<html>Service Unavailable</html>"),
    ],
)
def test_server_errors_are_steam_errors(steam, gateway, answer):
    steam.on("/GetNumberOfCurrentPlayers/v1/", answer)

    with pytest.raises(SteamError) as failed:
        run(get(gateway))

    assert not isinstance(failed.value, RateLimited)


def test_a_network_error_is_a_steam_error_without_the_key(steam, gateway, caplog):
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    steam.on("/GetPlayerSummaries/v2/", refuse)

    with pytest.raises(SteamError) as failed:
        run(get(gateway, KEYED_URL, {"steamids": "1"}, keyed=True))

    assert "GetPlayerSummaries" in str(failed.value)
    assert API_KEY not in str(failed.value)


def test_identical_concurrent_calls_share_one_request(steam, gateway):
    steam.on("/GetNumberOfCurrentPlayers/v1/", OK)

    async def scenario():
        return await asyncio.gather(get(gateway), get(gateway), get(gateway, params={"appid": 2}))

    a, b, other = run(scenario())

    assert a is b
    assert len(steam.requests) == 2  # appid 1 once, appid 2 once


def test_a_shared_failure_reaches_every_caller(steam, gateway):
    steam.on("/GetNumberOfCurrentPlayers/v1/", httpx.Response(502))

    async def scenario():
        return await asyncio.gather(get(gateway), get(gateway), return_exceptions=True)

    results = run(scenario())

    assert all(isinstance(r, SteamError) for r in results)
    assert len(steam.requests) == 1


def test_a_call_every_caller_left_is_never_sent(steam):
    clock = FakeClock(auto=False)
    gateway = Gateway(API_KEY, clock=clock, client=steam.client(), api_per_second=1)
    steam.on("/GetNumberOfCurrentPlayers/v1/", OK)

    async def scenario():
        await get(gateway, params={"appid": 1})  # takes the free slot
        left = asyncio.ensure_future(get(gateway, params={"appid": 2}))
        await settle()
        left.cancel()
        await settle()
        later = asyncio.ensure_future(get(gateway, params={"appid": 3}))
        await settle()
        await clock.advance(1)
        await later

    run(scenario())

    assert [r.url.params["appid"] for r in steam.requests] == ["1", "3"]
    assert gateway.lanes[API_LANE].granted == 2


def test_one_caller_leaving_does_not_cancel_the_call_for_the_others(steam):
    clock = FakeClock(auto=False)
    gateway = Gateway(API_KEY, clock=clock, client=steam.client(), api_per_second=1)
    steam.on("/GetNumberOfCurrentPlayers/v1/", OK)

    async def scenario():
        await get(gateway, params={"appid": 1})
        leaving = asyncio.ensure_future(get(gateway, params={"appid": 2}))
        staying = asyncio.ensure_future(get(gateway, params={"appid": 2}))
        await settle()
        leaving.cancel()
        await clock.advance(1)
        return await staying

    assert run(scenario()).status_code == 200
    assert len(steam.asked("/GetNumberOfCurrentPlayers/v1/")) == 2


def test_a_more_urgent_caller_joining_a_queued_call_moves_it_up(steam):
    clock = FakeClock(auto=False)
    gateway = Gateway(API_KEY, clock=clock, client=steam.client(), api_per_second=1)
    steam.on("/GetNumberOfCurrentPlayers/v1/", OK)

    async def scenario():
        await get(gateway, params={"appid": 1})
        collected = asyncio.ensure_future(get(gateway, params={"appid": 2}, priority=Priority.COLLECTOR))
        bulk = asyncio.ensure_future(get(gateway, params={"appid": 3}, priority=Priority.BULK))
        await settle()
        person = asyncio.ensure_future(get(gateway, params={"appid": 2}, priority=Priority.USER))
        await settle()
        await clock.advance(1)
        await clock.advance(1)
        await asyncio.gather(collected, bulk, person)

    run(scenario())

    assert [r.url.params["appid"] for r in steam.requests] == ["1", "2", "3"]


def test_throttling_is_logged_once_per_pause(steam, gateway, caplog):
    steam.on("/GetNumberOfCurrentPlayers/v1/", CDN_BLOCK)

    async def scenario():
        return await asyncio.gather(*(get(gateway, params={"appid": i}) for i in range(3)), return_exceptions=True)

    with caplog.at_level(logging.WARNING):
        run(scenario())

    assert len([r for r in caplog.records if "throttles us" in r.getMessage()]) == 1
