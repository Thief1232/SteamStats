from pydantic import BaseModel

from src.db.models import GameInfo, GamePrice, GameStats


class GameSearchResult(BaseModel):
    app_id: int
    name: str


class TopGame(BaseModel):
    app_id: int
    name: str
    players: int | None  # in game right now
    positive_percent: int | None  # share of positive Steam reviews, None without reviews


class GameResponse(BaseModel):
    app_id: int
    name: str
    # From the Steam store (empty / None if the store has no page for the game).
    developers: list[str]
    genres: list[str]
    release_date: str | None  # as the store writes it: "Feb 24, 2022", "Coming soon"
    is_free: bool
    review_count: int
    review_percent: int | None
    review_label: str | None  # "Very Positive", ...
    players: int | None  # in game right now
    # SteamSPY's estimates, None if it has no data for the game.
    owners_min: int | None
    owners_max: int | None
    average_playtime: int | None  # minutes, all time
    median_playtime: int | None

    @classmethod
    def build(
        cls, app_id: int, info: GameInfo | None, spy: GameStats | None, players: int | None
    ) -> "GameResponse":
        return cls(
            app_id=app_id,
            name=info.name if info else spy.name,
            developers=info.developers if info else [],
            genres=info.genres if info else [],
            release_date=info.release_date if info else None,
            is_free=info.is_free if info else False,
            review_count=info.review_count if info else 0,
            review_percent=info.review_percent if info else None,
            review_label=info.review_label if info else None,
            players=players,
            owners_min=spy.owners_min if spy else None,
            owners_max=spy.owners_max if spy else None,
            average_playtime=spy.average_playtime_forever if spy else None,
            median_playtime=spy.median_playtime_forever if spy else None,
        )


class PriceRow(BaseModel):
    currency: str  # "USD"
    currency_name: str  # "U.S. Dollar"
    formatted: str | None  # as the store shows it; None if not sold in that currency
    final_cents: int | None
    initial_cents: int | None  # before the discount
    discount_pct: int | None
    usd: float | None  # the final price in U.S. dollars, None without exchange rates

    @classmethod
    def build(cls, currency: str, currency_name: str, row: GamePrice | None, usd: float | None):
        return cls(
            currency=currency,
            currency_name=currency_name,
            formatted=row.formatted if row else None,
            final_cents=row.final_cents if row else None,
            initial_cents=row.initial_cents if row else None,
            discount_pct=row.discount_pct if row else None,
            usd=usd,
        )
