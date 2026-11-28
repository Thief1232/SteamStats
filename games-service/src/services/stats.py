"""SteamSPY: owners estimate and playtime of a game, cached in the DB."""
import logging
import time
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from src.db import queries
from src.services.cache import TTL, is_stale
from src.services.http import UpstreamError
from src.services.steamspy_client import fetch_all_stats

log = logging.getLogger(__name__)

# app_id -> monotonic time SteamSPY last said it has no data for it. Without this such
# apps were asked about on every page view, each taking a slot of the 1 req/s pace.
# In memory: after a restart they are asked about once more, which is fine.
_no_data: dict[int, float] = {}


def parse_owners(raw: str | None) -> tuple[int | None, int | None]:
    """SteamSPY's owners range, e.g. "1,000,000 .. 2,000,000". An unexpected value gives
    (None, None) instead of failing the whole response."""
    try:
        low, high = raw.split(" .. ")
        return int(low.replace(",", "")), int(high.replace(",", ""))
    except (AttributeError, ValueError):
        log.warning("unexpected SteamSPY owners value: %r", raw)
        return None, None


async def get_or_refresh_stats(session: AsyncSession, app_id: int):
    existing = await queries.get_game_stats(session, app_id)
    if existing is not None and not is_stale(existing.last_fetched_at):
        return existing
    asked_at = _no_data.get(app_id)
    if asked_at is not None and time.monotonic() - asked_at < TTL.total_seconds():
        return existing

    try:
        data = await fetch_all_stats(app_id)
    except UpstreamError as e:
        if existing is None:
            raise
        log.warning("serving cached stats of app %s: %s", app_id, e)
        return existing
    if data is None:
        log.info("SteamSPY has no data for app %s", app_id)
        _no_data[app_id] = time.monotonic()
        return existing
    _no_data.pop(app_id, None)

    owners_min, owners_max = parse_owners(data.get("owners"))
    await queries.upsert_game_stats(
        session,
        {
            "app_id": app_id,
            "name": data["name"],
            "owners_min": owners_min,
            "owners_max": owners_max,
            "average_playtime_forever": data.get("average_forever"),
            "median_playtime_forever": data.get("median_forever"),
            "ccu": data.get("ccu"),
            "positive": data.get("positive"),
            "negative": data.get("negative"),
            "last_fetched_at": datetime.now(timezone.utc),
        },
    )
    return await queries.get_game_stats(session, app_id)
