"""Every call to Steam goes through Gateway.get(): one HTTP client, a lane per Steam host,
the pauses, the key and its daily budget, and one request for identical concurrent calls.

Answers below 500 are returned for the caller to interpret (a 400 or a JSON 403 can be
Steam's real answer), except throttling: 429, or a 403 HTML page from the CDN.
"""

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from urllib.parse import urlsplit

import httpx

from src import http_client
from src.limiter import Clock, KeyBudget, Lane, Pause, Priority, RateLimited, SteamError, Ticket

log = logging.getLogger(__name__)

# api.steampowered.com: every Web API method, with the key (profiles, libraries,
# achievements) or without it (GetItems, players, the chart).
API_LANE = "api"
# store.steampowered.com: appdetails (the store's hardest-limited endpoint) and search.
STORE_LANE = "store"
API_CALLS_PER_SECOND = 5
STORE_CALLS_PER_SECOND = 1
# On top of the pace: at most this many store calls in any 5 minutes. appdetails is said
# to allow about 200 per 5 minutes per IP; 1/s alone would allow 300.
STORE_WINDOW = (150, 300.0)

# Steam allows about 100k calls a day per key; stay below it with a margin.
DAILY_KEY_BUDGET = 90_000
PAUSE_SECONDS = 300
MAX_PAUSE_SECONDS = 3600

# How long a call may wait for its slot. Callers should wait for steam-service's answer
# a bit longer than this (one endpoint may make a few calls within the same deadline).
DEADLINE_SECONDS = {Priority.USER: 20, Priority.BULK: 120, Priority.COLLECTOR: 300}


@dataclass(frozen=True)
class CallContext:
    """Who is asking: the priority of the calls made for one request, and the deadline
    for getting their slots."""

    priority: Priority
    deadline: float  # Clock.monotonic() time


@dataclass(eq=False)
class _Flight:
    """One Steam request shared by every caller that asked for the same URL meanwhile."""

    lane: Lane
    priority: int
    deadline: float
    task: asyncio.Task | None = None
    ticket: Ticket | None = None  # while it waits in the lane's queue
    waiters: int = 0


def label(url: str) -> str:
    """'https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/' ->
    'ISteamUser/GetPlayerSummaries/v2', for logs and error texts (never with the query,
    which holds the key)."""
    return urlsplit(url).path.strip("/")


