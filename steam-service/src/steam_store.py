"""What games-service asks for: store info, prices, players, search. Keyless methods.

The answers keep the shapes games-service's old steam_store functions returned.
"""

import asyncio
import json
import logging
from datetime import datetime, timezone

from src.gateway import API_LANE, STORE_LANE, CallContext, Gateway, json_object, label, object_field
from src.limiter import SteamError

log = logging.getLogger(__name__)

ITEMS_URL = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
PLAYERS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
SEARCH_URL = "https://store.steampowered.com/api/storesearch/"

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


async def store_items(
    gw: Gateway, app_ids: list[int], country_code: str, data_request: dict, ctx: CallContext
) -> list[dict]:
    """Store items as GetItems returns them (in its own order, not the asked one). Every
    asked app gets an item whose `id` is its number; one the store has no page for comes
    back with an empty name and appid 0 (seen live), so items are matched by `id`."""
    request = {
        "ids": [{"appid": a} for a in app_ids],
        "context": {"language": "english", "country_code": country_code},
        "data_request": data_request,
    }
    resp = await gw.get(API_LANE, ITEMS_URL, {"input_json": json.dumps(request)}, ctx)
    items = object_field(resp, "response").get("store_items", [])
    if not isinstance(items, list):
        raise SteamError(f"{label(ITEMS_URL)}: unexpected store_items")
    return [it for it in items if isinstance(it, dict)]


async def _store_item(gw: Gateway, app_id: int, country_code: str, data_request: dict, ctx: CallContext) -> dict:
    """The app's store item, without a name if the store has no page for it. An answer
    without the app at all (an empty `response`, as Steam sometimes gives) is a failure,
    not "no page" or "not sold"."""
    items = await store_items(gw, [app_id], country_code, data_request, ctx)
    item = next((it for it in items if it.get("id") == app_id), None)
    if item is None:
        raise SteamError(f"{label(ITEMS_URL)}: no item for app {app_id} in the answer")
    return item


async def store_info(gw: Gateway, app_id: int, ctx: CallContext) -> dict | None:
    """Name, developers, genres, release date and reviews from the US store; None if the
    store has no page for the app. Two Steam calls: genres exist only in the old store
    API. genres is None if that second call failed: the rest is still worth showing."""
    item = await _store_item(
        gw, app_id, "US", {"include_basic_info": True, "include_release": True, "include_reviews": True}, ctx
    )
    name = item.get("name")
    if not name or not isinstance(name, str):
        return None
    try:
        details = await _appdetails(gw, app_id, ctx)
        genres = [
            g["description"]
            for g in details.get("genres") or []
            if isinstance(g, dict) and isinstance(g.get("description"), str) and g["description"]
        ]
    except SteamError as e:  # appdetails is the endpoint Steam limits hardest
        log.warning("genres of app %s: %s", app_id, e)
        details, genres = {}, None

    reviews = _dict(_dict(item.get("reviews")).get("summary_filtered"))
    review_count = reviews.get("review_count") if isinstance(reviews.get("review_count"), int) else 0
    developers = _dict(item.get("basic_info")).get("developers") or []
    return {
        "name": name,
        "developers": [
            d["name"] for d in developers if isinstance(d, dict) and isinstance(d.get("name"), str) and d["name"]
        ],
        "genres": genres,
        "release_date": _release_text(details, item),
        "is_free": bool(item.get("is_free")),
        "review_count": review_count,
        "review_percent": _of_type(reviews.get("percent_positive"), int) if review_count else None,
        "review_label": _of_type(reviews.get("review_score_label"), str) if review_count else None,
    }


def _of_type(value, kind: type):
    return value if isinstance(value, kind) else None


async def _appdetails(gw: Gateway, app_id: int, ctx: CallContext) -> dict:
    """The app's entry in the old store API, {} if it has none."""
    resp = await gw.get(STORE_LANE, APPDETAILS_URL, {"appids": app_id, "cc": "us", "l": "english"}, ctx)
    entry = json_object(resp).get(str(app_id))
    if not isinstance(entry, dict):
        raise SteamError(f"{label(APPDETAILS_URL)}: no entry for app {app_id} in the answer")
    return _dict(entry.get("data")) if entry.get("success") else {}


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _release_text(details: dict, item: dict) -> str | None:
    # As the store writes it: "Feb 24, 2022", or "Coming soon" / "Q1 2027" if unreleased.
    text = _dict(details.get("release_date")).get("date")
    if isinstance(text, str) and text:
        return text
    timestamp = _dict(item.get("release")).get("steam_release_date")
    if not isinstance(timestamp, int) or not timestamp:
        return None
    day = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    return f"{day:%b} {day.day}, {day.year}"


async def price(gw: Gateway, app_id: int, country_code: str, ctx: CallContext) -> dict:
    """The app's price in that country's store. final_cents is None if it is not sold
    there (or is free). Cents for every currency, yen and dong included: ¥9,020 is 902000."""
    item = await _store_item(gw, app_id, country_code, {}, ctx)
    option = _dict(item.get("best_purchase_option"))
    try:
        final = option.get("final_price_in_cents")
        if final is None:
            return {"final_cents": None, "initial_cents": None, "discount_pct": None, "formatted": None}
        formatted = option.get("formatted_final_price")
        return {
            "final_cents": int(final),
            "initial_cents": int(option.get("original_price_in_cents") or final),
            "discount_pct": int(option.get("discount_pct") or 0),
            "formatted": formatted if isinstance(formatted, str) else None,
        }
    except (TypeError, ValueError) as e:
        raise SteamError(f"{label(ITEMS_URL)}: unexpected price ({e!r})") from e


async def prices(gw: Gateway, app_id: int, currencies: list[str], ctx: CallContext) -> dict[str, dict]:
    """currency -> price, one Steam call each. A currency whose call failed is left out
    (the caller keeps what it had for it)."""

    async def one(code: str):
        try:
            return code, await price(gw, app_id, COUNTRY_OF[code], ctx)
        except SteamError as e:
            log.warning("price of app %s in %s: %s", app_id, code, e)
            return code, None

    results = await asyncio.gather(*(one(code) for code in currencies))
    return {code: p for code, p in results if p is not None}


async def current_players(gw: Gateway, app_id: int, ctx: CallContext) -> int | None:
    """Players in game right now by GetNumberOfCurrentPlayers; None if Steam does not
    count them for this app: a 404 (Deadlock, seen on prod) or a result other than 1."""
    resp = await gw.get(API_LANE, PLAYERS_URL, {"appid": app_id}, ctx)
    if resp.status_code == 404:
        return None
    response = object_field(resp, "response")
    if response.get("result") != 1:
        return None
    count = response.get("player_count")
    if not isinstance(count, int):
        raise SteamError(f"{label(PLAYERS_URL)}: no player_count in a successful answer")
    return count


async def search(gw: Gateway, term: str, ctx: CallContext) -> list[dict]:
    """Steam's store search: app ids and names for a free-text game name."""
    resp = await gw.get(STORE_LANE, SEARCH_URL, {"term": term, "l": "english", "cc": "us"}, ctx)
    items = json_object(resp).get("items", [])
    if not isinstance(items, list):
        raise SteamError(f"{label(SEARCH_URL)}: unexpected items")
    return [
        {"app_id": it["id"], "name": it["name"]}
        for it in items
        if isinstance(it, dict) and isinstance(it.get("id"), int) and isinstance(it.get("name"), str)
    ]
