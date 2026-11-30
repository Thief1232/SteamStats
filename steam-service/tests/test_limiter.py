"""The queue in front of Steam, on a virtual clock: no test waits for real time."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from conftest import FakeClock, run, settle

from src.gateway import STORE_LANE
from src.limiter import KeyBudget, Lane, Pause, Priority, RateLimited

USER, BULK, COLLECTOR = Priority.USER, Priority.BULK, Priority.COLLECTOR


def make_lane(clock, per_second=5.0, shared=()):
    return Lane("api", per_second, Pause("api", clock), tuple(shared), clock)


async def call(lane, clock, log, name, priority, deadline_in=60.0):
    await lane.acquire(priority, clock.monotonic() + deadline_in)
    log.append((name, round(clock.now - 1000, 3)))


# --- lanes: priorities and pace ---------------------------------------------------------


def test_free_slot_goes_to_people_first_then_batches_then_the_collector():
    clock = FakeClock()
    lane = make_lane(clock)
    log = []

    async def scenario():
        await asyncio.gather(
            call(lane, clock, log, "collector", COLLECTOR),
            call(lane, clock, log, "bulk", BULK),
            call(lane, clock, log, "user", USER),
            call(lane, clock, log, "user 2", USER),
        )

    run(scenario())

    assert log == [("user", 0), ("user 2", 0.2), ("bulk", 0.4), ("collector", 0.6)]


def test_calls_are_spaced_by_the_lane_pace():
    clock = FakeClock()
    lane = make_lane(clock, per_second=1)
    log = []

    async def scenario():
        await asyncio.gather(*(call(lane, clock, log, str(i), USER) for i in range(4)))

    run(scenario())

    assert [t for _, t in log] == [0, 1, 2, 3]
    assert lane.granted == 4


def test_pace_holds_across_quiet_spells():
    clock = FakeClock()
    lane = make_lane(clock, per_second=1)
    log = []

    async def scenario():
        await call(lane, clock, log, "a", USER)  # the runner stops: nothing queued
        await call(lane, clock, log, "b", USER)  # a new runner still waits for the slot

    run(scenario())

    assert log == [("a", 0), ("b", 1)]


def test_a_call_that_gets_no_slot_before_its_deadline_fails():
    clock = FakeClock()
    lane = make_lane(clock, per_second=1)
    log = []

    async def scenario():
        return await asyncio.gather(
            *(call(lane, clock, log, str(i), USER, deadline_in=20) for i in range(25)),
            return_exceptions=True,
        )

    results = run(scenario())

    assert len(log) == 20  # slots at 0..19 s
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == 5
    assert all(isinstance(e, RateLimited) and e.reason == "queue_timeout" for e in errors)


def test_a_caller_that_goes_away_leaves_the_queue_without_using_a_slot():
    clock = FakeClock(auto=False)
    lane = make_lane(clock, per_second=1)
    log = []

    async def scenario():
        first = asyncio.ensure_future(call(lane, clock, log, "first", USER))
        gone = asyncio.ensure_future(call(lane, clock, log, "gone", USER))
        third = asyncio.ensure_future(call(lane, clock, log, "third", USER))
        await settle()
        assert first.done()  # the free slot at once; the others wait for the next ones
        gone.cancel()
        await settle()
        await clock.advance(1)
        assert third.done()
        assert gone.cancelled()

    run(scenario())

    assert log == [("first", 0), ("third", 1)]
    assert lane.granted == 2


def test_a_bumped_call_moves_up_to_its_new_priority():
    clock = FakeClock()
    lane = make_lane(clock)
    log = []

    async def scenario():
        await call(lane, clock, log, "first", USER)  # takes the free slot
        collector_ticket = lane.enqueue(COLLECTOR, clock.monotonic() + 60)
        bulk = asyncio.ensure_future(call(lane, clock, log, "bulk", BULK))
        await asyncio.sleep(0)
        lane.bump(collector_ticket, USER, clock.monotonic() + 60)
        await lane.wait(collector_ticket)
        log.append(("bumped", round(clock.now - 1000, 3)))
        await bulk

    run(scenario())

    assert [name for name, _ in log] == ["first", "bumped", "bulk"]


def test_queued_counts_by_priority():
    clock = FakeClock(auto=False)
    lane = make_lane(clock, per_second=1)

    async def scenario():
        tasks = [
            asyncio.ensure_future(lane.acquire(p, clock.monotonic() + 60)) for p in (USER, USER, BULK, COLLECTOR)
        ]
        await settle()
        counts = lane.queued()  # the first user call already got the free slot
        for t in tasks:
            t.cancel()
        await settle()
        return counts

    assert run(scenario()) == {"user": 1, "bulk": 1, "collector": 1}


# --- pauses ---------------------------------------------------------------------------


def test_a_pause_fails_the_queued_calls_and_refuses_new_ones():
    clock = FakeClock(auto=False)
    lane = make_lane(clock, per_second=1)

    async def scenario():
        await lane.acquire(USER, clock.monotonic() + 60)
        queued = [asyncio.ensure_future(lane.acquire(USER, clock.monotonic() + 60)) for _ in range(3)]
        await settle()
        lane.own_pause.start()
        await clock.advance(1)
        results = await asyncio.gather(*queued, return_exceptions=True)
        with pytest.raises(RateLimited) as refused:
            await lane.acquire(USER, clock.monotonic() + 60)
        return results, refused.value

    results, refused = run(scenario())

    assert all(isinstance(r, RateLimited) and r.reason == "steam_throttled" for r in results)
    assert refused.reason == "steam_throttled"
    assert 298 <= refused.retry_after <= 300


def test_a_shared_pause_stops_every_lane_using_it():
    clock = FakeClock()
    ban = Pause("ban", clock)
    api, store = make_lane(clock, shared=[ban]), Lane("store", 1, Pause("store", clock), (ban,), clock)
    ban.start()

    for lane in (api, store):
        with pytest.raises(RateLimited):
            run(lane.acquire(USER, clock.monotonic() + 60))

    clock.now += 301
    run(api.acquire(USER, clock.monotonic() + 60))


def test_pause_doubles_when_throttled_again_right_after_it_and_resets_after_quiet():
    clock = FakeClock()
    pause = Pause("p", clock, base_seconds=300, max_seconds=3600)

    assert pause.start() and pause.length == 300
    clock.now += 100
    assert not pause.start()  # answers to calls already in flight: the same block
    assert pause.length == 300 and 199 <= pause.remaining() <= 200

    lengths = []
    for _ in range(5):
        clock.now += pause.remaining() + 10  # throttled again 10 s after the pause ended
        pause.start()
        lengths.append(pause.length)
    assert lengths == [600, 1200, 2400, 3600, 3600]

    clock.now += pause.remaining() + 3601  # a quiet hour after the last one
    pause.start()
    assert pause.length == 300


# --- the key's daily budget -----------------------------------------------------------


class Day:
    def __init__(self, when: datetime):
        self.when = when

    def __call__(self) -> datetime:
        return self.when


def test_budget_stops_calls_at_the_daily_limit_until_utc_midnight():
    now = Day(datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc))
    budget = KeyBudget(3, now=now)

    for _ in range(3):
        budget.spend()
    with pytest.raises(RateLimited) as spent:
        budget.spend()

    assert spent.value.reason == "budget_spent"
    assert spent.value.retry_after == 3600
    now.when += timedelta(hours=1, seconds=1)  # the next UTC day
    budget.spend()
    assert (budget.day, budget.used) == (date(2026, 12, 2), 1)


def test_budget_count_survives_a_restart(store):
    now = Day(datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))
    budget = KeyBudget(10, load=store.load_key_calls, save=store.save_key_calls, now=now)
    for _ in range(4):
        budget.spend()

    again = KeyBudget(10, load=store.load_key_calls, save=store.save_key_calls, now=now)

    assert again.used == 4
    now.when += timedelta(days=1)
    again.roll_over()
    assert again.used == 0


# --- a cap per window of time (the store lane: 150 calls in any 5 minutes) --------------


async def acquire_all(lane, clock, n):
    await asyncio.gather(*(lane.acquire(USER, clock.monotonic() + 100) for _ in range(n)))


def windowed_lane(clock, limit=3, seconds=10.0, per_second=1.0):
    return Lane("store", per_second, Pause("store", clock), (), clock, window=(limit, seconds))


def test_a_full_window_makes_calls_wait_for_room_not_fail():
    clock = FakeClock()
    lane = windowed_lane(clock)
    log = []

    async def scenario():
        await asyncio.gather(*(call(lane, clock, log, str(i), USER, deadline_in=100) for i in range(7)))

    run(scenario())

    # 3 at the pace of 1/s, then each waits until the oldest call leaves the 10 s window.
    assert [t for _, t in log] == [0, 1, 2, 10, 11, 12, 20]


def test_the_store_lane_allows_150_calls_in_5_minutes(steam, gateway, clock):
    lane = gateway.lanes[STORE_LANE]
    log = []

    async def scenario():
        await asyncio.gather(*(call(lane, clock, log, str(i), USER, deadline_in=1000) for i in range(152)))

    run(scenario())

    times = [t for _, t in log]
    assert times[:150] == list(range(150))  # 1/s while the window has room
    assert times[150:] == [300, 301]  # then as the first calls leave it
    assert lane.calls_in_window() == 150


def test_a_call_whose_deadline_comes_before_room_fails_at_once():
    clock = FakeClock()
    lane = windowed_lane(clock)
    log = []

    async def scenario():
        await asyncio.gather(*(call(lane, clock, log, str(i), USER) for i in range(3)))  # at 0, 1, 2
        with pytest.raises(RateLimited) as full:
            await lane.acquire(USER, clock.monotonic() + 5)
        return full.value

    full = run(scenario())

    assert full.reason == "queue_timeout"
    assert full.retry_after == 8  # room at 10 s, asked at 2 s
    assert lane.granted == 3 and lane.queued() == {"user": 0, "bulk": 0, "collector": 0}


def test_a_queued_call_fails_when_the_room_it_waited_for_goes_to_another():
    clock = FakeClock()
    lane = windowed_lane(clock, limit=1, seconds=100)

    async def scenario():
        await lane.acquire(USER, clock.monotonic() + 1000)  # at 0: the window is full until 100
        first = asyncio.ensure_future(lane.acquire(USER, clock.monotonic() + 1000))
        second = asyncio.ensure_future(lane.acquire(USER, clock.monotonic() + 150))
        results = await asyncio.gather(first, second, return_exceptions=True)
        return results, clock.now - 1000

    (first, second), ended_at = run(scenario())

    assert first is None  # got the room at 100 s
    assert isinstance(second, RateLimited) and second.reason == "queue_timeout"
    assert second.retry_after == 100  # the next room, at 200 s, is after its deadline
    assert ended_at == 100  # failed as soon as that was clear, not at its deadline


def test_when_room_comes_people_still_go_first():
    clock = FakeClock()
    lane = windowed_lane(clock, limit=2)
    log = []

    async def scenario():
        await asyncio.gather(*(call(lane, clock, log, f"early {i}", USER, deadline_in=100) for i in range(2)))
        await asyncio.gather(
            call(lane, clock, log, "bulk", BULK, deadline_in=100),
            call(lane, clock, log, "user", USER, deadline_in=100),
        )

    run(scenario())

    assert log[2:] == [("user", 10), ("bulk", 11)]


def test_calls_leave_the_window_with_time():
    clock = FakeClock()
    lane = windowed_lane(clock)

    run(acquire_all(lane, clock, 3))  # at 0, 1, 2
    assert lane.calls_in_window() == 3

    clock.now += 8.5  # 10.5 s after the first call: only it has left the 10 s window
    assert lane.calls_in_window() == 2
    clock.now += 1
    assert lane.calls_in_window() == 1
    clock.now += 1
    assert lane.calls_in_window() == 0


def test_a_lane_without_a_window_is_paced_only():
    clock = FakeClock()
    lane = make_lane(clock, per_second=100)

    run(acquire_all(lane, clock, 500))

    assert lane.granted == 500
    assert lane.calls_in_window() == 0  # not counted: nothing to cap
