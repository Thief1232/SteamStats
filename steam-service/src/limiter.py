"""The queue in front of Steam.

Steam limits us in three ways, and each has its piece here:

* per IP: its CDN refuses the whole IP (403 HTML pages, even for keyless methods) after
  bursts; 100 calls at 10/s were enough once. Calls go through lanes, one per Steam host,
  each with its own pace (Lane), and a lane may also cap its calls in any window of time
  (the store's appdetails is said to allow about 200 calls in 5 minutes).
* per key: about 100k Web API calls a day. KeyBudget counts the calls made with the key.
* when it throttles us anyway: Pause stops the calls for a while instead of making the
  block longer, and doubles when the block comes back right after it.

A lane gives its next free slot to the most important caller (Priority): a person waiting
for a page never waits behind a 20-call price table or a scheduled collection.

Everything lives in memory of one process (the key's count is also saved to SQLite), so
the service must run as exactly one process: two workers would mean two limits.
"""

import asyncio
import heapq
import itertools
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import IntEnum

log = logging.getLogger(__name__)

# Seconds a caller is told to wait after its call did not get a slot in time.
QUEUE_TIMEOUT_RETRY_SECONDS = 10


class Priority(IntEnum):
    """Lower is more important."""

    USER = 0  # a person waits for one page: profile, library, game page, search
    BULK = 1  # a batch a person started: achievements, a price table
    COLLECTOR = 2  # scheduled collection


class SteamError(Exception):
    """Steam gave no usable answer (network error, 5xx, an unexpected body). Retry later."""


class RateLimited(SteamError):
    """Steam is not called now. reason:
    * "steam_throttled": Steam throttled us, calls are paused;
    * "budget_spent": the key's daily budget is spent;
    * "queue_timeout": no free slot came before the caller's deadline.
    retry_after: seconds after which asking again makes sense."""

    def __init__(self, reason: str, retry_after: float, message: str):
        super().__init__(message)
        self.reason = reason
        self.retry_after = max(0.0, retry_after)


class Clock:
    """Monotonic time and sleeping; tests use a virtual clock instead."""

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class Pause:
    """Stops calls after Steam throttled us.

    The first pause lasts base_seconds. If Steam throttles us again within one pause
    length after a pause ended, that pause was too short: the next one is twice as long,
    up to max_seconds. A longer quiet spell resets it to base_seconds.
    """

    def __init__(self, name: str, clock: Clock, base_seconds: float = 300, max_seconds: float = 3600):
        self.name = name
        self.clock = clock
        self.base_seconds = base_seconds
        self.max_seconds = max_seconds
        self.length = base_seconds  # of the current (or the last) pause
        self._until: float | None = None

    def remaining(self) -> float:
        if self._until is None:
            return 0.0
        return max(0.0, self._until - self.clock.monotonic())

    def start(self) -> bool:
        """Steam throttled us: stop calling. False if a pause is already on: answers to
        calls sent before it started belong to the same block and do not extend it."""
        now = self.clock.monotonic()
        if self._until is not None and now < self._until:
            return False
        if self._until is not None and now - self._until < self.length:
            self.length = min(self.length * 2, self.max_seconds)
        else:
            self.length = self.base_seconds
        self._until = now + self.length
        return True


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class KeyBudget:
    """Counts the calls made with the key per UTC day and stops them at the daily budget.

    `load`/`save` keep the count in SQLite, so a restart does not reset it. A call is
    counted when it is actually sent, not when it is queued.
    """

    def __init__(
        self,
        daily: int,
        load: Callable[[str], int] | None = None,
        save: Callable[[str, int], None] | None = None,
        now: Callable[[], datetime] = _utc_now,
    ):
        self.daily = daily
        self._load = load or (lambda day: 0)
        self._save = save or (lambda day, used: None)
        self._now = now
        self.day: date = now().date()
        self.used = self._load(self.day.isoformat())

    def roll_over(self) -> None:
        today = self._now().date()
        if today != self.day:
            log.info("Steam calls with the key on %s: %d of %d", self.day, self.used, self.daily)
            self.day = today
            self.used = self._load(today.isoformat())

    def check(self) -> None:
        self.roll_over()
        if self.used >= self.daily:
            midnight = datetime.combine(self.day + timedelta(days=1), datetime.min.time(), timezone.utc)
            raise RateLimited(
                "budget_spent",
                (midnight - self._now()).total_seconds(),
                f"the Steam key's daily budget ({self.daily} calls) is spent",
            )

    def spend(self) -> None:
        self.check()
        self.used += 1
        self._save(self.day.isoformat(), self.used)
        if self.used == self.daily:
            log.warning("the Steam key's daily budget (%d calls) is spent", self.daily)


