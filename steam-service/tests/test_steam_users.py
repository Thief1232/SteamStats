"""backend's Steam calls, with the answers Steam really gives (ported from backend's
tests of its old steam_client)."""

import httpx
import pytest
from conftest import run

from src import steam_users
from src.limiter import Priority, SteamError

STEAM_ID = 76561197960287930


def ctx(gateway):
    return gateway.context(Priority.USER)


# --- ResolveVanityURL -------------------------------------------------------------------


def test_resolve_vanity_success(steam, gateway):
    steam.on("/ResolveVanityURL/v1/", httpx.Response(200, json={"response": {"success": 1, "steamid": str(STEAM_ID)}}))

    assert run(steam_users.resolve_vanity(gateway, "gabelogannewell", ctx(gateway))) == str(STEAM_ID)
    assert steam.requests[0].url.params["vanityurl"] == "gabelogannewell"


def test_resolve_vanity_not_found(steam, gateway):
    steam.on("/ResolveVanityURL/v1/", httpx.Response(200, json={"response": {"success": 42, "message": "No match"}}))

    assert run(steam_users.resolve_vanity(gateway, "nobody", ctx(gateway))) is None


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, text="<html>Unauthorized</html>"),
        httpx.Response(200, json={"response": {"success": 1}}),  # no steamid
        httpx.Response(200, text="not json"),
    ],
)
def test_resolve_vanity_broken_answer_is_a_steam_error(steam, gateway, answer):
    steam.on("/ResolveVanityURL/v1/", answer)

    with pytest.raises(SteamError):
        run(steam_users.resolve_vanity(gateway, "x", ctx(gateway)))


# --- GetPlayerSummaries -----------------------------------------------------------------

PLAYER = {
    "steamid": str(STEAM_ID),
    "personaname": "Rabscuttle",
    "profileurl": "https://steamcommunity.com/id/rabscuttle/",
    "avatarfull": "https://avatars.steamstatic.com/x_full.jpg",
    "communityvisibilitystate": 3,
    "timecreated": 1063407589,
    "gameextrainfo": "Dota 2",  # not used today, passed through
}


def test_player_summary(steam, gateway):
    steam.on("/GetPlayerSummaries/v2/", httpx.Response(200, json={"response": {"players": [PLAYER]}}))

    assert run(steam_users.player_summary(gateway, STEAM_ID, ctx(gateway))) == PLAYER
    assert steam.requests[0].url.params["steamids"] == str(STEAM_ID)


def test_player_summary_unknown_player(steam, gateway):
    steam.on("/GetPlayerSummaries/v2/", httpx.Response(200, json={"response": {"players": []}}))

    assert run(steam_users.player_summary(gateway, STEAM_ID, ctx(gateway))) is None


def test_player_summary_without_a_name_is_a_steam_error(steam, gateway):
    broken = {k: v for k, v in PLAYER.items() if k != "personaname"}
    steam.on("/GetPlayerSummaries/v2/", httpx.Response(200, json={"response": {"players": [broken]}}))

    with pytest.raises(SteamError):
        run(steam_users.player_summary(gateway, STEAM_ID, ctx(gateway)))


# --- GetOwnedGames ----------------------------------------------------------------------


def test_owned_games_private_library_is_none(steam, gateway):
    # A private library comes back as an empty "response".
    steam.on("/GetOwnedGames/v1/", httpx.Response(200, json={"response": {}}))

    assert run(steam_users.owned_games(gateway, STEAM_ID, ctx(gateway))) is None


def test_owned_games_empty_public_library_is_an_empty_list(steam, gateway):
    steam.on("/GetOwnedGames/v1/", httpx.Response(200, json={"response": {"game_count": 0}}))

    assert run(steam_users.owned_games(gateway, STEAM_ID, ctx(gateway))) == []


def test_owned_games(steam, gateway):
    games = [{"appid": 10, "name": "Counter-Strike", "playtime_forever": 32, "img_icon_url": "6b0312"}]
    steam.on("/GetOwnedGames/v1/", httpx.Response(200, json={"response": {"game_count": 1, "games": games}}))

    assert run(steam_users.owned_games(gateway, STEAM_ID, ctx(gateway))) == games
    params = steam.requests[0].url.params
    assert (params["include_appinfo"], params["include_played_free_games"]) == ("1", "1")


@pytest.mark.parametrize("games", [None, "x", [{"name": "no appid"}]])
def test_owned_games_broken_list_is_a_steam_error(steam, gateway, games):
    steam.on("/GetOwnedGames/v1/", httpx.Response(200, json={"response": {"game_count": 1, "games": games}}))

    with pytest.raises(SteamError):
        run(steam_users.owned_games(gateway, STEAM_ID, ctx(gateway)))


# --- GetPlayerAchievements --------------------------------------------------------------


def achievements(gateway):
    return run(steam_users.achievements(gateway, STEAM_ID, 620, gateway.context(Priority.BULK)))


def test_achievements_are_counted(steam, gateway):
    steam.on(
        "/GetPlayerAchievements/v1/",
        httpx.Response(
            200,
            json={
                "playerstats": {
                    "success": True,
                    "achievements": [{"apiname": "a", "achieved": 1}, {"apiname": "b", "achieved": 0}],
                }
            },
        ),
    )

    assert achievements(gateway) == {"status": "ok", "unlocked": 1, "total": 2}
    assert steam.requests[0].url.params["appid"] == "620"


def test_game_without_achievements(steam, gateway):
    steam.on("/GetPlayerAchievements/v1/", httpx.Response(200, json={"playerstats": {"success": True}}))

    assert achievements(gateway)["status"] == "none"


@pytest.mark.parametrize("status", [400, 403])
def test_steams_own_json_no_is_a_definite_answer(steam, gateway, status):
    # 400: "Requested app has no stats"; a 403 that is not about privacy. Both JSON.
    steam.on("/GetPlayerAchievements/v1/", httpx.Response(status, json={"playerstats": {"success": False}}))

    assert achievements(gateway) == {"status": "none", "unlocked": None, "total": None}


def test_hidden_game_details(steam, gateway):
    body = {"playerstats": {"error": "Profile is not public", "success": False}}
    steam.on("/GetPlayerAchievements/v1/", httpx.Response(403, json=body))

    assert achievements(gateway)["status"] == "details_private"
    assert gateway.ban.remaining() == 0  # Steam's answer, not a CDN block


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(400, json={"error": "bad request"}),  # not Steam's playerstats answer
        httpx.Response(200, json={"unexpected": {}}),
        httpx.Response(200, json={"playerstats": "x"}),
        httpx.Response(500),
    ],
)
def test_achievements_unclear_answers_are_steam_errors(steam, gateway, answer):
    steam.on("/GetPlayerAchievements/v1/", answer)

    with pytest.raises(SteamError):
        achievements(gateway)
