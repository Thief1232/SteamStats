"""Delivery of collected snapshots to games-service, which owns the history.

A snapshot is saved in SQLite first and deleted only after games-service answered 2xx,
so nothing is lost while games-service is down, redeploying, or does not have the
endpoint yet (404 means "not ready": keep it and try later). Snapshots go one at a time,
oldest first. A snapshot is sent again after a failure with the same snapshot_id, so
games-service must store each snapshot_id once and answer 2xx to a repeat.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import timedelta

import httpx

from src import http_client
from src.store import Store

log = logging.getLogger(__name__)

SNAPSHOTS_PATH = "/internal/ccu-snapshots"
# Snapshots not delivered for this long are dropped: about 4300 snapshots of the chart,
# some 15 MB.
MAX_AGE = timedelta(days=30)
FIRST_RETRY_SECONDS = 5
MAX_RETRY_SECONDS = 300
# With nothing to send, the loop also looks at the outbox this often.
IDLE_CHECK_SECONDS = 60


class Outbox:
    def __init__(
        self,
        store: Store,
        games_service_url: str,
        client: httpx.AsyncClient | None = None,
        now: Callable[[], float] = time.time,
    ):
        self.store = store
        self.url = games_service_url.rstrip("/") + SNAPSHOTS_PATH
        self._client = client
        self._now = now
        self._wake: asyncio.Event | None = None
        # For /v1/status and for logging only when the state changes.
        self.state = "idle"  # idle | sent | not_ready | failed
        self.last_attempt_at: float | None = None
        self.last_error: str | None = None
        self.delivered = 0  # since the start

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = http_client.new_client()
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def add(self, payload: dict) -> None:
        self.store.add_snapshot(payload["snapshot_id"], payload, self._now())
        if self._wake is not None:
            self._wake.set()

    def drop_expired(self) -> int:
        dropped = self.store.drop_snapshots_before(self._now() - MAX_AGE.total_seconds())
        if dropped:
            log.warning(
                "dropped %d CCU snapshots older than %d days: games-service did not take them",
                dropped, MAX_AGE.days,
            )
        return dropped

    async def deliver_once(self) -> str:
        """Send the oldest snapshot: "sent", "empty", "not_ready" (404) or "failed"."""
        self.drop_expired()
        row = self.store.oldest_snapshot()
        if row is None:
            return "empty"
        self.last_attempt_at = self._now()
        self.store.count_attempt(row.id)
        try:
            resp = await self.client.post(self.url, json=row.payload)
        except httpx.HTTPError as e:
            return self._set_state("failed", f"{type(e).__name__} {e}".strip())
        if 200 <= resp.status_code < 300:
            self.store.delete_snapshot(row.id)
            self.delivered += 1
            return self._set_state("sent", None)
        if resp.status_code == 404:
            return self._set_state("not_ready", "games-service has no POST " + SNAPSHOTS_PATH + " yet (404)")
        return self._set_state("failed", f"HTTP {resp.status_code}: {resp.text[:200]}")

    def _set_state(self, state: str, error: str | None) -> str:
        if state != self.state:
            waiting, _ = self.store.outbox_stats()
            if state == "sent":
                log.info("CCU snapshots are delivered to games-service again (%d waiting)", waiting)
            elif state == "not_ready":
                log.info("CCU snapshots are kept until games-service takes them: %s (%d waiting)", error, waiting)
            else:
                log.warning("CCU snapshot not delivered, will retry: %s (%d waiting)", error, waiting)
        self.state = state
        self.last_error = error
        return state

    async def run_forever(self) -> None:
        self._wake = asyncio.Event()
        delay = FIRST_RETRY_SECONDS
        while True:
            try:
                result = await self.deliver_once()
            except Exception:
                log.exception("CCU snapshot delivery failed")
                result = "failed"
            if result == "sent":
                delay = FIRST_RETRY_SECONDS
                await asyncio.sleep(0)
                continue
            if result == "empty":
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), IDLE_CHECK_SECONDS)
                except TimeoutError:
                    pass
                continue
            # A new snapshot does not make games-service answer: wait the full delay.
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_RETRY_SECONDS)