@dataclass(eq=False)
class Ticket:
    """A place in a lane's queue. Its future is resolved when the slot is granted."""

    priority: int
    deadline: float  # Clock.monotonic() time
    seq: int
    future: asyncio.Future


class Lane:
    """Calls to one Steam host, at most `per_second`, most important first.

    window=(limit, seconds): besides the pace, at most `limit` calls in any `seconds`.
    When the window is full, calls wait for room (as long as their deadline allows); a
    call whose deadline comes before the window has room fails at once instead of
    waiting for nothing.

    A runner task grants the slots: it starts when a call is queued and ends when the
    queue is empty. The caller makes its HTTP request once its slot is granted.
    """

    def __init__(
        self,
        name: str,
        per_second: float,
        own_pause: Pause,
        shared_pauses: tuple[Pause, ...],
        clock: Clock,
        window: tuple[int, float] | None = None,
    ):
        self.name = name
        self.per_second = per_second
        self.interval = 1 / per_second
        self.own_pause = own_pause
        self.pauses = (own_pause, *shared_pauses)
        self.clock = clock
        self.window = window
        self.granted = 0
        self._heap: list[tuple[int, int, Ticket]] = []
        self._seq = itertools.count()
        self._next_slot = float("-inf")
        # Times of the slots granted within the window (in memory: a restart forgets them).
        self._recent: deque[float] = deque()
        self._runner: asyncio.Task | None = None

    # --- for callers ----------------------------------------------------------------

    def paused_for(self) -> float:
        return max(p.remaining() for p in self.pauses)

    def check_open(self) -> None:
        wait = self.paused_for()
        if wait > 0:
            raise RateLimited(
                "steam_throttled", wait, f"Steam throttled us: {self.name} calls are paused for {wait:.0f} s"
            )

    def calls_in_window(self) -> int:
        """Slots granted in the last window, e.g. store calls in the last 5 minutes."""
        self._window_room_at(self.clock.monotonic())
        return len(self._recent)

    def enqueue(self, priority: int, deadline: float) -> Ticket:
        self.check_open()
        now = self.clock.monotonic()
        if now >= deadline:
            raise _queue_timeout(self.name)
        room_at = self._window_room_at(now)
        if room_at >= deadline:
            raise self._window_full(now, room_at)
        self._ensure_runner()
        ticket = Ticket(priority, deadline, next(self._seq), asyncio.get_running_loop().create_future())
        heapq.heappush(self._heap, (priority, ticket.seq, ticket))
        return ticket

    async def wait(self, ticket: Ticket) -> None:
        """Until the ticket's slot. A cancelled waiter leaves the queue (the runner drops
        its ticket) without using a slot."""
        try:
            await ticket.future
        except asyncio.CancelledError:
            ticket.future.cancel()
            raise

    async def acquire(self, priority: int, deadline: float) -> None:
        await self.wait(self.enqueue(priority, deadline))

    def bump(self, ticket: Ticket, priority: int, deadline: float) -> None:
        """A more urgent caller joined a queued call (see Gateway.get): it moves up to the
        new priority, keeping its age among the calls there."""
        if ticket.future.done():
            return
        ticket.deadline = max(ticket.deadline, deadline)
        if priority < ticket.priority:
            ticket.priority = priority
            heapq.heappush(self._heap, (priority, ticket.seq, ticket))  # the old entry goes stale

    def queued(self) -> dict[str, int]:
        counts = {p.name.lower(): 0 for p in Priority}
        for priority, _, ticket in self._heap:
            if priority == ticket.priority and not ticket.future.done():
                counts[Priority(priority).name.lower()] += 1
        return counts

    # --- the runner -----------------------------------------------------------------

    def _ensure_runner(self) -> None:
        loop = asyncio.get_running_loop()
        if self._runner is not None and not self._runner.done():
            if self._runner.get_loop() is loop:
                return
        if self._runner is not None and self._runner.get_loop() is not loop:
            self._heap = []  # tickets of another (closed) event loop can never be answered
        self._runner = loop.create_task(self._run(), name=f"steam lane {self.name}")

    async def _run(self) -> None:
        try:
            while True:
                self._prune()
                if not self._heap:
                    return
                now = self.clock.monotonic()
                ready_at = max(self._next_slot, self._window_room_at(now))
                if now < ready_at:
                    earliest_deadline = min(t.deadline for _, _, t in self._heap)
                    await self.clock.sleep(max(0.0, min(ready_at, earliest_deadline) - now))
                    continue
                _, _, ticket = heapq.heappop(self._heap)  # _prune left only live entries
                ticket.future.set_result(None)
                self.granted += 1
                self._next_slot = now + self.interval
                if self.window is not None:
                    self._recent.append(now)
        except Exception:
            log.exception("the %s lane failed; failing its queued calls", self.name)
            for _, _, ticket in self._heap:
                if not ticket.future.done():
                    ticket.future.set_exception(SteamError(f"internal error in the {self.name} queue"))
            self._heap = []
        finally:
            if self._runner is asyncio.current_task():
                self._runner = None

    def _window_room_at(self, now: float) -> float:
        """When the window has room for one more call: `now`, or when its oldest call
        leaves it. Forgets the calls that already left."""
        if self.window is None:
            return now
        limit, seconds = self.window
        while self._recent and self._recent[0] <= now - seconds:
            self._recent.popleft()
        if len(self._recent) < limit:
            return now
        return self._recent[-limit] + seconds

    def _window_full(self, now: float, room_at: float) -> RateLimited:
        limit, seconds = self.window
        return RateLimited(
            "queue_timeout",
            room_at - now,
            f"{self.name} calls: {limit} in the last {seconds:.0f} s, room for the next one "
            f"in {room_at - now:.0f} s, after this call's deadline",
        )

    def _prune(self) -> None:
        """Drop stale and cancelled entries; fail the calls whose deadline passed or comes
        before the window has room, and all of them while the lane is paused."""
        now = self.clock.monotonic()
        paused = self.paused_for()
        room_at = self._window_room_at(now)
        live = []
        for entry in self._heap:
            priority, _, ticket = entry
            if ticket.future.done() or priority != ticket.priority:
                continue
            if paused > 0:
                ticket.future.set_exception(
                    RateLimited("steam_throttled", paused, f"Steam throttled us: {self.name} calls are paused")
                )
            elif now >= ticket.deadline:
                ticket.future.set_exception(_queue_timeout(self.name))
            elif room_at >= ticket.deadline:
                ticket.future.set_exception(self._window_full(now, room_at))
            else:
                live.append(entry)
        if len(live) != len(self._heap):
            heapq.heapify(live)
            self._heap = live


def _queue_timeout(lane: str) -> RateLimited:
    return RateLimited(
        "queue_timeout", QUEUE_TIMEOUT_RETRY_SECONDS, f"no free {lane} slot for this Steam call before its deadline"
    )
