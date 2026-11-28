import asyncio
import time

import httpx

# One client for the whole process: reuses connections to Steam, SteamSPY and the
# exchange rate service instead of opening a new one per request.
_http: httpx.AsyncClient | None = None


class UpstreamError(Exception):
    """Steam, SteamSPY or the exchange rate service gave no usable answer. Retry later."""


class Pacer:
    """Spaces out calls to one upstream: at most one call per `interval` seconds."""

    def __init__(self, interval: float):
        self.interval = interval
        self._next_slot = 0.0

    async def wait(self) -> None:
        # No await between reading and moving the slot, so concurrent callers each
        # get their own slot without a lock.
        now = time.monotonic()
        slot = max(now, self._next_slot)
        self._next_slot = slot + self.interval
        if slot > now:
            await asyncio.sleep(slot - now)


def client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=10)
    return _http


async def close_client() -> None:
    global _http
    if _http is not None:
        await _http.aclose()
        _http = None


async def get_json(url: str, params: dict):
    try:
        resp = await client().get(url, params=params)
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError) as e:  # ValueError: body is not JSON
        raise UpstreamError(f"{url}: {e!r}") from e
