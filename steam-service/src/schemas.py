"""Response bodies of the API. Steam's own objects (a player, an owned game) are passed
through as Steam gives them: the fields listed are the ones callers use today, the
others come along too (extra="allow")."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class ErrorBody(BaseModel):
    """503 (reason steam_error): Steam gave no usable answer; retry later.
    429: Steam is not called now; retry after retry_after seconds (also in Retry-After).
    steam_throttled: paused after Steam throttled us; budget_spent: the key's daily budget
    is spent; queue_timeout: no free slot before the request's deadline."""

    detail: str
    reason: Literal["steam_error", "steam_throttled", "budget_spent", "queue_timeout"]
    retry_after: int


class ResolvedVanity(BaseModel):
    steam_id: str | None  # SteamID64; null: no profile with this custom URL


class Player(BaseModel):
    model_config = ConfigDict(extra="allow")

    steamid: str
    personaname: str
    profileurl: str
    avatarfull: str | None = None
    timecreated: int | None = None
    communityvisibilitystate: int | None = None  # 3: public


class PlayerSummary(BaseModel):
    player: Player | None  # null: no such player


class OwnedGame(BaseModel):
    model_config = ConfigDict(extra="allow")

    appid: int
    name: str | None = None
    playtime_forever: int | None = None
    playtime_2weeks: int | None = None
    img_icon_url: str | None = None
    rtime_last_played: int | None = None


class OwnedGames(BaseModel):
    games: list[OwnedGame] | None  # null: the library is private


class Achievements(BaseModel):
    # ok: counts below; none: the game has no achievements; details_private: the owner
    # hides game details, every game of this profile answers the same
    status: Literal["ok", "none", "details_private"]
    unlocked: int | None
    total: int | None


class StoreInfo(BaseModel):
    name: str
    developers: list[str]
    genres: list[str] | None  # null: the genres call failed, the rest is still valid
    release_date: str | None  # as the store writes it: "Feb 24, 2022", "Coming soon"
    is_free: bool
    review_count: int
    review_percent: int | None
    review_label: str | None


class Price(BaseModel):
    final_cents: int | None  # null: not sold in that country's store (or free)
    initial_cents: int | None
    discount_pct: int | None
    formatted: str | None


class Players(BaseModel):
    players: int | None  # null: Steam does not count this game and it is not in the chart
    source: Literal["players_api", "chart"] | None


class TopGame(BaseModel):
    app_id: int
    name: str
    players: int | None
    positive_percent: int | None


class SearchResult(BaseModel):
    app_id: int
    name: str


class Health(BaseModel):
    status: Literal["ok"]


class WindowStatus(BaseModel):
    """A lane's cap on top of its pace: at most `limit` calls in any `seconds`."""

    limit: int
    seconds: int
    calls: int  # calls started in the last `seconds`


class LaneStatus(BaseModel):
    calls_per_second: float
    window: WindowStatus | None  # null: the pace is the only limit
    queued: dict[str, int]  # by priority: user, bulk, collector
    granted: int  # slots given since the start
    paused_for_seconds: int  # this lane's own pause (after HTTP 429)
    pause_length_seconds: int  # of the current or the next pause


class BanStatus(BaseModel):
    """The IP-wide pause after a CDN 403: every lane stops."""

    paused_for_seconds: int
    pause_length_seconds: int


class KeyBudgetStatus(BaseModel):
    day: str  # UTC
    used: int
    daily_budget: int


class ChartStatus(BaseModel):
    taken_at: str
    steam_last_update: int | None
    ranks: int
    games: int


class CollectorStatus(BaseModel):
    enabled: bool
    interval_seconds: int
    last_run_at: str | None
    last_success_at: str | None
    last_error: str | None


class OutboxStatus(BaseModel):
    waiting: int  # snapshots not yet delivered to games-service
    oldest_created_at: str | None
    state: Literal["idle", "sent", "not_ready", "failed"]
    last_attempt_at: str | None
    last_error: str | None
    delivered_since_start: int


class Status(BaseModel):
    lanes: dict[str, LaneStatus]
    ban: BanStatus
    key_budget: KeyBudgetStatus
    chart: ChartStatus | None
    collector: CollectorStatus
    outbox: OutboxStatus
