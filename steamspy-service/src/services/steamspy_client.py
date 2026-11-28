from src.services.http import get_json

STEAMSPY_URL = "https://steamspy.com/api.php"

# No pacing: a profile asks about its 12 most played games at once and waits for all
# of them, and one request per second made that block take ~12 s on a cold cache.
# Answers are cached in the DB (and "no data" in memory), so SteamSPY sees few repeats.


async def fetch_all_stats(app_id: int) -> dict | None:
    data = await get_json(STEAMSPY_URL, {"request": "appdetails", "appid": app_id})
    if not data.get("name"):
        return None
    return data


async def fetch_top_games() -> list[dict]:
    data = await get_json(STEAMSPY_URL, {"request": "top100in2weeks"})
    return list(data.values())
