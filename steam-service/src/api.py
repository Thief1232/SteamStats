"""The API for backend and games-service. Internal: reachable only inside the compose
network, never through Caddy.

Each /v1 endpoint returns what the caller's old function returned (see steam_users and
steam_store). Errors: 503 when Steam gave no usable answer, 429 when Steam is not to be
called now (see ErrorBody); the caller serves its cached data or its own 503.
"""

import asyncio
from collections.abc import Awaitable
from datetime import datetime, timezone
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from src import steam_store, steam_users
from src.chart import players_now
from src.limiter import Priority
from src.schemas import (
    Achievements,
    BanStatus,
    ChartStatus,
    CollectorStatus,
    ErrorBody,
    Health,
    KeyBudgetStatus,
    LaneStatus,
    OutboxStatus,
    OwnedGames,
    Players,
    PlayerSummary,
    Price,
    ResolvedVanity,
    SearchResult,
    Status,
    StoreInfo,
    TopGame,
    WindowStatus,
)
from src.services import Services

router = APIRouter()

T = TypeVar("T")

# 499: the caller hung up (nginx's code; nobody reads this answer).
CALLER_GONE = 499
DISCONNECT_POLL_SECONDS = 1.0

STEAM_ERRORS = {
    429: {"model": ErrorBody, "description": "Steam is not called now; retry after Retry-After seconds"},
    503: {"model": ErrorBody, "description": "Steam gave no usable answer; retry later"},
}

SteamId = Annotated[int, Path(gt=0, le=2**63 - 1, description="SteamID64")]
# app_id columns of the callers are INTEGER.
AppId = Annotated[int, Path(gt=0, le=2**31 - 1)]


class CallerGone(Exception):
    pass


def services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(services)]


async def while_connected(request: Request, work: Awaitable[T], poll_seconds: float | None = None) -> T:
    """Runs `work` while the caller still waits for it. If the caller hangs up (its own
    timeout ran out), the work is cancelled, and its queued Steam calls leave the queue
    without using a slot."""
    task = asyncio.ensure_future(work)

    async def until_disconnected() -> None:
        while not await request.is_disconnected():
            await asyncio.sleep(poll_seconds if poll_seconds is not None else DISCONNECT_POLL_SECONDS)

    watcher = asyncio.ensure_future(until_disconnected())
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        raise CallerGone
    finally:
        task.cancel()
        watcher.cancel()


def _iso(timestamp: float | None) -> str | None:
    return None if timestamp is None else datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


# --- service ----------------------------------------------------------------------------


@router.get("/health", response_model=Health, summary="Liveness, no Steam call")
async def health():
    return {"status": "ok"}


@router.get("/v1/status", response_model=Status, summary="Queues, pauses, key budget, chart, collector, outbox")
async def status(s: ServicesDep):
    gw = s.gateway
    lanes = {
        name: LaneStatus(
            calls_per_second=lane.per_second,
            window=None
            if lane.window is None
            else WindowStatus(limit=lane.window[0], seconds=round(lane.window[1]), calls=lane.calls_in_window()),
            queued=lane.queued(),
            granted=lane.granted,
            paused_for_seconds=round(lane.own_pause.remaining()),
            pause_length_seconds=round(lane.own_pause.length),
        )
        for name, lane in gw.lanes.items()
    }
    gw.budget.roll_over()
    chart = s.charts.latest
    waiting, oldest = s.store.outbox_stats()
    return Status(
        lanes=lanes,
        ban=BanStatus(paused_for_seconds=round(gw.ban.remaining()), pause_length_seconds=round(gw.ban.length)),
        key_budget=KeyBudgetStatus(day=gw.budget.day.isoformat(), used=gw.budget.used, daily_budget=gw.budget.daily),
        chart=None
        if chart is None
        else ChartStatus(
            taken_at=chart.taken_at.isoformat(),
            steam_last_update=chart.steam_last_update,
            ranks=len(chart.ranks),
            games=len(chart.games),
        ),
        collector=CollectorStatus(
            enabled=s.collector.enabled,
            interval_seconds=round(s.collector.interval_seconds),
            last_run_at=_iso(s.collector.last_run_at),
            last_success_at=_iso(s.collector.last_success_at),
            last_error=s.collector.last_error,
        ),
        outbox=OutboxStatus(
            waiting=waiting,
            oldest_created_at=_iso(oldest),
            state=s.outbox.state,
            last_attempt_at=_iso(s.outbox.last_attempt_at),
            last_error=s.outbox.last_error,
            delivered_since_start=s.outbox.delivered,
        ),
    )


# --- for backend: Web API methods with the key ------------------------------------------