class Gateway:
    def __init__(
        self,
        api_key: str,
        *,
        clock: Clock | None = None,
        budget: KeyBudget | None = None,
        client: httpx.AsyncClient | None = None,
        api_per_second: float = API_CALLS_PER_SECOND,
        store_per_second: float = STORE_CALLS_PER_SECOND,
        store_window: tuple[int, float] | None = STORE_WINDOW,
    ):
        self._key = api_key
        self.clock = clock or Clock()
        # A CDN 403 means this IP is refused, by every host and method: one pause for all.
        self.ban = Pause("every Steam call (the CDN refused this IP)", self.clock, PAUSE_SECONDS, MAX_PAUSE_SECONDS)
        self.lanes = {
            name: Lane(
                name,
                per_second,
                Pause(f"{name} calls (HTTP 429)", self.clock, PAUSE_SECONDS, MAX_PAUSE_SECONDS),
                (self.ban,),
                self.clock,
                window,
            )
            for name, per_second, window in (
                (API_LANE, api_per_second, None),
                (STORE_LANE, store_per_second, store_window),
            )
        }
        self.budget = budget or KeyBudget(DAILY_KEY_BUDGET)
        self._client = client
        self._flights: dict[tuple, _Flight] = {}

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = http_client.new_client()
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def context(self, priority: Priority) -> CallContext:
        return CallContext(priority, self.clock.monotonic() + DEADLINE_SECONDS[priority])

    async def get(
        self, lane: str, url: str, params: Mapping[str, object], ctx: CallContext, *, keyed: bool = False
    ) -> httpx.Response:
        """GET a Steam URL in its lane. Callers asking for the same URL and parameters
        while it is queued or in flight share one request; the most urgent of them sets
        its priority. If every caller goes away before the request is sent, it is not
        sent at all.

        Raises RateLimited when Steam is not to be called now, SteamError when it gave
        no usable answer (network error, 5xx)."""
        key = (url, tuple(sorted((k, str(v)) for k, v in params.items())))
        flight = self._flights.get(key)
        if flight is None or flight.task.done() or flight.task.get_loop() is not asyncio.get_running_loop():
            flight = _Flight(self.lanes[lane], ctx.priority, ctx.deadline)
            flight.task = asyncio.ensure_future(self._send(flight, url, dict(params), keyed))
            flight.task.add_done_callback(partial(self._forget, key, flight))
            self._flights[key] = flight
        else:
            flight.priority = min(flight.priority, ctx.priority)
            flight.deadline = max(flight.deadline, ctx.deadline)
            if flight.ticket is not None:
                flight.lane.bump(flight.ticket, flight.priority, flight.deadline)

        flight.waiters += 1
        try:
            # shield: one caller going away does not cancel what the others wait for.
            return await asyncio.shield(flight.task)
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                # Nobody waits for this answer any more: give its slot to someone else.
                if self._flights.get(key) is flight:
                    del self._flights[key]
                flight.task.cancel()

    def _forget(self, key: tuple, flight: _Flight, task: asyncio.Task) -> None:
        if self._flights.get(key) is flight:
            del self._flights[key]
        if not task.cancelled():
            task.exception()  # retrieved, even if every caller went away

    async def _send(self, flight: _Flight, url: str, params: dict, keyed: bool) -> httpx.Response:
        lane, name = flight.lane, label(url)
        if keyed:
            self.budget.check()
        queued_at = self.clock.monotonic()
        flight.ticket = lane.enqueue(flight.priority, flight.deadline)
        try:
            await lane.wait(flight.ticket)
        finally:
            flight.ticket = None
        lane.check_open()  # a pause may have started while this call waited
        if keyed:
            self.budget.spend()

        query = {"key": self._key, **params} if keyed else params
        try:
            resp = await self.client.get(url, params=query)
        except httpx.HTTPError as e:
            # The exception may carry the request (and its URL with the key) but its text
            # does not; the log formatter hides the key anyway.
            raise SteamError(f"{name}: {type(e).__name__} {e}".strip()) from e
        log.debug(
            "%s -> HTTP %s (%s lane, %s, waited %.1f s)",
            name, resp.status_code, lane.name, Priority(flight.priority).name.lower(),
            self.clock.monotonic() - queued_at,
        )

        if resp.status_code == 429:
            self._throttled(lane.own_pause, name, resp.status_code)
        # Steam's real errors are JSON; an HTML 403 is the CDN refusing this IP.
        if resp.status_code == 403 and "json" not in resp.headers.get("content-type", ""):
            self._throttled(self.ban, name, resp.status_code)
        if resp.status_code >= 500:
            raise SteamError(f"{name}: HTTP {resp.status_code}")
        return resp

    def _throttled(self, pause: Pause, name: str, status: int) -> None:
        if pause.start():
            log.warning(
                "Steam throttles us (HTTP %s on %s): pausing %s for %.0f s",
                status, name, pause.name, pause.length,
            )
        raise RateLimited("steam_throttled", pause.remaining(), f"{name}: Steam throttles us (HTTP {status})")


def json_object(resp: httpx.Response) -> dict:
    """The body of a 200 JSON answer, which must be an object. Anything else (another
    status, an HTML page during a Steam incident, a list) is a transient Steam failure,
    not a bug of this service."""
    name = label(str(resp.request.url))
    if resp.status_code != 200:
        raise SteamError(f"{name}: HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as e:
        raise SteamError(f"{name}: the answer is not JSON") from e
    if not isinstance(data, dict):
        raise SteamError(f"{name}: unexpected answer ({type(data).__name__})")
    return data


def object_field(resp: httpx.Response, field: str) -> dict:
    """A top-level field of a 200 JSON answer that must be an object, e.g. "response"."""
    value = json_object(resp).get(field)
    if not isinstance(value, dict):
        raise SteamError(f"{label(str(resp.request.url))}: no {field!r} object in the answer")
    return value
