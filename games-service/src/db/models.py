from datetime import datetime

from sqlalchemy import TIMESTAMP, BigInteger, Boolean, Integer, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class GameStats(Base):
    __tablename__ = "game_stats"
    app_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    owners_min: Mapped[int | None] = mapped_column(BigInteger)
    owners_max: Mapped[int | None] = mapped_column(BigInteger)
    average_playtime_forever: Mapped[int | None] = mapped_column(Integer)
    median_playtime_forever: Mapped[int | None] = mapped_column(Integer)
    ccu: Mapped[int | None] = mapped_column(Integer)
    positive: Mapped[int | None] = mapped_column(Integer)
    negative: Mapped[int | None] = mapped_column(Integer)
    last_fetched_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)


class GameInfo(Base):
    """What the Steam store says about a game (US store, English)."""

    __tablename__ = "game_info"
    app_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    developers: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    genres: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    release_date: Mapped[str | None] = mapped_column(Text)  # as the store writes it
    is_free: Mapped[bool] = mapped_column(Boolean, nullable=False)
    review_count: Mapped[int] = mapped_column(Integer, nullable=False)
    review_percent: Mapped[int | None] = mapped_column(Integer)
    review_label: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)


class GamePrice(Base):
    """A game's current price in one currency. final_cents is NULL if it is not sold there."""

    __tablename__ = "game_prices"
    app_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    currency: Mapped[str] = mapped_column(Text, primary_key=True)
    final_cents: Mapped[int | None] = mapped_column(BigInteger)
    initial_cents: Mapped[int | None] = mapped_column(BigInteger)
    discount_pct: Mapped[int | None] = mapped_column(Integer)
    formatted: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
