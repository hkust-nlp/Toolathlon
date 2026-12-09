"""Unit and MCP stdio integration tests for utils.local_servers.google_maps_server."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from utils.local_servers import google_maps_server as gms


def _make_mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestGoogleMapsServerHandlers(unittest.IsolatedAsyncioTestCase):
    async def test_search_places_new_api_and_field_mask(self):
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.content.decode())
            return httpx.Response(
                200,
                json={
                    "places": [
                        {
                            "id": "ChIJD3uTd9hx5kcR1IQvGfr8dbk",
                            "displayName": {"text": "Louvre Museum", "languageCode": "en"},
                            "formattedAddress": "75001 Paris, France",
                            "location": {"latitude": 48.8606111, "longitude": 2.337644},
                            "rating": 4.7,
                            "types": ["museum", "tourist_attraction"],
                        }
                    ]
                },
            )

        async with _make_mock_client(handler) as client:
            result = await gms.handle_place_search(
                client,
                "test-key",
                "Louvre Museum, Paris, France",
                location={"latitude": 48.86, "longitude": 2.33},
                radius=2000,
            )

        self.assertEqual(captured["url"], gms.PLACES_NEW_SEARCH_URL)
        self.assertEqual(captured["headers"]["x-goog-api-key"], "test-key")
        self.assertEqual(
            captured["headers"]["x-goog-fieldmask"], gms.PLACES_SEARCH_FIELD_MASK
        )
        self.assertEqual(captured["body"]["textQuery"], "Louvre Museum, Paris, France")
        self.assertEqual(
            captured["body"]["locationBias"]["circle"]["radius"], 2000.0
        )

        # Matches trip-itinerary-generator/evaluation/maps_api.py expectations
        self.assertIn("places", result)
        place = result["places"][0]
        self.assertEqual(place["name"], "Louvre Museum")
        self.assertEqual(place["place_id"], "ChIJD3uTd9hx5kcR1IQvGfr8dbk")
        self.assertEqual(place["formatted_address"], "75001 Paris, France")
        self.assertEqual(place["location"], {"lat": 48.8606111, "lng": 2.337644})
        self.assertEqual(place["rating"], 4.7)
        self.assertEqual(place["types"], ["museum", "tourist_attraction"])

    async def test_search_places_403_falls_back_to_legacy(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if "places.googleapis.com" in str(request.url):
                return httpx.Response(
                    403,
                    json={
                        "error": {
                            "code": 403,
                            "message": "Places API (New) has not been used in project",
                            "status": "PERMISSION_DENIED",
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [
                        {
                            "name": "Louvre Museum",
                            "place_id": "legacy_id_1",
                            "formatted_address": "75001 Paris, France",
                            "geometry": {"location": {"lat": 48.86, "lng": 2.33}},
                            "rating": 4.7,
                            "types": ["museum"],
                        }
                    ],
                },
            )

        async with _make_mock_client(handler) as client:
            result = await gms.handle_place_search(client, "test-key", "Louvre")

        self.assertEqual(len(calls), 2)
        self.assertIn("places.googleapis.com", calls[0])
        self.assertIn("maps.googleapis.com/maps/api/place/textsearch/json", calls[1])
        self.assertEqual(result["places"][0]["place_id"], "legacy_id_1")

    async def test_place_details_new_api_and_opening_hours(self):
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            return httpx.Response(
                200,
                json={
                    "id": "ChIJD3uTd9hx5kcR1IQvGfr8dbk",
                    "displayName": {"text": "Louvre Museum"},
                    "formattedAddress": "75001 Paris, France",
                    "location": {"latitude": 48.8606111, "longitude": 2.337644},
                    "nationalPhoneNumber": "01 40 20 53 17",
                    "websiteUri": "https://www.louvre.fr/",
                    "rating": 4.7,
                    "reviews": [
                        {
                            "authorAttribution": {"displayName": "Alice"},
                            "rating": 5,
                            "text": {"text": "Amazing museum"},
                            "publishTime": "2026-01-01T00:00:00Z",
                        }
                    ],
                    "regularOpeningHours": {
                        "openNow": True,
                        "weekdayDescriptions": [
                            "Monday: 9:00 AM – 6:00 PM",
                            "Tuesday: Closed",
                            "Wednesday: 9:00 AM – 6:00 PM",
                            "Thursday: 9:00 AM – 6:00 PM",
                            "Friday: 9:00 AM – 9:00 PM",
                            "Saturday: 9:00 AM – 6:00 PM",
                            "Sunday: 9:00 AM – 6:00 PM",
                        ],
                    },
                },
            )

        async with _make_mock_client(handler) as client:
            result = await gms.handle_place_details(
                client, "test-key", "places/ChIJD3uTd9hx5kcR1IQvGfr8dbk"
            )

        self.assertEqual(
            captured["url"],
            "https://places.googleapis.com/v1/places/ChIJD3uTd9hx5kcR1IQvGfr8dbk",
        )
        self.assertEqual(
            captured["headers"]["x-goog-fieldmask"], gms.PLACES_DETAILS_FIELD_MASK
        )
        self.assertEqual(result["name"], "Louvre Museum")
        self.assertEqual(result["formatted_phone_number"], "01 40 20 53 17")
        self.assertEqual(result["website"], "https://www.louvre.fr/")
        self.assertEqual(result["opening_hours"]["weekday_text"][0], "Monday: 9:00 AM – 6:00 PM")
        self.assertEqual(result["opening_hours"]["weekday_text"][1], "Tuesday: Closed")
        self.assertTrue(result["opening_hours"]["open_now"])
        self.assertEqual(result["reviews"][0]["author_name"], "Alice")
        self.assertIsInstance(result["reviews"][0]["time"], int)

    async def test_directions_routes_api_and_evaluator_shape(self):
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = json.loads(request.content.decode())
            return httpx.Response(
                200,
                json={
                    "routes": [
                        {
                            "description": "Walnut St",
                            "distanceMeters": 320,
                            "duration": "240s",
                            "legs": [
                                {
                                    "distanceMeters": 320,
                                    "duration": "240s",
                                    "localizedValues": {
                                        "distance": {"text": "0.2 mi"},
                                        "duration": {"text": "4 mins"},
                                    },
                                    "steps": [
                                        {
                                            "distanceMeters": 320,
                                            "staticDuration": "240s",
                                            "navigationInstruction": {
                                                "instructions": "Head east on Walnut St"
                                            },
                                            "travelMode": "WALK",
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                },
            )

        async with _make_mock_client(handler) as client:
            result = await gms.handle_directions(
                client,
                "test-key",
                "Penn Bookstore, Philadelphia, PA",
                "39.9522,-75.1932",
                mode="walking",
            )

        self.assertEqual(captured["url"], gms.ROUTES_COMPUTE_URL)
        self.assertEqual(captured["body"]["travelMode"], "WALK")
        self.assertEqual(
            captured["body"]["origin"], {"address": "Penn Bookstore, Philadelphia, PA"}
        )
        self.assertEqual(
            captured["body"]["destination"],
            {"location": {"latLng": {"latitude": 39.9522, "longitude": -75.1932}}},
        )

        # Matches upenn-campus-route/evaluation/main.py expectations
        route = result["routes"][0]
        self.assertEqual(route["summary"], "Walnut St")
        self.assertEqual(route["duration"]["value"], 240)
        self.assertEqual(route["distance"]["text"], "0.2 mi")
        self.assertEqual(route["distance"]["value"], 320)
        self.assertEqual(route["steps"][0]["travel_mode"], "WALKING")
        self.assertEqual(route["steps"][0]["instructions"], "Head east on Walnut St")

    async def test_directions_403_falls_back_to_legacy(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if "routes.googleapis.com" in str(request.url):
                return httpx.Response(403, json={"error": {"message": "Routes disabled"}})
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "routes": [
                        {
                            "summary": "Legacy Route",
                            "legs": [
                                {
                                    "distance": {"text": "0.3 mi", "value": 480},
                                    "duration": {"text": "6 mins", "value": 360},
                                    "steps": [],
                                }
                            ],
                        }
                    ],
                },
            )

        async with _make_mock_client(handler) as client:
            result = await gms.handle_directions(client, "test-key", "A", "B", mode="walking")

        self.assertEqual(len(calls), 2)
        self.assertEqual(result["routes"][0]["summary"], "Legacy Route")
        self.assertEqual(result["routes"][0]["duration"]["value"], 360)

    async def test_distance_matrix_routes_api_and_grid_order(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=[
                    {
                        "originIndex": 0,
                        "destinationIndex": 1,
                        "condition": "ROUTE_NOT_FOUND",
                        "status": {},
                    },
                    {
                        "originIndex": 0,
                        "destinationIndex": 0,
                        "condition": "ROUTE_EXISTS",
                        "status": {},
                        "distanceMeters": 1450,
                        "duration": "1080s",
                        "localizedValues": {
                            "distance": {"text": "1.5 km"},
                            "duration": {"text": "18 mins"},
                        },
                    },
                ],
            )

        async with _make_mock_client(handler) as client:
            result = await gms.handle_distance_matrix(
                client,
                "test-key",
                ["Louvre Museum, Paris"],
                ["Notre Dame, Paris", "Invalid Place"],
                mode="walking",
            )

        # Matches trip-itinerary-generator/evaluation/maps_api.py expectations
        el0 = result["results"][0]["elements"][0]
        el1 = result["results"][0]["elements"][1]
        self.assertEqual(el0["status"], "OK")
        self.assertEqual(el0["distance"], {"text": "1.5 km", "value": 1450})
        self.assertEqual(el0["duration"], {"text": "18 mins", "value": 1080})
        self.assertEqual(el1["status"], "NOT_FOUND")

    async def test_distance_matrix_403_falls_back_to_legacy(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if "routes.googleapis.com" in str(request.url):
                return httpx.Response(403, json={"error": {"message": "Routes disabled"}})
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "origin_addresses": ["A"],
                    "destination_addresses": ["B"],
                    "rows": [
                        {
                            "elements": [
                                {
                                    "status": "OK",
                                    "distance": {"text": "1.0 km", "value": 1000},
                                    "duration": {"text": "12 mins", "value": 720},
                                }
                            ]
                        }
                    ],
                },
            )

        async with _make_mock_client(handler) as client:
            result = await gms.handle_distance_matrix(client, "test-key", ["A"], ["B"])

        self.assertEqual(len(calls), 2)
        self.assertEqual(result["results"][0]["elements"][0]["distance"]["value"], 1000)

    async def test_extract_error_message_unwraps_list_payload(self):
        resp = httpx.Response(
            403,
            json=[{"error": {"code": 403, "message": "Permission denied on the service."}}],
        )
        self.assertEqual(
            gms._extract_error_message(resp), "Permission denied on the service."
        )

    async def test_geocode_reverse_geocode_and_elevation(self):
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "geocode/json" in url:
                return httpx.Response(
                    200,
                    json={
                        "status": "OK",
                        "results": [
                            {
                                "place_id": "pid_1",
                                "formatted_address": "1600 Amphitheatre Pkwy",
                                "geometry": {"location": {"lat": 37.422, "lng": -122.084}},
                                "address_components": [],
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [
                        {
                            "elevation": 10.5,
                            "location": {"lat": 37.422, "lng": -122.084},
                            "resolution": 4.7,
                        }
                    ],
                },
            )

        async with _make_mock_client(handler) as client:
            geo = await gms.handle_geocode(client, "test-key", "Googleplex")
            rgeo = await gms.handle_reverse_geocode(client, "test-key", 37.422, -122.084)
            elev = await gms.handle_elevation(
                client, "test-key", [{"latitude": 37.422, "longitude": -122.084}]
            )

        self.assertEqual(geo["place_id"], "pid_1")
        self.assertEqual(rgeo["formatted_address"], "1600 Amphitheatre Pkwy")
        self.assertEqual(elev["results"][0]["elevation"], 10.5)


class TestGoogleMapsMCPStdio(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_server_lists_all_seven_tools(self):
        project_root = str(Path(__file__).resolve().parent.parent)
        env = dict(os.environ)
        env["GOOGLE_MAPS_API_KEY"] = "dummy-test-key"
        env["PYTHONPATH"] = project_root

        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "utils.local_servers.google_maps_server"],
            env=env,
        )

        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools_resp = await session.list_tools()

        tool_names = [t.name for t in tools_resp.tools]
        self.assertEqual(
            tool_names,
            [
                "maps_geocode",
                "maps_reverse_geocode",
                "maps_search_places",
                "maps_place_details",
                "maps_distance_matrix",
                "maps_elevation",
                "maps_directions",
            ],
        )


if __name__ == "__main__":
    unittest.main()
