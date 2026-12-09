"""Toolathlon Google Maps MCP Server supporting Places API (New) and Routes API.

Drop-in replacement for the archived ``@modelcontextprotocol/server-google-maps``
package. Exposes the exact same 7 MCP tools, input schemas, and JSON response
shapes so all existing benchmark tasks and evaluators work without modification.

Backend API mapping:
  * ``maps_search_places``    -> Places API (New) ``places:searchText``
  * ``maps_place_details``    -> Places API (New) ``places/{place_id}``
  * ``maps_directions``       -> Routes API ``directions/v2:computeRoutes``
  * ``maps_distance_matrix``  -> Routes API ``distanceMatrix/v2:computeRouteMatrix``
  * ``maps_geocode``          -> Geocoding API (unchanged)
  * ``maps_reverse_geocode``  -> Geocoding API (unchanged)
  * ``maps_elevation``        -> Elevation API (unchanged)

Backward compatibility:
  If a Places API (New) or Routes API request returns HTTP 403 (e.g. an older
  Google Cloud project that only has the legacy APIs enabled), this server
  automatically falls back to the corresponding legacy endpoint.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx
import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

# Endpoints
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
ELEVATION_URL = "https://maps.googleapis.com/maps/api/elevation/json"

PLACES_NEW_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_NEW_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"
ROUTES_COMPUTE_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
ROUTES_MATRIX_URL = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"

# Legacy fallback endpoints (for older GCP projects without Places New / Routes enabled)
LEGACY_PLACES_SEARCH_URL = "https://maps.googleapis.com/maps/api/place/textsearch/json"
LEGACY_PLACES_DETAILS_URL = "https://maps.googleapis.com/maps/api/place/details/json"
LEGACY_DIRECTIONS_URL = "https://maps.googleapis.com/maps/api/directions/json"
LEGACY_DISTANCE_MATRIX_URL = "https://maps.googleapis.com/maps/api/distancematrix/json"

# Field masks to minimize payload size and API billing
PLACES_SEARCH_FIELD_MASK = (
    "places.id,"
    "places.displayName,"
    "places.formattedAddress,"
    "places.location,"
    "places.rating,"
    "places.types"
)
PLACES_DETAILS_FIELD_MASK = (
    "id,"
    "displayName,"
    "formattedAddress,"
    "location,"
    "nationalPhoneNumber,"
    "internationalPhoneNumber,"
    "websiteUri,"
    "rating,"
    "reviews,"
    "regularOpeningHours"
)
ROUTES_DIRECTIONS_FIELD_MASK = (
    "routes.description,"
    "routes.distanceMeters,"
    "routes.duration,"
    "routes.localizedValues,"
    "routes.legs.distanceMeters,"
    "routes.legs.duration,"
    "routes.legs.localizedValues,"
    "routes.legs.steps.distanceMeters,"
    "routes.legs.steps.staticDuration,"
    "routes.legs.steps.localizedValues,"
    "routes.legs.steps.navigationInstruction,"
    "routes.legs.steps.travelMode"
)
ROUTES_MATRIX_FIELD_MASK = (
    "originIndex,"
    "destinationIndex,"
    "status,"
    "condition,"
    "distanceMeters,"
    "duration,"
    "localizedValues"
)

MODE_TO_ROUTES = {
    "driving": "DRIVE",
    "walking": "WALK",
    "bicycling": "BICYCLE",
    "transit": "TRANSIT",
}
ROUTES_TO_LEGACY_MODE = {
    "DRIVE": "DRIVING",
    "WALK": "WALKING",
    "BICYCLE": "BICYCLING",
    "TRANSIT": "TRANSIT",
}

_LATLNG_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$"
)

DEFAULT_TIMEOUT_SECONDS = 30.0

MAPS_TOOLS: list[types.Tool] = [
    types.Tool(
        name="maps_geocode",
        description="Convert an address into geographic coordinates",
        inputSchema={
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "The address to geocode",
                }
            },
            "required": ["address"],
        },
    ),
    types.Tool(
        name="maps_reverse_geocode",
        description="Convert coordinates into an address",
        inputSchema={
            "type": "object",
            "properties": {
                "latitude": {
                    "type": "number",
                    "description": "Latitude coordinate",
                },
                "longitude": {
                    "type": "number",
                    "description": "Longitude coordinate",
                },
            },
            "required": ["latitude", "longitude"],
        },
    ),
    types.Tool(
        name="maps_search_places",
        description="Search for places using Google Places API",
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query",
                },
                "location": {
                    "type": "object",
                    "properties": {
                        "latitude": {"type": "number"},
                        "longitude": {"type": "number"},
                    },
                    "description": "Optional center point for the search",
                },
                "radius": {
                    "type": "number",
                    "description": "Search radius in meters (max 50000)",
                },
            },
            "required": ["query"],
        },
    ),
    types.Tool(
        name="maps_place_details",
        description="Get detailed information about a specific place",
        inputSchema={
            "type": "object",
            "properties": {
                "place_id": {
                    "type": "string",
                    "description": "The place ID to get details for",
                }
            },
            "required": ["place_id"],
        },
    ),
    types.Tool(
        name="maps_distance_matrix",
        description="Calculate travel distance and time for multiple origins and destinations",
        inputSchema={
            "type": "object",
            "properties": {
                "origins": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Array of origin addresses or coordinates",
                },
                "destinations": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Array of destination addresses or coordinates",
                },
                "mode": {
                    "type": "string",
                    "description": "Travel mode (driving, walking, bicycling, transit)",
                    "enum": ["driving", "walking", "bicycling", "transit"],
                },
            },
            "required": ["origins", "destinations"],
        },
    ),
    types.Tool(
        name="maps_elevation",
        description="Get elevation data for locations on the earth",
        inputSchema={
            "type": "object",
            "properties": {
                "locations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "latitude": {"type": "number"},
                            "longitude": {"type": "number"},
                        },
                        "required": ["latitude", "longitude"],
                    },
                    "description": "Array of locations to get elevation for",
                }
            },
            "required": ["locations"],
        },
    ),
    types.Tool(
        name="maps_directions",
        description="Get directions between two points",
        inputSchema={
            "type": "object",
            "properties": {
                "origin": {
                    "type": "string",
                    "description": "Starting point address or coordinates",
                },
                "destination": {
                    "type": "string",
                    "description": "Ending point address or coordinates",
                },
                "mode": {
                    "type": "string",
                    "description": "Travel mode (driving, walking, bicycling, transit)",
                    "enum": ["driving", "walking", "bicycling", "transit"],
                },
            },
            "required": ["origin", "destination"],
        },
    ),
]


def _get_api_key() -> str:
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GOOGLE_MAPS_API_KEY environment variable is not set")
    return api_key


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:
        return f"HTTP {response.status_code}: {response.text}"

    # Streaming RPCs like computeRouteMatrix wrap errors in a 1-element JSON array.
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        payload = payload[0]

    if isinstance(payload, dict):
        if "error" in payload and isinstance(payload["error"], dict):
            msg = payload["error"].get("message") or payload["error"].get("status")
            if msg:
                return str(msg)
        if "error_message" in payload and payload["error_message"]:
            return str(payload["error_message"])
        if "status" in payload and payload["status"]:
            return str(payload["status"])
    return f"HTTP {response.status_code}"


def _to_route_waypoint(value: str) -> dict[str, Any]:
    text = value.strip()
    match = _LATLNG_RE.match(text)
    if match:
        return {
            "location": {
                "latLng": {
                    "latitude": float(match.group(1)),
                    "longitude": float(match.group(2)),
                }
            }
        }
    if text.lower().startswith("place_id:"):
        return {"placeId": text[len("place_id:") :].strip()}
    return {"address": text}


def _parse_duration_seconds(duration_str: str | None) -> int:
    if not duration_str:
        return 0
    cleaned = duration_str.strip()
    if cleaned.endswith("s"):
        cleaned = cleaned[:-1]
    try:
        return int(round(float(cleaned)))
    except ValueError:
        return 0


def _format_distance(meters: int, localized_text: str | None = None) -> str:
    if localized_text:
        return localized_text
    if meters >= 1000:
        return f"{meters / 1000:.1f} km"
    return f"{meters} m"


def _format_duration(seconds: int, localized_text: str | None = None) -> str:
    if localized_text:
        return localized_text
    if seconds < 60:
        return f"{seconds} secs"
    minutes = round(seconds / 60)
    if minutes < 60:
        unit = "min" if minutes == 1 else "mins"
        return f"{minutes} {unit}"
    hours, rem_mins = divmod(minutes, 60)
    h_unit = "hour" if hours == 1 else "hours"
    if rem_mins == 0:
        return f"{hours} {h_unit}"
    m_unit = "min" if rem_mins == 1 else "mins"
    return f"{hours} {h_unit} {rem_mins} {m_unit}"


def _parse_iso_timestamp(value: str | None) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except ValueError:
        return None


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _format_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


async def handle_geocode(
    client: httpx.AsyncClient, api_key: str, address: str
) -> dict[str, Any]:
    response = await client.get(
        GEOCODE_URL,
        params={"address": address, "key": api_key},
    )
    data = response.json()
    if data.get("status") != "OK" or not data.get("results"):
        raise RuntimeError(
            f"Geocoding failed: {data.get('error_message') or data.get('status')}"
        )
    first = data["results"][0]
    return {
        "location": first["geometry"]["location"],
        "formatted_address": first["formatted_address"],
        "place_id": first["place_id"],
    }


async def handle_reverse_geocode(
    client: httpx.AsyncClient, api_key: str, latitude: float, longitude: float
) -> dict[str, Any]:
    response = await client.get(
        GEOCODE_URL,
        params={"latlng": f"{latitude},{longitude}", "key": api_key},
    )
    data = response.json()
    if data.get("status") != "OK" or not data.get("results"):
        raise RuntimeError(
            f"Reverse geocoding failed: {data.get('error_message') or data.get('status')}"
        )
    first = data["results"][0]
    return {
        "formatted_address": first["formatted_address"],
        "place_id": first["place_id"],
        "address_components": first.get("address_components", []),
    }


async def _handle_place_search_legacy(
    client: httpx.AsyncClient,
    api_key: str,
    query: str,
    location: dict[str, float] | None = None,
    radius: float | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"query": query, "key": api_key}
    if location is not None:
        params["location"] = f"{location['latitude']},{location['longitude']}"
    if radius is not None:
        params["radius"] = str(radius)

    response = await client.get(LEGACY_PLACES_SEARCH_URL, params=params)
    data = response.json()
    if data.get("status") != "OK":
        raise RuntimeError(
            f"Place search failed: {data.get('error_message') or data.get('status')}"
        )

    places = []
    for place in data.get("results", []):
        places.append(
            _drop_none(
                {
                    "name": place.get("name"),
                    "formatted_address": place.get("formatted_address"),
                    "location": (place.get("geometry") or {}).get("location"),
                    "place_id": place.get("place_id"),
                    "rating": place.get("rating"),
                    "types": place.get("types", []),
                }
            )
        )
    return {"places": places}


async def handle_place_search(
    client: httpx.AsyncClient,
    api_key: str,
    query: str,
    location: dict[str, float] | None = None,
    radius: float | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"textQuery": query}
    if location is not None:
        clamped_radius = float(min(max(radius if radius is not None else 5000.0, 1.0), 50000.0))
        body["locationBias"] = {
            "circle": {
                "center": {
                    "latitude": float(location["latitude"]),
                    "longitude": float(location["longitude"]),
                },
                "radius": clamped_radius,
            }
        }

    response = await client.post(
        PLACES_NEW_SEARCH_URL,
        headers={
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": PLACES_SEARCH_FIELD_MASK,
            "Content-Type": "application/json",
        },
        json=body,
    )

    if response.status_code == 403:
        primary_err = _extract_error_message(response)
        try:
            return await _handle_place_search_legacy(
                client, api_key, query, location, radius
            )
        except Exception:
            raise RuntimeError(f"Place search failed: {primary_err}")

    if response.status_code >= 400:
        raise RuntimeError(f"Place search failed: {_extract_error_message(response)}")

    data = response.json()
    places = []
    for place in data.get("places", []):
        loc = place.get("location") or {}
        lat_lng = (
            {"lat": loc["latitude"], "lng": loc["longitude"]}
            if "latitude" in loc and "longitude" in loc
            else None
        )
        places.append(
            _drop_none(
                {
                    "name": (place.get("displayName") or {}).get("text", ""),
                    "formatted_address": place.get("formattedAddress", ""),
                    "location": lat_lng,
                    "place_id": place.get("id", ""),
                    "rating": place.get("rating"),
                    "types": place.get("types", []),
                }
            )
        )
    return {"places": places}


async def _handle_place_details_legacy(
    client: httpx.AsyncClient, api_key: str, place_id: str
) -> dict[str, Any]:
    response = await client.get(
        LEGACY_PLACES_DETAILS_URL,
        params={"place_id": place_id, "key": api_key},
    )
    data = response.json()
    if data.get("status") != "OK" or not data.get("result"):
        raise RuntimeError(
            f"Place details request failed: {data.get('error_message') or data.get('status')}"
        )
    res = data["result"]
    return _drop_none(
        {
            "name": res.get("name"),
            "formatted_address": res.get("formatted_address"),
            "location": (res.get("geometry") or {}).get("location"),
            "formatted_phone_number": res.get("formatted_phone_number"),
            "website": res.get("website"),
            "rating": res.get("rating"),
            "reviews": res.get("reviews"),
            "opening_hours": res.get("opening_hours"),
        }
    )


async def handle_place_details(
    client: httpx.AsyncClient, api_key: str, place_id: str
) -> dict[str, Any]:
    clean_id = place_id.strip()
    if clean_id.startswith("places/"):
        clean_id = clean_id[len("places/") :]

    url = PLACES_NEW_DETAILS_URL.format(place_id=quote(clean_id, safe=""))
    response = await client.get(
        url,
        headers={
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": PLACES_DETAILS_FIELD_MASK,
        },
    )

    if response.status_code == 403:
        primary_err = _extract_error_message(response)
        try:
            return await _handle_place_details_legacy(client, api_key, clean_id)
        except Exception:
            raise RuntimeError(f"Place details request failed: {primary_err}")

    if response.status_code >= 400:
        raise RuntimeError(
            f"Place details request failed: {_extract_error_message(response)}"
        )

    data = response.json()
    loc = data.get("location") or {}
    lat_lng = (
        {"lat": loc["latitude"], "lng": loc["longitude"]}
        if "latitude" in loc and "longitude" in loc
        else None
    )

    reviews = None
    if "reviews" in data:
        reviews = [
            _drop_none(
                {
                    "author_name": (r.get("authorAttribution") or {}).get(
                        "displayName", ""
                    ),
                    "rating": r.get("rating"),
                    "text": (r.get("text") or {}).get("text", ""),
                    "time": _parse_iso_timestamp(r.get("publishTime")),
                }
            )
            for r in data.get("reviews", [])
        ]

    opening_hours = None
    if "regularOpeningHours" in data and isinstance(data["regularOpeningHours"], dict):
        reg = data["regularOpeningHours"]
        opening_hours = _drop_none(
            {
                "weekday_text": reg.get("weekdayDescriptions", []),
                "open_now": reg.get("openNow"),
            }
        )

    return _drop_none(
        {
            "name": (data.get("displayName") or {}).get("text", ""),
            "formatted_address": data.get("formattedAddress", ""),
            "location": lat_lng,
            "formatted_phone_number": data.get("nationalPhoneNumber")
            or data.get("internationalPhoneNumber"),
            "website": data.get("websiteUri"),
            "rating": data.get("rating"),
            "reviews": reviews,
            "opening_hours": opening_hours,
        }
    )


async def _handle_distance_matrix_legacy(
    client: httpx.AsyncClient,
    api_key: str,
    origins: list[str],
    destinations: list[str],
    mode: str = "driving",
) -> dict[str, Any]:
    response = await client.get(
        LEGACY_DISTANCE_MATRIX_URL,
        params={
            "origins": "|".join(origins),
            "destinations": "|".join(destinations),
            "mode": mode,
            "key": api_key,
        },
    )
    data = response.json()
    if data.get("status") != "OK":
        raise RuntimeError(
            f"Distance matrix request failed: {data.get('error_message') or data.get('status')}"
        )

    return {
        "origin_addresses": data.get("origin_addresses", origins),
        "destination_addresses": data.get("destination_addresses", destinations),
        "results": [
            {
                "elements": [
                    _drop_none(
                        {
                            "status": el.get("status"),
                            "duration": el.get("duration"),
                            "distance": el.get("distance"),
                        }
                    )
                    for el in row.get("elements", [])
                ]
            }
            for row in data.get("rows", [])
        ],
    }


async def handle_distance_matrix(
    client: httpx.AsyncClient,
    api_key: str,
    origins: list[str],
    destinations: list[str],
    mode: str = "driving",
) -> dict[str, Any]:
    travel_mode = MODE_TO_ROUTES.get(mode, "DRIVE")
    body = {
        "origins": [{"waypoint": _to_route_waypoint(o)} for o in origins],
        "destinations": [{"waypoint": _to_route_waypoint(d)} for d in destinations],
        "travelMode": travel_mode,
        "languageCode": "en-US",
    }

    response = await client.post(
        ROUTES_MATRIX_URL,
        headers={
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": ROUTES_MATRIX_FIELD_MASK,
            "Content-Type": "application/json",
        },
        json=body,
    )

    if response.status_code == 403:
        primary_err = _extract_error_message(response)
        try:
            return await _handle_distance_matrix_legacy(
                client, api_key, origins, destinations, mode
            )
        except Exception:
            raise RuntimeError(f"Distance matrix request failed: {primary_err}")

    if response.status_code >= 400:
        raise RuntimeError(
            f"Distance matrix request failed: {_extract_error_message(response)}"
        )

    raw_elements = response.json()
    if not isinstance(raw_elements, list):
        raise RuntimeError("Distance matrix request failed: unexpected response format")

    grid: list[list[dict[str, Any]]] = [
        [{"status": "ZERO_RESULTS"} for _ in destinations] for _ in origins
    ]

    for item in raw_elements:
        o_idx = item.get("originIndex", 0)
        d_idx = item.get("destinationIndex", 0)
        if not (0 <= o_idx < len(origins) and 0 <= d_idx < len(destinations)):
            continue

        status_obj = item.get("status") or {}
        has_rpc_error = bool(status_obj.get("code"))
        condition = item.get("condition", "")

        if not has_rpc_error and condition == "ROUTE_EXISTS":
            dist_m = int(item.get("distanceMeters", 0))
            dur_s = _parse_duration_seconds(item.get("duration"))
            loc_vals = item.get("localizedValues") or {}
            grid[o_idx][d_idx] = {
                "status": "OK",
                "duration": {
                    "text": _format_duration(
                        dur_s, (loc_vals.get("duration") or {}).get("text")
                    ),
                    "value": dur_s,
                },
                "distance": {
                    "text": _format_distance(
                        dist_m, (loc_vals.get("distance") or {}).get("text")
                    ),
                    "value": dist_m,
                },
            }
        else:
            grid[o_idx][d_idx] = {
                "status": "NOT_FOUND"
                if condition == "ROUTE_NOT_FOUND"
                else "ZERO_RESULTS"
            }

    return {
        "origin_addresses": origins,
        "destination_addresses": destinations,
        "results": [{"elements": row} for row in grid],
    }


async def handle_elevation(
    client: httpx.AsyncClient,
    api_key: str,
    locations: list[dict[str, float]],
) -> dict[str, Any]:
    loc_str = "|".join(f"{loc['latitude']},{loc['longitude']}" for loc in locations)
    response = await client.get(
        ELEVATION_URL,
        params={"locations": loc_str, "key": api_key},
    )
    data = response.json()
    if data.get("status") != "OK":
        raise RuntimeError(
            f"Elevation request failed: {data.get('error_message') or data.get('status')}"
        )
    return {
        "results": [
            {
                "elevation": item.get("elevation"),
                "location": item.get("location"),
                "resolution": item.get("resolution"),
            }
            for item in data.get("results", [])
        ]
    }


async def _handle_directions_legacy(
    client: httpx.AsyncClient,
    api_key: str,
    origin: str,
    destination: str,
    mode: str = "driving",
) -> dict[str, Any]:
    response = await client.get(
        LEGACY_DIRECTIONS_URL,
        params={
            "origin": origin,
            "destination": destination,
            "mode": mode,
            "key": api_key,
        },
    )
    data = response.json()
    if data.get("status") != "OK":
        raise RuntimeError(
            f"Directions request failed: {data.get('error_message') or data.get('status')}"
        )

    routes = []
    for route in data.get("routes", []):
        legs = route.get("legs") or [{}]
        leg = legs[0]
        routes.append(
            {
                "summary": route.get("summary", ""),
                "distance": leg.get("distance"),
                "duration": leg.get("duration"),
                "steps": [
                    {
                        "instructions": step.get("html_instructions", ""),
                        "distance": step.get("distance"),
                        "duration": step.get("duration"),
                        "travel_mode": step.get("travel_mode", ""),
                    }
                    for step in leg.get("steps", [])
                ],
            }
        )
    return {"routes": routes}


async def handle_directions(
    client: httpx.AsyncClient,
    api_key: str,
    origin: str,
    destination: str,
    mode: str = "driving",
) -> dict[str, Any]:
    travel_mode = MODE_TO_ROUTES.get(mode, "DRIVE")
    body = {
        "origin": _to_route_waypoint(origin),
        "destination": _to_route_waypoint(destination),
        "travelMode": travel_mode,
        "languageCode": "en-US",
    }

    response = await client.post(
        ROUTES_COMPUTE_URL,
        headers={
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": ROUTES_DIRECTIONS_FIELD_MASK,
            "Content-Type": "application/json",
        },
        json=body,
    )

    if response.status_code == 403:
        primary_err = _extract_error_message(response)
        try:
            return await _handle_directions_legacy(
                client, api_key, origin, destination, mode
            )
        except Exception:
            raise RuntimeError(f"Directions request failed: {primary_err}")

    if response.status_code >= 400:
        raise RuntimeError(
            f"Directions request failed: {_extract_error_message(response)}"
        )

    data = response.json()
    raw_routes = data.get("routes", [])
    if not raw_routes:
        raise RuntimeError("Directions request failed: ZERO_RESULTS")

    routes = []
    for route in raw_routes:
        legs = route.get("legs") or [{}]
        leg = legs[0]
        dist_m = int(leg.get("distanceMeters", route.get("distanceMeters", 0)))
        dur_s = _parse_duration_seconds(leg.get("duration") or route.get("duration"))
        loc_vals = leg.get("localizedValues") or route.get("localizedValues") or {}

        steps = []
        for step in leg.get("steps", []):
            step_dist = int(step.get("distanceMeters", 0))
            step_dur = _parse_duration_seconds(step.get("staticDuration"))
            step_loc = step.get("localizedValues") or {}
            step_mode = step.get("travelMode") or travel_mode
            steps.append(
                {
                    "instructions": (
                        step.get("navigationInstruction") or {}
                    ).get("instructions", ""),
                    "distance": {
                        "text": _format_distance(
                            step_dist, (step_loc.get("distance") or {}).get("text")
                        ),
                        "value": step_dist,
                    },
                    "duration": {
                        "text": _format_duration(
                            step_dur,
                            (step_loc.get("staticDuration") or {}).get("text"),
                        ),
                        "value": step_dur,
                    },
                    "travel_mode": ROUTES_TO_LEGACY_MODE.get(step_mode, step_mode),
                }
            )

        routes.append(
            {
                "summary": route.get("description", ""),
                "distance": {
                    "text": _format_distance(
                        dist_m, (loc_vals.get("distance") or {}).get("text")
                    ),
                    "value": dist_m,
                },
                "duration": {
                    "text": _format_duration(
                        dur_s, (loc_vals.get("duration") or {}).get("text")
                    ),
                    "value": dur_s,
                },
                "steps": steps,
            }
        )

    return {"routes": routes}


def create_server(api_key: str | None = None) -> Server:
    server = Server("mcp-server/google-maps")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return MAPS_TOOLS

    @server.call_tool()
    async def call_tool(
        name: str, arguments: dict[str, Any] | None
    ) -> list[types.TextContent]:
        args = arguments or {}
        key = api_key if api_key is not None else _get_api_key()

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS) as client:
            if name == "maps_geocode":
                result = await handle_geocode(client, key, args["address"])
            elif name == "maps_reverse_geocode":
                result = await handle_reverse_geocode(
                    client, key, float(args["latitude"]), float(args["longitude"])
                )
            elif name == "maps_search_places":
                result = await handle_place_search(
                    client,
                    key,
                    args["query"],
                    location=args.get("location"),
                    radius=args.get("radius"),
                )
            elif name == "maps_place_details":
                result = await handle_place_details(client, key, args["place_id"])
            elif name == "maps_distance_matrix":
                result = await handle_distance_matrix(
                    client,
                    key,
                    args["origins"],
                    args["destinations"],
                    mode=args.get("mode", "driving"),
                )
            elif name == "maps_elevation":
                result = await handle_elevation(client, key, args["locations"])
            elif name == "maps_directions":
                result = await handle_directions(
                    client,
                    key,
                    args["origin"],
                    args["destination"],
                    mode=args.get("mode", "driving"),
                )
            else:
                raise ValueError(f"Unknown tool: {name}")

        return [types.TextContent(type="text", text=_format_json(result))]

    return server


async def _run_stdio() -> None:
    api_key = _get_api_key()
    server = create_server(api_key=api_key)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main() -> None:
    try:
        asyncio.run(_run_stdio())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
