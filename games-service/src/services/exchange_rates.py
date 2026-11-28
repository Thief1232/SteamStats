import logging
import time

from src.services.http import UpstreamError, get_json

log = logging.getLogger(__name__)

# ExchangeRate-API's open access: no key, updated once a day, asks for a link to it
# where the rates are shown (the price table has one).
RATES_URL = "https://open.er-api.com/v6/latest/USD"
RATES_TTL_SECONDS = 24 * 3600
_rates: tuple[float, dict[str, float]] | None = None  # (monotonic time fetched, rates)
# After a failed refresh the service is not asked again for this long; without it every
# price table shown while the service is down would ask it once more.
RATES_RETRY_SECONDS = 300
_failed_at: float | None = None  # monotonic time of the last failed refresh


async def get_usd_rates() -> dict[str, float] | None:
    """How many units of each currency one U.S. dollar buys. A stale copy is served if
    the service fails; None if it never answered."""
    global _rates, _failed_at
    if _rates is not None and time.monotonic() - _rates[0] < RATES_TTL_SECONDS:
        return _rates[1]
    if _failed_at is not None and time.monotonic() - _failed_at < RATES_RETRY_SECONDS:
        return _rates[1] if _rates is not None else None
    try:
        data = await get_json(RATES_URL, {})
        if data.get("result") != "success":
            raise UpstreamError(f"exchange rates: result {data.get('result')!r}")
        rates = {code: float(rate) for code, rate in data["rates"].items()}
    except (UpstreamError, KeyError, TypeError, ValueError, AttributeError) as e:
        log.warning("exchange rates not refreshed: %r", e)
        _failed_at = time.monotonic()
        return _rates[1] if _rates is not None else None
    _rates, _failed_at = (time.monotonic(), rates), None
    log.info("exchange rates refreshed: %d currencies", len(rates))
    return rates


def to_usd(cents: int | None, currency: str, rates: dict[str, float] | None) -> float | None:
    if cents is None or not rates or not rates.get(currency):
        return None
    return round(cents / 100 / rates[currency], 2)
