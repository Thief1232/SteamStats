import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.connection import get_session
from src.schemas.schemas import GameResponse, GameSearchResult, PriceRow, TopGame
from src.services.exchange_rates import get_usd_rates, to_usd
from src.services.games import get_or_refresh_info, get_or_refresh_prices, get_players
from src.services.http import UpstreamError
from src.services.stats import get_or_refresh_stats
from src.services.steam_charts import get_top_games
from src.services.steam_search import search_games
from src.services.steam_store import CURRENCIES

log = logging.getLogger(__name__)
router = APIRouter()

# The app_id columns are INTEGER: a larger id is no game, and would fail the DB query.
MAX_APP_ID = 2**31 - 1


def _check_app_id(app_id: int) -> None:
    if not 0 < app_id <= MAX_APP_ID:
        raise HTTPException(404)


@router.get("/api/games/search", response_model=list[GameSearchResult])
async def search_games_route(q: str):
    if not q.strip():
        return []
    return await search_games(q)


@router.get("/api/games/top", response_model=list[TopGame])
async def get_top_games_route():
    return await get_top_games()


@router.get("/api/games/{app_id}", response_model=GameResponse)
async def get_game(app_id: int, session: AsyncSession = Depends(get_session)):
    _check_app_id(app_id)
    # Players need no DB session, so they are asked for while the rest loads.
    players = asyncio.create_task(get_players(app_id))
    try:
        info = await get_or_refresh_info(session, app_id)
        try:
            spy = await get_or_refresh_stats(session, app_id)
        except UpstreamError as e:  # owners and playtime are a few lines of the page
            log.warning("SteamSPY stats of app %s: %s", app_id, e)
            spy = None
        if info is None and spy is None:
            raise HTTPException(404)
        return GameResponse.build(app_id, info, spy, await players)
    finally:
        players.cancel()  # no-op once awaited; stops it if the page failed


@router.get("/api/games/{app_id}/prices", response_model=list[PriceRow])
async def get_game_prices(app_id: int, session: AsyncSession = Depends(get_session)):
    _check_app_id(app_id)
    if await get_or_refresh_info(session, app_id) is None:
        # No store page (delisted, unknown): sold nowhere, which asking the stores of all
        # the currencies would only confirm, at 20 Steam calls.
        return [PriceRow.build(code, name, None, None) for code, _, name in CURRENCIES]
    rows = {r.currency: r for r in await get_or_refresh_prices(session, app_id)}
    rates = await get_usd_rates()
    result = []
    for code, _, name in CURRENCIES:
        row = rows.get(code)
        result.append(PriceRow.build(code, name, row, to_usd(row.final_cents, code, rates) if row else None))
    return result
