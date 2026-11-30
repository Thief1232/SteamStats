"""The collector makes CCU snapshots; the outbox keeps them until games-service takes them."""

import asyncio

import httpx
import pytest
from conftest import CHART_RANKS, DEADLOCK, run, serve_chart

from src.collector import Collector, ccu_snapshot
from src.limiter import Priority
from src.outbox import MAX_AGE, SNAPSHOTS_PATH, Outbox
from src.store import Store


DAY = 24 * 3600


class Clock:
    def __init__(self):
        self.now = 1_764_590_400.0  # 2026-12-01 12:00 UTC

    def __call__(self):
        return self.now


@pytest.fixture
def collector(gateway, charts, outbox):
    return Collector(gateway, charts, outbox, enabled=True)


# --- the collector --------------------------------------------------------------------


def test_a_run_makes_a_snapshot_of_every_app_in_the_chart(steam, collector, store):
    serve_chart(steam)

    assert run(collector.run_once())

    row = store.oldest_snapshot()
    assert row.payload["source"] == "chart"
    assert row.payload["taken_at"].endswith("Z")
    assert row.payload["snapshot_id"] == row.snapshot_id
    # The app without a store page is in the history too: its players are real.
    assert row.payload["rows"] == [{"app_id": r["appid"], "players": r["concurrent_in_game"]} for r in CHART_RANKS]
    assert collector.last_success_at is not None and collector.last_error is None


def test_a_run_refreshes_the_chart_others_read(steam, collector, charts):
    serve_chart(steam)

    run(collector.run_once())

    assert charts.latest.players_of(DEADLOCK) == 178_000


def test_the_collector_waits_behind_people(steam, gateway, collector, monkeypatch):
    serve_chart(steam)
    asked = []
    original = gateway.context
    monkeypatch.setattr(gateway, "context", lambda p: asked.append(p) or original(p))

    run(collector.run_once())

    assert asked == [Priority.COLLECTOR]


def test_a_failed_run_is_skipped_without_a_snapshot(steam, collector, store):
    steam.on("/GetGamesByConcurrentPlayers/v1/", httpx.Response(502))

    assert not run(collector.run_once())

    assert store.outbox_stats() == (0, None)
    assert "HTTP 502" in collector.last_error


def test_apps_without_a_players_count_are_left_out_of_the_snapshot(steam, charts):
    serve_chart(steam, ranks=[{"rank": 1, "appid": 730, "concurrent_in_game": 10}, {"rank": 2, "appid": 570}])
    chart = run(charts.get(charts.gw.context(Priority.COLLECTOR)))

    assert ccu_snapshot(chart, "s1")["rows"] == [{"app_id": 730, "players": 10}]


# --- the outbox -----------------------------------------------------------------------


def snapshot(n: int) -> dict:
    return {"snapshot_id": f"s{n}", "taken_at": "2026-12-01T12:00:00Z", "source": "chart", "rows": []}


def test_a_delivered_snapshot_leaves_the_outbox(games, outbox, store):
    outbox.add(snapshot(1))

    assert run(outbox.deliver_once()) == "sent"

    assert games.received == [snapshot(1)]
    assert store.outbox_stats() == (0, None)
    assert run(outbox.deliver_once()) == "empty"


@pytest.mark.parametrize(
    ("status", "result"),
    [(404, "not_ready"), (503, "failed"), (422, "failed")],
)
def test_a_snapshot_games_service_did_not_take_is_kept(games, outbox, store, status, result):
    games.status = status
    outbox.add(snapshot(1))

    assert run(outbox.deliver_once()) == result

    assert store.outbox_stats()[0] == 1
    assert outbox.state == result


def test_games_service_down_keeps_the_snapshot(games, outbox, store):
    games.fail_with = httpx.ConnectError("Name or service not known")
    outbox.add(snapshot(1))

    assert run(outbox.deliver_once()) == "failed"

    assert store.outbox_stats()[0] == 1
    assert "ConnectError" in outbox.last_error


def test_snapshots_go_oldest_first_and_are_sent_again_with_the_same_id(games, outbox):
    games.status = 404
    outbox.add(snapshot(1))
    outbox.add(snapshot(2))
    run(outbox.deliver_once())

    games.status = 200
    run(outbox.deliver_once())
    run(outbox.deliver_once())

    assert [s["snapshot_id"] for s in games.received] == ["s1", "s2"]


def test_the_same_snapshot_is_stored_once(outbox, store):
    outbox.add(snapshot(1))
    outbox.add(snapshot(1))

    assert store.outbox_stats()[0] == 1


def test_snapshots_survive_a_restart(tmp_path, games):
    path = tmp_path / "steam-service.sqlite3"
    first = Store(path)
    games.status = 503
    Outbox(first, "http://games_service:8081", client=games.client()).add(snapshot(1))
    first.close()

    games.status = 200
    second = Store(path)
    assert run(Outbox(second, "http://games_service:8081", client=games.client()).deliver_once()) == "sent"
    second.close()

    assert games.received == [snapshot(1)]


def test_snapshots_are_kept_for_thirty_days_then_dropped(games, store):
    clock = Clock()
    outbox = Outbox(store, "http://games_service:8081", client=games.client(), now=clock)
    outbox.add(snapshot(1))
    clock.now += 2 * DAY
    outbox.add(snapshot(2))
    clock.now += 27 * DAY
    outbox.add(snapshot(3))

    clock.now += 2 * DAY  # snapshot 1 is 31 days old, snapshot 2 is 29
    run(outbox.deliver_once())
    run(outbox.deliver_once())

    assert MAX_AGE.days == 30
    assert [s["snapshot_id"] for s in games.received] == ["s2", "s3"]


def test_snapshots_are_posted_to_games_service(store):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    outbox = Outbox(store, "http://games_service:8081/", client=client)
    outbox.add(snapshot(1))
    run(outbox.deliver_once())

    assert seen[0].method == "POST"
    assert str(seen[0].url) == "http://games_service:8081" + SNAPSHOTS_PATH


def test_the_delivery_loop_sends_new_snapshots(games, outbox, store):
    async def scenario():
        loop = asyncio.create_task(outbox.run_forever())
        await asyncio.sleep(0.01)
        outbox.add(snapshot(1))
        outbox.add(snapshot(2))
        for _ in range(100):
            if store.outbox_stats()[0] == 0:
                break
            await asyncio.sleep(0.01)
        loop.cancel()

    run(scenario())

    assert [s["snapshot_id"] for s in games.received] == ["s1", "s2"]


def test_after_a_restart_the_next_run_waits_for_its_time(steam, gateway, charts, outbox):
    serve_chart(steam)
    clock = Clock()
    run(Collector(gateway, charts, outbox, enabled=True, now=clock).run_once())

    clock.now += 240
    restarted = Collector(gateway, charts, outbox, enabled=True, now=clock)

    assert restarted.seconds_to_next_run() == 360
    clock.now += 600
    assert restarted.seconds_to_next_run() == 0


def test_the_first_run_ever_starts_at_once(collector):
    assert collector.seconds_to_next_run() == 0
