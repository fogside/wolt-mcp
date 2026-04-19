"""Wolt MCP server — thin wrapper over Wolt's public consumer endpoints."""

from __future__ import annotations

import logging
import os
from typing import Annotated, Any

import requests
from fastmcp import FastMCP
from pydantic import Field

LOG = logging.getLogger("wolt_mcp")

DEFAULT_LAT = float(os.environ.get("WOLT_DEFAULT_LAT", "59.4370"))
DEFAULT_LON = float(os.environ.get("WOLT_DEFAULT_LON", "24.7536"))
DEFAULT_LANGUAGE = os.environ.get("WOLT_LANGUAGE", "en")

LISTING_URL = "https://consumer-api.wolt.com/v1/pages/restaurants"
ASSORTMENT_URL = "https://consumer-api.wolt.com/consumer-api/consumer-assortment/v1/venues/slug/{slug}/assortment"

_session = requests.Session()
_session.headers.update(
    {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Origin": "https://wolt.com",
        "Referer": "https://wolt.com/",
        "x-platform": "web",
        "Accept": "application/json",
    }
)


def _get(url: str, params: dict | None = None, language: str = DEFAULT_LANGUAGE) -> dict:
    r = _session.get(
        url,
        params=params,
        headers={"Accept-Language": language},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def _parse_venue(venue: dict) -> dict[str, Any]:
    rating = venue.get("rating") or {}
    estimate = venue.get("estimate")
    if isinstance(estimate, dict):
        eta_min = estimate.get("estimate")
    else:
        eta_min = estimate
    price_range = venue.get("price_range")
    return {
        "name": venue.get("name"),
        "slug": venue.get("slug"),
        "id": venue.get("id"),
        "online": venue.get("online"),
        "rating": rating.get("score") if isinstance(rating, dict) else None,
        "rating_volume": rating.get("volume") if isinstance(rating, dict) else None,
        "eta_minutes": eta_min,
        "price_range": price_range,
        "tags": [t for t in (venue.get("tags") or []) if isinstance(t, str)],
        "short_description": venue.get("short_description"),
        "address": venue.get("address"),
        "delivery_price": (venue.get("delivery_price") or {}).get("title")
        if isinstance(venue.get("delivery_price"), dict)
        else venue.get("delivery_price"),
    }


mcp = FastMCP("wolt-mcp")


@mcp.tool(
    name="list_nearby",
    description=(
        "List Wolt venues near a location. Defaults to Tallinn center. "
        "Returns compact dicts with slug, rating, ETA, online status, tags. "
        "Use `query` to substring-match name/tags. Prices are not included here — call `get_menu` for a specific slug."
    ),
)
def list_nearby(
    lat: Annotated[float, Field(description="Latitude", ge=-90, le=90)] = DEFAULT_LAT,
    lon: Annotated[float, Field(description="Longitude", ge=-180, le=180)] = DEFAULT_LON,
    radius: Annotated[int, Field(description="Search radius in meters", ge=200, le=20000)] = 3000,
    query: Annotated[
        str | None,
        Field(description="Case-insensitive substring match against venue name and tags"),
    ] = None,
    only_open: Annotated[bool, Field(description="Filter to currently-online venues")] = False,
    min_rating: Annotated[
        float | None, Field(description="Minimum rating (0–10 scale)", ge=0, le=10)
    ] = None,
    max_results: Annotated[int, Field(description="Max venues to return", ge=1, le=200)] = 30,
    language: Annotated[str, Field(description="Wolt response language, e.g. 'en', 'et'")] = DEFAULT_LANGUAGE,
) -> list[dict]:
    data = _get(LISTING_URL, params={"lat": lat, "lon": lon, "radius": radius}, language=language)
    venues: list[dict] = []
    for section in data.get("sections", []):
        for item in section.get("items", []):
            v = item.get("venue")
            if v:
                venues.append(_parse_venue(v))

    seen: set[str] = set()
    deduped: list[dict] = []
    for v in venues:
        slug = v.get("slug") or ""
        if slug and slug not in seen:
            seen.add(slug)
            deduped.append(v)

    if query:
        q = query.lower()
        deduped = [
            v
            for v in deduped
            if q in (v.get("name") or "").lower()
            or any(q in t.lower() for t in v.get("tags", []))
        ]
    if only_open:
        deduped = [v for v in deduped if v.get("online")]
    if min_rating is not None:
        deduped = [v for v in deduped if (v.get("rating") or 0) >= min_rating]

    deduped.sort(key=lambda v: (v.get("rating") or 0), reverse=True)
    return deduped[:max_results]


@mcp.tool(
    name="get_menu",
    description=(
        "Fetch a venue's full menu by slug. Returns categories and items with prices in minor units "
        "(e.g. 2390 = 23.90 EUR in Estonia). Each item includes `price`, `original_price` (if discounted), "
        "`lowest_price` (30-day low used for compliance), `description`, `enabled`, and `tags`. "
        "A category named 'ERIPAKKUMISED' (Estonian) or similar typically holds current deals."
    ),
)
def get_menu(
    slug: Annotated[str, Field(description="Venue slug, e.g. 'vapiano-foorum'", min_length=2)],
    language: Annotated[str, Field(description="Preferred language code, e.g. 'en', 'et'")] = DEFAULT_LANGUAGE,
    include_disabled: Annotated[bool, Field(description="Include items marked disabled/out-of-stock")] = False,
) -> dict:
    data = _get(ASSORTMENT_URL.format(slug=slug), language=language)
    items_by_id: dict[str, dict] = {}
    for it in data.get("items", []):
        enabled = not (it.get("disabled_info") or {}).get("disabled")
        if not include_disabled and not enabled:
            continue
        lowest = it.get("lowest_price") or {}
        items_by_id[it["id"]] = {
            "id": it.get("id"),
            "name": it.get("name"),
            "description": it.get("description"),
            "price": it.get("price"),
            "original_price": it.get("original_price"),
            "lowest_price": lowest.get("price") if isinstance(lowest, dict) else None,
            "enabled": enabled,
            "tags": it.get("tags") or [],
        }

    categories: list[dict] = []
    for cat in data.get("categories", []):
        cat_items = [items_by_id[i] for i in cat.get("item_ids", []) if i in items_by_id]
        if not cat_items:
            continue
        categories.append(
            {
                "id": cat.get("id"),
                "name": cat.get("name"),
                "slug": cat.get("slug"),
                "description": cat.get("description"),
                "items": cat_items,
            }
        )

    uncategorised = [
        it for it in items_by_id.values()
        if not any(it["id"] in c.get("item_ids", []) for c in data.get("categories", []))
    ]

    return {
        "slug": slug,
        "assortment_id": data.get("assortment_id"),
        "primary_language": data.get("primary_language"),
        "selected_language": data.get("selected_language"),
        "available_languages": data.get("available_languages"),
        "categories": categories,
        "uncategorised_items": uncategorised,
        "item_count": len(items_by_id),
    }


def main() -> None:
    logging.basicConfig(level=os.environ.get("WOLT_MCP_LOG", "WARNING"))
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
