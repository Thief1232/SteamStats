import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from src.db import queries
from src.db.models import GameInfo, GamePrice
from src.services.http import UpstreamError
from src.services.single_flight import single_flight
from src.services.steam_charts import get_top_games
from src.services.steam_store import CURRENCIES, fetch_players, fetch_prices, fetch_store_info

log = logging.getLogger(__name__)

# Store info and prices are refreshed when someone opens the game and they are older
# than this. Once a day: a sale may show up with up to a day's delay.
INFO_TTL = timedelta(days=1)
PRICES_TTL = timedelta(days=1)
# Store info saved while the genres call failed is due again after this, not in a day.
GENRES_RETRY = timedelta(minutes=10)
# app_id -> monotonic time the store said it has no page for it, believed for INFO_TTL.
# Without this such apps were asked about on every view (like SteamSPY's _no_data).
_no_store_page: dict[int, float] = {}
# A price refresh in which some currency failed is not tried again for this long: with
# Steam failing, every view would otherwise send up to 20 calls again.
PRICES_RETRY_SECONDS = 300
_prices_failed: dict[int, float] = {}  # app_id -> monotonic time of that refresh
# Players online, kept in memory per app (also when unknown).
PLAYERS_TTL_SECONDS = 600
_players: dict[int, tuple[float, int | None]] = {}


def _is_stale(fetched_at: datetime, ttl: timedelta) -> bool:
    return datetime.now(timezone.utc) - fetched_at > ttl


async def get_players(app_id: int) -> int | None:
    """Players in game right now, None if unknown. Never fails: it is one line of the page."""
    cached = _players.get(app_id)
    if cached is not None and time.monotonic() - cached[0] < PLAYERS_TTL_SECONDS:
        return cached[1]
    players = await single_flight(("players", app_id), lambda: _ask_players(app_id))
    _players[app_id] = (time.monotonic(), players)
    return players


async def _ask_players(app_id: int) -> int | None:
    """GetNumberOfCurrentPlayers, else the app's line in Steam's chart of the top 100.
    Some games are not counted by the first (Deadlock: 404) yet are in the chart. The
    chart is the top games list with its own 10-minute cache, shared with /api/games/top,
    so this costs at most its two calls per 10 minutes. Never raises."""
    try:
        players, error = await fetch_players(app_id), None
    except UpstreamError as e:
        players, error = None, e
    if players is not None:
        return players

    try:
        top = await get_top_games()
    except UpstreamError:  # the chart is down too: unknown, like before the fallback
        top = []
    players = next((g["players"] for g in top if g["app_id"] == app_id), None)
    if players is not None:
        log.info(
            "players of app %s from the Steam chart (GetNumberOfCurrentPlayers: %s)",
            app_id,
            error or "not counted",
        )
    elif error is not None:
        log.warning("players of app %s: %s", app_id, error)
    return players


async def get_or_refresh_info(session: AsyncSession, app_id: int) -> GameInfo | None:
    """Store info, refreshed once a day. None if the store has no page for the app."""
    existing = await queries.get_game_info(session, app_id)
    if existing is not None and not _is_stale(existing.fetched_at, INFO_TTL):
        return existing
    no_page_at = _no_store_page.get(app_id)
    if no_page_at is not None and time.monotonic() - no_page_at < INFO_TTL.total_seconds():
        return existing
    try:
        info = await single_flight(("info", app_id), lambda: fetch_store_info(app_id))
    except UpstreamError as e:
        if existing is None:
            raise
        log.warning("serving cached store info of app %s: %s", app_id, e)
        return existing
    if info is None:
        log.info("the store has no page for app %s", app_id)
        _no_store_page[app_id] = time.monotonic()
        return existing
    _no_store_page.pop(app_id, None)

    # A new dict: `info` is shared with the other callers of the single flight.
    row = {"app_id": app_id, **info, "fetched_at": datetime.now(timezone.utc)}
    if row["genres"] is None:
        # The genres call failed. Keep the genres known before (they hardly change) and
        # save the row as due again in GENRES_RETRY, so a game first opened during the
        # failure is not left without genres until tomorrow. Back-dating fetched_at
        # needs no extra column and, unlike a note in memory, survives a restart.
        row["genres"] = existing.genres if existing is not None else []
        if row["release_date"] is None and existing is not None:
            row["release_date"] = existing.release_date
        row["fetched_at"] -= INFO_TTL - GENRES_RETRY
    await queries.upsert_game_info(session, row)
    return await queries.get_game_info(session, app_id)


async def get_or_refresh_prices(session: AsyncSession, app_id: int) -> list[GamePrice]:
    """Prices in every currency of the table, refreshed once a day. Only the currencies
    that are missing or stale are asked about; one that fails keeps its old row, and
    after a failure the app's prices are not asked about for PRICES_RETRY_SECONDS."""
    rows = await queries.get_game_prices(session, app_id)
    fresh = {r.currency for r in rows if not _is_stale(r.fetched_at, PRICES_TTL)}
    missing = [code for code, _, _ in CURRENCIES if code not in fresh]
    if not missing:
        return rows
    failed_at = _prices_failed.get(app_id)
    if failed_at is not None and time.monotonic() - failed_at < PRICES_RETRY_SECONDS:
        if not rows:
            raise UpstreamError(f"prices of app {app_id} failed a moment ago")
        return rows

    prices = await single_flight(
        ("prices", app_id, tuple(missing)), lambda: fetch_prices(app_id, missing)
    )
    if len(prices) < len(missing):
        _prices_failed[app_id] = time.monotonic()
    else:
        _prices_failed.pop(app_id, None)
    if not prices and not rows:
        raise UpstreamError(f"no prices of app {app_id} could be fetched")
    now = datetime.now(timezone.utc)
    await queries.upsert_game_prices(
        session,
        [
            {"app_id": app_id, "currency": code, **price, "fetched_at": now}
            for code, price in prices.items()
        ],
    )
    log.info("prices of app %s refreshed: %d of %d currencies", app_id, len(prices), len(missing))
    return await queries.get_game_prices(session, app_id)
