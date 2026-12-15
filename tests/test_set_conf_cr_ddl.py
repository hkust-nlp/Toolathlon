"""Offline regression tests for the COML calendar reminder grader."""

import json
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, mock_open, patch


GRADER = (
    Path(__file__).resolve().parents[1]
    / "tasks/finalpool/set-conf-cr-ddl/evaluation/main.py"
)
TITLE = "COML main-track deadline"
DETAILS = "Camera-ready submission due in 3 hours"


def event(summary, description="", time="20:59"):
    return {
        "summary": summary,
        "description": description,
        "start": {"dateTime": f"2025-09-26T{time}:00-12:00"},
    }


class TestCalendarReminder(unittest.IsolatedAsyncioTestCase):
    async def grade(self, *events):
        # Run the real entry point against the MCP list_events response format.
        text = f"Found {len(events)} events:\n{json.dumps(events)}"
        tools = MagicMock()
        tools.call_tool_with_retry = AsyncMock(
            return_value=SimpleNamespace(content=[SimpleNamespace(text=text)])
        )
        modules = {
            "utils.general.helper": MagicMock(),
            "utils.mcp.tool_servers": tools,
            "pytz": MagicMock(),
        }
        with patch.dict("sys.modules", modules):
            main = runpy.run_path(str(GRADER))["main"]
        with patch("builtins.open", mock_open(read_data="2025-09-15")):
            try:
                await main(None)
            except SystemExit as exc:
                return exc.code
        return 0

    async def test_title_only(self):
        self.assertEqual(await self.grade(event(f"{TITLE}: {DETAILS}")), 0)

    async def test_topic_in_description(self):
        self.assertEqual(await self.grade(event(TITLE, DETAILS)), 0)

    async def test_wrong_conference(self):
        other = event("COMLW main-track deadline", DETAILS)
        self.assertEqual(await self.grade(other), 1)

    async def test_wrong_topic(self):
        other = event(TITLE, "Video recording due before camera-ready submission")
        self.assertEqual(await self.grade(other), 1)

    async def test_unrelated_mention(self):
        self.assertEqual(await self.grade(event("COML lunch", DETAILS)), 1)

    async def test_wrong_time(self):
        self.assertEqual(await self.grade(event(TITLE, DETAILS, "21:59")), 1)

    async def test_five_minute_tolerance(self):
        self.assertEqual(await self.grade(event(TITLE, DETAILS, "21:04")), 0)
        self.assertEqual(await self.grade(event(TITLE, DETAILS, "21:05")), 1)

    async def test_do_not_combine_events(self):
        records = [event(TITLE), event("Other deadline", DETAILS)]
        self.assertEqual(await self.grade(*records), 1)
