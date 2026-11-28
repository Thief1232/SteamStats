import asyncio
import json
import logging
from datetime import datetime, timezone

from src.services.http import Pacer, UpstreamError, get_json

log = logging.getLogger(__name__)

# Store and Web API endpoints that need no API key. Steam blocks IPs that send
# bursts, so this service stays within STEAM_CALLS_PER_SECOND in total. The budget is
# split in two queues: refreshing one game's prices takes 20 calls, and game pages, the
# top and the search should not wait behind them.
STEAM_CALLS_PER_SECOND = 5
PAGE_CALLS_PER_SECOND = 3  # game pages, top games, search
PRICE_CALLS_PER_SECOND = STEAM_CALLS_PER_SECOND - PAGE_CALLS_PER_SECOND  # price tables
steam_pacer = Pacer(1 / PAGE_CALLS_PER_SECOND)
prices_pacer = Pacer(1 / PRICE_CALLS_PER_SECOND)

ITEMS_URL = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
PLAYERS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"

# The price table: (currency, a country whose store sells in it, currency name).
CURRENCIES = [
    ("USD", "US", "U.S. Dollar"),
    ("GBP", "GB", "British Pound"),
    ("EUR", "DE", "Euro"),
    ("RUB", "RU", "Russian Ruble"),
    ("BRL", "BR", "Brazilian Real"),
    ("JPY", "JP", "Japanese Yen"),
    ("IDR", "ID", "Indonesian Rupiah"),
    ("MYR", "MY", "Malaysian Ringgit"),
    ("PHP", "PH", "Philippine Peso"),
    ("SGD", "SG", "Singapore Dollar"),
    ("THB", "TH", "Thai Baht"),
    ("VND", "VN", "Vietnamese Dong"),
    ("KRW", "KR", "South Korean Won"),
    ("UAH", "UA", "Ukrainian Hryvnia"),
    ("MXN", "MX", "Mexican Peso"),
    ("CAD", "CA", "Canadian Dollar"),
    ("AUD", "AU", "Australian Dollar"),
    ("NZD", "NZ", "New Zealand Dollar"),
    ("NOK", "NO", "Norwegian Krone"),
    ("PLN", "PL", "Polish Zloty"),
]
COUNTRY_OF = {code: country for code, country, _ in CURRENCIES}


async def steam_json(url: str, params: dict, pacer: Pacer | None = None):
    """A Steam call in its queue: `pacer`, the game pages' one by default."""
    await (pacer if pacer is not None else steam_pacer).wait()
    return await get_json(url, params)


async def get_store_items(
    app_ids: list[int], country_code: str, data_request: dict, pacer: Pacer | None = None
) -> list[dict]:
    """Store items as GetItems returns them (in its own order, not the asked one). Every
    asked app gets an item whose `id` is its number; one the store has no page for comes
    back with an empty name and appid 0 (seen live), so items are matched by `id`."""
    request = {
        "ids": [{"appid": a} for a in app_ids],
        "context": {"language": "english", "country_code": country_code},
        "data_request": data_request,
    }
    data = await steam_json(ITEMS_URL, {"input_json": json.dumps(request)}, pacer)
    try:
        items = data["response"].get("store_items", [])
    except (KeyError, TypeError, AttributeError) as e:
        raise UpstreamError(f"GetItems: unexpected answer ({e!r})") from e
    return [it for it in items if isinstance(it, dict)]


async def _get_store_item(
    app_id: int, country_code: str, data_request: dict, pacer: Pacer | None = None
) -> dict:
    """The app's store item, without a name if the store has no page for it. An answer
    without the app at all (an empty `response`, as Steam sometimes gives) is a failure,
    not "no page" or "not sold"."""
    items = await get_store_items([app_id], country_code, data_request, pacer)
    item = next((it for it in items if it.get("id") == app_id), None)
    if item is None:
        raise UpstreamError(f"GetItems: no item for app {app_id} in the answer")
    return item


