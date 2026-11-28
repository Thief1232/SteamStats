from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import GameInfo, GamePrice, GameStats


async def get_game_stats(session: AsyncSession, app_id: int) -> GameStats | None:
    # populate_existing: after an upsert the session may still hold the old row.
    return await session.get(GameStats, app_id, populate_existing=True)


async def upsert_game_stats(session: AsyncSession, row: dict) -> None:
    stmt = insert(GameStats).values(row)
    stmt = stmt.on_conflict_do_update(
        index_elements=[GameStats.app_id],
        set_={
            "name": stmt.excluded.name,
            "owners_min": stmt.excluded.owners_min,
            "owners_max": stmt.excluded.owners_max,
            "average_playtime_forever": stmt.excluded.average_playtime_forever,
            "median_playtime_forever": stmt.excluded.median_playtime_forever,
            "ccu": stmt.excluded.ccu,
            "positive": stmt.excluded.positive,
            "negative": stmt.excluded.negative,
            "last_fetched_at": stmt.excluded.last_fetched_at,
        },
    )
    await session.execute(stmt)
    await session.commit()


async def get_game_info(session: AsyncSession, app_id: int) -> GameInfo | None:
    return await session.get(GameInfo, app_id, populate_existing=True)


async def upsert_game_info(session: AsyncSession, row: dict) -> None:
    stmt = insert(GameInfo).values(row)
    stmt = stmt.on_conflict_do_update(
        index_elements=[GameInfo.app_id],
        set_={k: stmt.excluded[k] for k in row if k != "app_id"},
    )
    await session.execute(stmt)
    await session.commit()


async def get_game_prices(session: AsyncSession, app_id: int) -> list[GamePrice]:
    result = await session.execute(
        select(GamePrice)
        .where(GamePrice.app_id == app_id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def upsert_game_prices(session: AsyncSession, rows: list[dict]) -> None:
    if not rows:
        return
    stmt = insert(GamePrice).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=[GamePrice.app_id, GamePrice.currency],
        set_={k: stmt.excluded[k] for k in rows[0] if k not in ("app_id", "currency")},
    )
    await session.execute(stmt)
    await session.commit()
