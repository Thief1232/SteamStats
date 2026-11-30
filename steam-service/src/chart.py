"""Steam's chart of games by players in game right now (top 100), and what is built on it:
the top games list, the CCU snapshots of the collector, and the players of games that
GetNumberOfCurrentPlayers does not count (Deadlock answers 404 there, yet is in the chart).

Not SteamSPY: its top leaves out the biggest games and its "ccu" is yesterday's peak.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from src import steam_store
from src.gateway import API_LANE, CallContext, Gateway, label, object_field
from src.limiter import SteamError
from src.store import Store

log = logging.getLogger(__name__)

CHART_URL = "https://api.steampowered.com/ISteamChartsService/GetGamesByConcurrentPlayers/v1/"

# A chart this old is fetched again when asked for. The collector refreshes it every
# 10 minutes, so with it on, asking costs no Steam call; without it (a local stack),
# asking costs the chart's two calls at most once per this long.
CHART_MAX_AGE = timedelta(minutes=15)
# The players of a game are taken from a chart only this old at most: the chart is
# kept across restarts and served when Steam fails, and a day-old count is no "now".
PLAYERS_FROM_CHART_MAX_AGE = timedelta(hours=1)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Chart:
    taken_at: datetime  # when we fetched it
    steam_last_update: int | None  # the chart's own "last_update" (unix time)
    ranks: list[tuple[int, int | None]]  # (app_id, players) in rank order, all 100
    games: list[dict]  # the top games list: ranks with a US store name, and reviews

    def players_of(self, app_id: int) -> int | None:
        return next((players for a, players in self.ranks if a == app_id), None)

    def to_json(self) -> dict:
        return {
            "taken_at": self.taken_at.isoformat(),
            "steam_last_update": self.steam_last_update,
            "ranks": [list(r) for r in self.ranks],
            "games": self.games,
        }

    @classmethod
    def from_json(cls, data: dict) -> "Chart":
        return cls(
            taken_at=datetime.fromisoformat(data["taken_at"]),
            steam_last_update=data.get("steam_last_update"),
            ranks=[(int(a), p) for a, p in data["ranks"]],
            games=list(data["games"]),
        )


async def fetch_chart(gw: Gateway, ctx: CallContext, now: Callable[[], datetime] = utc_now) -> Chart:
    """Steam's top 100 by current players, with store names and review scores. Two Steam
    calls: the chart has only app ids, the store gives names and reviews."""
    response = object_field(await gw.get(API_LANE, CHART_URL, {}, ctx), "response")
    raw_ranks = response.get("ranks")
    if not isinstance(raw_ranks, list) or not all(
        isinstance(r, dict) and isinstance(r.get("appid"), int) for r in raw_ranks
    ):
        raise SteamError(f"{label(CHART_URL)}: unexpected ranks")
    ranks = [
        (r["appid"], r["concurrent_in_game"] if isinstance(r.get("concurrent_in_game"), int) else None)
        for r in raw_ranks
    ]
    last_update = response.get("last_update")

    items = await steam_store.store_items(gw, [a for a, _ in ranks], "US", {"include_reviews": True}, ctx)
    # By `id`: an app the store has no page for comes back with appid 0 (and no name).
    by_id = {it.get("id"): it for it in items if isinstance(it.get("name"), str) and it["name"]}
    games = []
    for app_id, players in ranks:
        item = by_id.get(app_id)
        if item is None:  # not in the US store (e.g. region-locked): no name to show
            continue
        reviews = item.get("reviews") if isinstance(item.get("reviews"), dict) else {}
        summary = reviews.get("summary_filtered") if isinstance(reviews.get("summary_filtered"), dict) else {}
        percent = summary.get("percent_positive")
        games.append(
            {
                "app_id": app_id,
                "name": item["name"],
                "players": players,
                "positive_percent": percent if summary.get("review_count") and isinstance(percent, int) else None,
            }
        )
    return Chart(now(), last_update if isinstance(last_update, int) else None, ranks, games)


class ChartKeeper:
    """The latest chart, also saved in SQLite so a restart serves it at once."""

    STORE_KEY = "chart"

    def __init__(self, gw: Gateway, store: Store | None = None, now: Callable[[], datetime] = utc_now):
        self.gw = gw
        self.store = store
        self._now = now
        self.latest: Chart | None = None
        saved = store.get_json(self.STORE_KEY) if store is not None else None
        if saved is not None:
            try:
                self.latest = Chart.from_json(saved)
            except (KeyError, TypeError, ValueError) as e:
                log.warning("the saved chart is unreadable, ignored: %r", e)

    def age(self, chart: Chart) -> timedelta:
        return self._now() - chart.taken_at

    async def refresh(self, ctx: CallContext) -> Chart:
        chart = await fetch_chart(self.gw, ctx, self._now)
        self.latest = chart
        if self.store is not None:
            self.store.put_json(self.STORE_KEY, chart.to_json())
        log.info("Steam chart refreshed: %d ranks, %d with store names", len(chart.ranks), len(chart.games))
        return chart

    async def get(self, ctx: CallContext) -> Chart:
        """The latest chart; fetched again if older than CHART_MAX_AGE. When that fails,
        the older copy is served if there is one."""
        if self.latest is not None and self.age(self.latest) < CHART_MAX_AGE:
            return self.latest
        try:
            return await self.refresh(ctx)
        except SteamError as e:
            if self.latest is None:
                raise
            log.warning("serving the chart of %s: %s", self.latest.taken_at.isoformat(), e)
            return self.latest


async def players_now(gw: Gateway, charts: ChartKeeper, app_id: int, ctx: CallContext) -> tuple[int | None, str | None]:
    """(players, source): GetNumberOfCurrentPlayers ("players_api"), else the app's line
    in Steam's chart ("chart"); (None, None) if Steam does not count the app and it is
    not in the chart. A failure of the first call with no chart line to fall back on
    raises it."""
    try:
        players, error = await steam_store.current_players(gw, app_id, ctx), None
    except SteamError as e:
        players, error = None, e
    if players is not None:
        return players, "players_api"

    try:
        chart = await charts.get(ctx)
    except SteamError:
        chart = None
    if chart is not None and charts.age(chart) <= PLAYERS_FROM_CHART_MAX_AGE:
        players = chart.players_of(app_id)
        if players is not None:
            log.info(
                "players of app %s from the Steam chart (GetNumberOfCurrentPlayers: %s)",
                app_id, error or "not counted",
            )
            return players, "chart"
    if error is not None:
        raise error
    return None, None