async def fetch_store_info(app_id: int) -> dict | None:
    """Name, developers, genres, release date and reviews from the US store; None if the
    store has no page for the app. Two Steam calls: genres exist only in the old API.
    genres is None if that second call failed: the rest is still worth showing."""
    item = await _get_store_item(
        app_id, "US", {"include_basic_info": True, "include_release": True, "include_reviews": True}
    )
    if not item.get("name"):
        return None
    try:
        details = await _fetch_appdetails(app_id)
        genres = [
            g["description"]
            for g in details.get("genres") or []
            if isinstance(g, dict) and g.get("description")
        ]
    except UpstreamError as e:  # appdetails is the endpoint Steam limits hardest
        log.warning("genres of app %s: %s", app_id, e)
        details, genres = {}, None

    reviews = (item.get("reviews") or {}).get("summary_filtered") or {}
    review_count = reviews.get("review_count") or 0
    developers = (item.get("basic_info") or {}).get("developers") or []
    return {
        "name": item["name"],
        "developers": [d["name"] for d in developers if isinstance(d, dict) and d.get("name")],
        "genres": genres,
        "release_date": _release_text(details, item),
        "is_free": bool(item.get("is_free")),
        "review_count": review_count,
        "review_percent": reviews.get("percent_positive") if review_count else None,
        "review_label": reviews.get("review_score_label") if review_count else None,
    }


async def _fetch_appdetails(app_id: int) -> dict:
    """The app's entry in the old store API, {} if it has none."""
    data = await steam_json(APPDETAILS_URL, {"appids": app_id, "cc": "us", "l": "english"})
    try:
        entry = data[str(app_id)]
        return (entry.get("data") or {}) if entry.get("success") else {}
    except (KeyError, TypeError, AttributeError) as e:
        raise UpstreamError(f"appdetails: unexpected answer ({e!r})") from e


def _release_text(details: dict, item: dict) -> str | None:
    # As the store writes it: "Feb 24, 2022", or "Coming soon" / "Q1 2027" if unreleased.
    text = (details.get("release_date") or {}).get("date")
    if text:
        return text
    timestamp = (item.get("release") or {}).get("steam_release_date")
    if not timestamp:
        return None
    day = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    return f"{day:%b} {day.day}, {day.year}"


async def fetch_players(app_id: int) -> int | None:
    """Players in game right now; None if Steam does not count them for this app."""
    data = await steam_json(PLAYERS_URL, {"appid": app_id})
    try:
        response = data["response"]
        return response.get("player_count") if response.get("result") == 1 else None
    except (KeyError, TypeError, AttributeError) as e:
        raise UpstreamError(f"GetNumberOfCurrentPlayers: unexpected answer ({e!r})") from e


async def fetch_price(app_id: int, country_code: str) -> dict:
    """The app's price in that country's store. final_cents is None if it is not sold
    there (or is free). Cents for every currency, yen and dong included: ¥9,020 is 902000.
    Asked in the price queue."""
    item = await _get_store_item(app_id, country_code, {}, prices_pacer)
    option = item.get("best_purchase_option") or {}
    try:
        final = option.get("final_price_in_cents")
        if final is None:
            return {"final_cents": None, "initial_cents": None, "discount_pct": None, "formatted": None}
        return {
            "final_cents": int(final),
            "initial_cents": int(option.get("original_price_in_cents") or final),
            "discount_pct": int(option.get("discount_pct") or 0),
            "formatted": option.get("formatted_final_price"),
        }
    except (TypeError, ValueError) as e:
        raise UpstreamError(f"GetItems price: unexpected answer ({e!r})") from e


async def fetch_prices(app_id: int, currencies: list[str]) -> dict[str, dict]:
    """currency -> price for the given currencies, one Steam call each. A currency whose
    call failed is left out (the caller keeps what it had for it)."""

    async def one(code: str):
        try:
            return code, await fetch_price(app_id, COUNTRY_OF[code])
        except UpstreamError as e:
            log.warning("price of app %s in %s: %s", app_id, code, e)
            return code, None

    results = await asyncio.gather(*(one(code) for code in currencies))
    return {code: price for code, price in results if price is not None}
