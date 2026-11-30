import asyncio
import json
from collections.abc import Callable

import httpx
import network_guard
import pytest
from network_guard import no_sockets  # noqa: F401  (autouse: fails a test that reached a socket)

from src import http_client
from src.chart import ChartKeeper
from src.collector import Collector
from src.gateway import Gateway
from src.limiter import Clock, KeyBudget
from src.outbox import Outbox
from src.services import Services
from src.store import Store

# From here to the end of the process no socket reaches outside (see testkit/network_guard.py).
network_guard.install()

_RealAsyncClient = httpx.AsyncClient

API_KEY = "test-key-0123456789ABCDEF"


def run(coro):
    return asyncio.run(coro)


def _refuse_network(request: httpx.Request) -> httpx.Response:
    raise RuntimeError(
        f"test tried to reach the network: {request.method} {request.url.host}{request.url.path}"
        " (use the steam / games fixtures)"
    )


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests never talk to Steam or games-service: a client nobody mocked fails loudly
    instead of going out from the developer's IP (Steam blocks IPs that send bursts)."""
    monkeypatch.setattr(
        http_client, "new_client", lambda: _RealAsyncClient(transport=httpx.MockTransport(_refuse_network))
    )


class FakeClock(Clock):
    """Virtual time. auto=True: every sleep passes at once (after letting other tasks
    run). auto=False: sleepers wait until the test calls advance()."""

    def __init__(self, auto: bool = True):
        self.now = 1000.0
        self.auto = auto
        self._sleepers: list[tuple[float, asyncio.Future]] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if self.auto:
            await asyncio.sleep(0)
            self.now += max(0.0, seconds)
            return
        future = asyncio.get_running_loop().create_future()
        self._sleepers.append((self.now + seconds, future))
        await future

    async def advance(self, seconds: float) -> None:
        self.now += seconds
        due = [(t, f) for t, f in self._sleepers if t <= self.now]
        self._sleepers = [(t, f) for t, f in self._sleepers if t > self.now]
        for _, future in due:
            if not future.done():
                future.set_result(None)
        await settle()


async def settle(rounds: int = 50) -> None:
    """Let every ready task run (mocked HTTP calls take a few loop turns)."""
    for _ in range(rounds):
        await asyncio.sleep(0)


Answer = httpx.Response | Callable[[httpx.Request], httpx.Response]


class FakeSteam:
    """Answers like Steam for the paths it was told about; records every request. A call
    to any other path fails the test."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, Answer] = {}

    def on(self, path_end: str, answer: Answer) -> None:
        self.routes[path_end] = answer

    def asked(self, path_end: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(path_end)]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for path_end, answer in self.routes.items():
            if request.url.path.endswith(path_end):
                return answer(request) if callable(answer) else answer
        raise AssertionError(f"unexpected Steam call: {request.url.host}{request.url.path}")

    def client(self) -> httpx.AsyncClient:
        return _RealAsyncClient(transport=httpx.MockTransport(self.handler))


class FakeGamesService:
    """games-service's side of the snapshot delivery."""

    def __init__(self):
        self.status = 200
        self.fail_with: Exception | None = None
        self.received: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_with is not None:
            raise self.fail_with
        if self.status < 300:
            self.received.append(json.loads(request.content))
        return httpx.Response(self.status, json={"detail": "fake"})

    def client(self) -> httpx.AsyncClient:
        return _RealAsyncClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def steam():
    return FakeSteam()


@pytest.fixture
def games():
    return FakeGamesService()


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "steam-service.sqlite3")
    yield db
    db.close()


@pytest.fixture
def gateway(steam, clock):
    return Gateway(API_KEY, clock=clock, budget=KeyBudget(1000), client=steam.client())


@pytest.fixture
def charts(gateway, store):
    return ChartKeeper(gateway, store)


@pytest.fixture
def outbox(store, games):
    return Outbox(store, "http://games_service:8081", client=games.client())


@pytest.fixture
def services(store, gateway, charts, outbox):
    collector = Collector(gateway, charts, outbox, enabled=False)
    return Services(store, gateway, charts, outbox, collector)


# --- Steam answers used by several test files --------------------------------------------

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


def review(percent: int, count: int = 1000) -> dict:
    return {"summary_filtered": {"review_count": count, "percent_positive": percent}}


CHART_RANKS = [
    {"rank": 1, "appid": 730, "concurrent_in_game": 1_153_388, "peak_in_game": 1_281_718},
    {"rank": 2, "appid": 570, "concurrent_in_game": 853_696, "peak_in_game": 865_927},
    {"rank": 3, "appid": 999, "concurrent_in_game": 5_000, "peak_in_game": 6_000},
    {"rank": 4, "appid": DEADLOCK, "concurrent_in_game": 178_000, "peak_in_game": 190_000},
]
CHART_ITEMS = [
    # The store answers in its own order, not the chart's.
    {"id": 570, "appid": 570, "name": "Dota 2", "reviews": review(82)},
    {"id": 730, "appid": 730, "name": "Counter-Strike 2", "reviews": review(85)},
    no_store_page_item(999),
    {"id": DEADLOCK, "appid": DEADLOCK, "name": "Deadlock", "reviews": review(0, count=0)},
]


def serve_chart(steam: FakeSteam, ranks=None, items=None) -> None:
    ranks = CHART_RANKS if ranks is None else ranks
    items = CHART_ITEMS if items is None else items
    steam.on(
        "/GetGamesByConcurrentPlayers/v1/",
        httpx.Response(200, json={"response": {"last_update": 1764500000, "ranks": ranks}}),
    )
    steam.on("/GetItems/v1/", httpx.Response(200, json={"response": {"store_items": items}}))
