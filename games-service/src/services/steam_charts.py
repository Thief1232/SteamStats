import logging
import time

from src.services.http import UpstreamError
from src.services.steam_store import get_store_items, steam_json

# Steam's own chart of games by players in game right now. Not SteamSPY: its top
# leaves out the biggest games (CS2, Dota 2) and its "ccu" is yesterday's peak.
CHART_URL = "https://api.steampowered.com/ISteamChartsService/GetGamesByConcurrentPlayers/v1/"

log = logging.getLogger(__name__)

# Players online change through the day; 10 minutes keeps the list close to live at
# the cost of two Steam calls.
TOP_GAMES_TTL_SECONDS = 600
_top_games: tuple[float, list[dict]] | None = None  # (monotonic time fetched, games)


async def fetch_top_by_players() -> list[dict]:
    """Steam's top 100 games by current players, with store names and review scores.
    Two Steam calls: the chart has only app ids, the store gives names and reviews."""
    try:
        ranks = (await steam_json(CHART_URL, {}))["response"]["ranks"]
        app_ids = [r["appid"] for r in ranks]
    except (KeyError, TypeError) as e:
        raise UpstreamError(f"Steam charts: unexpected answer ({e!r})") from e
    items = await get_store_items(app_ids, "US", {"include_reviews": True})
    # By `id`: an app the store has no page for comes back with appid 0 (and no name).
    by_id = {it.get("id"): it for it in items if it.get("name")}

    games = []
    for rank in ranks:
        item = by_id.get(rank["appid"])
        if item is None:  # not in the US store (e.g. region-locked): no name to show
            continue
        reviews = (item.get("reviews") or {}).get("summary_filtered") or {}
        games.append(
            {
                "app_id": rank["appid"],
                "name": item["name"],
                "players": rank.get("concurrent_in_game"),
                "positive_percent": (
                    reviews.get("percent_positive") if reviews.get("review_count") else None
                ),
            }
        )
    return games


async def get_top_games() -> list[dict]:
    """Steam's top 100 by current players, cached in memory; a stale copy is served if
    Steam fails."""
    global _top_games
    if _top_games is not None and time.monotonic() - _top_games[0] < TOP_GAMES_TTL_SECONDS:
        return _top_games[1]
    try:
        games = await fetch_top_by_players()
    except UpstreamError as e:
        if _top_games is None:
            raise
        log.warning("serving cached top games: %s", e)
        return _top_games[1]
    _top_games = (time.monotonic(), games)
    log.info("top games refreshed from Steam charts: %d games", len(games))
    return games