@router.get("/v1/users/resolve", response_model=ResolvedVanity, responses=STEAM_ERRORS, tags=["backend"])
async def resolve_vanity(
    request: Request, s: ServicesDep, vanity: Annotated[str, Query(min_length=1, description="Custom profile URL name")]
):
    ctx = s.gateway.context(Priority.USER)
    return {"steam_id": await while_connected(request, steam_users.resolve_vanity(s.gateway, vanity, ctx))}


# exclude_unset: Steam's objects go out with exactly the fields Steam sent; a field it left
# out must stay absent, not become null (backend reads e.g. game.get("playtime_2weeks", 0)).
@router.get(
    "/v1/users/{steam_id}/summary",
    response_model=PlayerSummary,
    response_model_exclude_unset=True,
    responses=STEAM_ERRORS,
    tags=["backend"],
)
async def player_summary(request: Request, s: ServicesDep, steam_id: SteamId):
    ctx = s.gateway.context(Priority.USER)
    return {"player": await while_connected(request, steam_users.player_summary(s.gateway, steam_id, ctx))}


@router.get(
    "/v1/users/{steam_id}/owned-games",
    response_model=OwnedGames,
    response_model_exclude_unset=True,
    responses=STEAM_ERRORS,
    tags=["backend"],
)
async def owned_games(request: Request, s: ServicesDep, steam_id: SteamId):
    ctx = s.gateway.context(Priority.USER)
    return {"games": await while_connected(request, steam_users.owned_games(s.gateway, steam_id, ctx))}


@router.get(
    "/v1/users/{steam_id}/achievements/{app_id}",
    response_model=Achievements,
    responses=STEAM_ERRORS,
    tags=["backend"],
    summary="Achievement counts of one game (bulk priority: a refresh asks for many games)",
)
async def achievements(request: Request, s: ServicesDep, steam_id: SteamId, app_id: AppId):
    ctx = s.gateway.context(Priority.BULK)
    return await while_connected(request, steam_users.achievements(s.gateway, steam_id, app_id, ctx))


# --- for games-service: keyless store and Web API methods -------------------------------


@router.get(
    "/v1/apps/{app_id}/store-info",
    response_model=StoreInfo | None,
    responses=STEAM_ERRORS,
    tags=["games-service"],
    summary="Store info from the US store; null if the store has no page for the app",
)
async def store_info(request: Request, s: ServicesDep, app_id: AppId):
    ctx = s.gateway.context(Priority.USER)
    return await while_connected(request, steam_store.store_info(s.gateway, app_id, ctx))


@router.get(
    "/v1/apps/{app_id}/prices",
    response_model=dict[str, Price],
    responses=STEAM_ERRORS,
    tags=["games-service"],
    summary="Prices by currency (bulk priority); a currency whose call failed is left out",
)
async def prices(
    request: Request,
    s: ServicesDep,
    app_id: AppId,
    currencies: Annotated[
        str | None, Query(description="Comma-separated codes, e.g. USD,EUR; every currency of the table if omitted")
    ] = None,
):
    if currencies is None:
        codes = [code for code, _, _ in steam_store.CURRENCIES]
    else:
        codes = list(dict.fromkeys(c.strip() for c in currencies.split(",") if c.strip()))
        unknown = [c for c in codes if c not in steam_store.COUNTRY_OF]
        if unknown or not codes:
            raise HTTPException(422, f"unknown currencies: {', '.join(unknown) or '(none given)'}")
    ctx = s.gateway.context(Priority.BULK)
    return await while_connected(request, steam_store.prices(s.gateway, app_id, codes, ctx))


@router.get(
    "/v1/apps/{app_id}/players",
    response_model=Players,
    responses=STEAM_ERRORS,
    tags=["games-service"],
    summary="Players in game now: GetNumberOfCurrentPlayers, else Steam's chart",
)
async def players(request: Request, s: ServicesDep, app_id: AppId):
    ctx = s.gateway.context(Priority.USER)
    count, source = await while_connected(request, players_now(s.gateway, s.charts, app_id, ctx))
    return {"players": count, "source": source}


@router.get(
    "/v1/charts/top-by-players",
    response_model=list[TopGame],
    responses=STEAM_ERRORS,
    tags=["games-service"],
    summary="Steam's top 100 by players now, games with a US store page; the collector keeps it fresh",
)
async def top_by_players(request: Request, s: ServicesDep):
    ctx = s.gateway.context(Priority.USER)
    chart = await while_connected(request, s.charts.get(ctx))
    return chart.games


@router.get("/v1/search", response_model=list[SearchResult], responses=STEAM_ERRORS, tags=["games-service"])
async def search(request: Request, s: ServicesDep, q: Annotated[str, Query(max_length=200)]):
    if not q.strip():
        return []
    ctx = s.gateway.context(Priority.USER)
    return await while_connected(request, steam_store.search(s.gateway, q.strip(), ctx))
