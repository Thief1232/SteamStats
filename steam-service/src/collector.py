"""Scheduled collection. For now one job: players online in Steam's top 100, from the
chart, every 10 minutes (one call for the chart, one for the store names of the top
games list). Each run makes a CCU snapshot for games-service, which keeps the history.

Turned on by COLLECTOR_ENABLED=1; off by default, so a local stack does not call Steam
from the developer's home IP every 10 minutes.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Callable

from src.chart import Chart, ChartKeeper
from src.gateway import Gateway
from src.limiter import Priority, SteamError
from src.outbox import Outbox

log = logging.getLogger(__name__)

INTERVAL_SECONDS = 600
LAST_RUN_KEY = "collector_last_run_at"


def ccu_snapshot(chart: Chart, snapshot_id: str | None = None) -> dict:
    """What games-service receives: players of every app in the chart at taken_at."""
    return {
        "snapshot_id": snapshot_id or str(uuid.uuid4()),
        "taken_at": chart.taken_at.isoformat().replace("+00:00", "Z"),
        "source": "chart",
        "rows": [{"app_id": app_id, "players": players} for app_id, players in chart.ranks if players is not None],
    }


class Collector:
    def __init__(
        self,
        gw: Gateway,
        charts: ChartKeeper,
        outbox: Outbox,
        enabled: bool,
        interval_seconds: float = INTERVAL_SECONDS,
        now: Callable[[], float] = time.time,
    ):
        self.gw = gw
        self.charts = charts
        self.outbox = outbox
        self.enabled = enabled
        self.interval_seconds = interval_seconds
        self._now = now
        # Kept in SQLite: after a restart the next run waits for its time instead of
        # calling Steam at once (a container restarting in a loop must not do that).
        self.last_run_at: float | None = outbox.store.get_json(LAST_RUN_KEY)
        self.last_success_at: float | None = None
        self.last_error: str | None = None

    def seconds_to_next_run(self) -> float:
        if self.last_run_at is None:
            return 0.0
        return max(0.0, min(self.interval_seconds, self.last_run_at + self.interval_seconds - self._now()))

    async def run_once(self) -> bool:
        """One collection. False if Steam failed or is not to be called now: the run is
        skipped, the next one comes on schedule."""
        self.last_run_at = self._now()
        self.outbox.store.put_json(LAST_RUN_KEY, self.last_run_at)
        try:
            chart = await self.charts.refresh(self.gw.context(Priority.COLLECTOR))
        except SteamError as e:
            self.last_error = str(e)
            log.warning("CCU collection skipped: %s", e)
            return False
        self.outbox.add(ccu_snapshot(chart))
        self.last_success_at = self._now()
        self.last_error = None
        return True

    async def run_forever(self) -> None:
        wait = self.seconds_to_next_run()
        log.info("collector on: Steam chart every %d s, next in %d s", self.interval_seconds, wait)
        await asyncio.sleep(wait)
        while True:
            started = time.monotonic()
            try:
                await self.run_once()
            except Exception:
                log.exception("CCU collection failed")
            await asyncio.sleep(max(0.0, self.interval_seconds - (time.monotonic() - started)))
