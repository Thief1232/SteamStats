"""What backend asks for: profiles, libraries, achievements. Web API methods with the key.

The answers keep the shapes backend's old steam_client functions returned, so switching
backend over means replacing each function's body with one call to steam-service.
"""

from src.gateway import API_LANE, CallContext, Gateway, json_object, label, object_field
from src.limiter import SteamError

RESOLVE_URL = "https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/"
SUMMARIES_URL = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/"
OWNED_GAMES_URL = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
ACHIEVEMENTS_URL = "https://api.steampowered.com/ISteamUserStats/GetPlayerAchievements/v1/"

# Fields backend stores from a player summary; a summary without them is a broken answer.
_PLAYER_TEXT_FIELDS = ("steamid", "personaname", "profileurl")


async def resolve_vanity(gw: Gateway, vanity: str, ctx: CallContext) -> str | None:
    """The SteamID64 behind a custom profile URL, None if there is no such profile."""
    resp = await gw.get(API_LANE, RESOLVE_URL, {"vanityurl": vanity}, ctx, keyed=True)
    data = object_field(resp, "response")
    if data.get("success") != 1:
        return None
    steam_id = data.get("steamid")
    if not isinstance(steam_id, str) or not steam_id.isdigit():
        raise SteamError(f"{label(RESOLVE_URL)}: no steamid in a successful answer")
    return steam_id


async def player_summary(gw: Gateway, steam_id: int, ctx: CallContext) -> dict | None:
    """The player's summary as Steam gives it, None if there is no such player."""
    resp = await gw.get(API_LANE, SUMMARIES_URL, {"steamids": steam_id}, ctx, keyed=True)
    players = object_field(resp, "response").get("players", [])
    if not isinstance(players, list):
        raise SteamError(f"{label(SUMMARIES_URL)}: unexpected answer")
    if not players:
        return None
    player = players[0]
    if not isinstance(player, dict) or not all(isinstance(player.get(f), str) for f in _PLAYER_TEXT_FIELDS):
        raise SteamError(f"{label(SUMMARIES_URL)}: the player lacks {', '.join(_PLAYER_TEXT_FIELDS)}")
    return player


async def owned_games(gw: Gateway, steam_id: int, ctx: CallContext) -> list[dict] | None:
    """The library with names and playtime, None if it is private."""
    resp = await gw.get(
        API_LANE,
        OWNED_GAMES_URL,
        {"steamid": steam_id, "include_appinfo": 1, "include_played_free_games": 1, "format": "json"},
        ctx,
        keyed=True,
    )
    data = object_field(resp, "response")
    # A private library comes back as an empty "response"; a public one with no games
    # still carries game_count (0).
    if "games" not in data:
        return [] if "game_count" in data else None
    games = data["games"]
    if not isinstance(games, list) or not all(isinstance(g, dict) and isinstance(g.get("appid"), int) for g in games):
        raise SteamError(f"{label(OWNED_GAMES_URL)}: unexpected games list")
    return games


async def achievements(gw: Gateway, steam_id: int, app_id: int, ctx: CallContext) -> dict:
    """{"status": "ok", "unlocked": n, "total": m}; status "none" when the game has no
    achievements (400 "Requested app has no stats", or an empty list); "details_private"
    when the owner hides game details (403 "Profile is not public"): then every game of
    the profile answers the same, so the caller can stop asking."""
    resp = await gw.get(API_LANE, ACHIEVEMENTS_URL, {"steamid": steam_id, "appid": app_id}, ctx, keyed=True)
    if resp.status_code in (400, 403):
        # Only Steam's own JSON answer is definite; anything else is retried later.
        try:
            stats = resp.json()["playerstats"]
            error = str(stats.get("error", ""))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise SteamError(f"{label(ACHIEVEMENTS_URL)}: HTTP {resp.status_code}") from None
        if resp.status_code == 403 and "not public" in error.lower():
            return {"status": "details_private", "unlocked": None, "total": None}
        return {"status": "none", "unlocked": None, "total": None}

    stats = json_object(resp).get("playerstats")
    if not isinstance(stats, dict):
        raise SteamError(f"{label(ACHIEVEMENTS_URL)}: no 'playerstats' object in the answer")
    items = stats.get("achievements")
    if not stats.get("success") or not items:
        return {"status": "none", "unlocked": None, "total": None}
    if not isinstance(items, list):
        raise SteamError(f"{label(ACHIEVEMENTS_URL)}: unexpected achievements list")
    unlocked = sum(1 for a in items if isinstance(a, dict) and a.get("achieved") == 1)
    return {"status": "ok", "unlocked": unlocked, "total": len(items)}
