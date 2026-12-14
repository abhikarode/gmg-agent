"""In-process MCP coverage for the synthetic catalog, without event or network reads."""

from dataclasses import replace
from datetime import datetime, timezone
from inspect import signature
import json
import unittest
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from gmg_mcp.events import create_events_app

FIND = "gmg_find_programs"
GET = "gmg_get_program"
LINK = "https://example.org/register/innovation"
EVENTS = ["gmg_get_event", "gmg_list_events"]


class ProgramTest(unittest.TestCase):
    def rpc(self, client, method, **params):
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def names(self, client):
        return [tool["name"] for tool in self.rpc(client, "tools/list")["tools"]]

    def client(self, link=LINK):
        source = Mock(return_value=[])
        clock = lambda: datetime(2030, 1, 1, tzinfo=timezone.utc)
        if "programs" not in signature(create_events_app).parameters:
            with TestClient(create_events_app(source, clock), base_url="http://127.0.0.1:8765") as client:
                self.assertIn(FIND, self.names(client))
        from gmg_mcp.programs import PROGRAM_FIXTURES

        records = [replace(record, handoff_url=link) for record in PROGRAM_FIXTURES]
        self.addCleanup(self.assertEqual, records, records.copy())
        self.addCleanup(source.assert_not_called)
        app = create_events_app(source, clock, programs=records)
        return self.enterContext(TestClient(app, base_url="http://127.0.0.1:8765"))

    def call(self, client, name, **arguments):
        result = self.rpc(client, "tools/call", name=name, arguments=arguments)
        self.assertFalse(result["isError"], result)
        payload = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return payload

    @patch("socket.socket.connect", side_effect=AssertionError("outbound request"))
    def test_catalog_is_opt_in_and_read_only(self, connect):
        client = self.client()
        self.assertCountEqual(self.names(client), [*EVENTS, FIND, GET])
        with TestClient(create_events_app(list, lambda: datetime(2030, 1, 1, tzinfo=timezone.utc)), base_url="http://127.0.0.1:8765") as original:
            self.assertCountEqual(self.names(original), EVENTS)
        for audience, title, status, source in (
            ("Student", "Innovation Academy", "open", "https://garjemarathi.com/page/Faculty%20mission%20and%20purpose-1826"),
            ("working-professional", "Innovation Academy Workshop", "closed", "https://garjemarathi.com/page/Faculty%20mission%20and%20purpose-1826"),
            ("entrepreneur", "Each Woman Champion", "unknown", "https://ewc.garjemarathi.com/"),
        ):
            with self.subTest(audience=audience):
                record, = self.call(client, FIND, audience=f" {audience} ")["programs"]
                self.assertEqual(record["title"], title)
                self.assertEqual(record["audience"], audience.lower())
                self.assertEqual(record["enrollment"], status)
                self.assertIs(record["fixture"], True)
                self.assertEqual(record["source_url"], source)
                self.assertEqual(record["review_date"], "2030-01-01")
                self.assertEqual(record["eligibility"], "unknown")
                self.assertTrue(record["geography"] and record["description"])
                if status == "open":
                    self.assertEqual(record["handoff_url"], LINK)
                else:
                    self.assertNotIn("handoff_url", record)
                self.assertEqual(self.call(client, GET, id=record["id"]), {"program": record})
                query = title.upper().replace(" ", "  ")
                self.assertEqual(self.call(client, FIND, query=query), {"programs": [record]})
        self.assertEqual(self.call(client, FIND, query="उद्योजिका"), {"programs": [record]})
        self.assertEqual(self.call(client, FIND, query="Champion"), {"programs": []})
        self.assertEqual(self.call(client, GET, id="missing"), {"program": None})
        connect.assert_not_called()

    def test_event_calls_still_work_with_catalog(self):
        self.client()
        from gmg_mcp.programs import PROGRAM_FIXTURES
        source = Mock(return_value=[])
        app = create_events_app(source, lambda: datetime(2030, 1, 1, tzinfo=timezone.utc), programs=PROGRAM_FIXTURES)
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            self.assertEqual(self.call(client, "gmg_list_events"), {"events": [], "stale": False})
            self.assertEqual(self.call(client, "gmg_get_event", id="unknown"), {"event": None, "stale": False})
        self.assertEqual(source.call_count, 2)

    def test_only_exact_open_handoff_allowed(self):
        for link in (LINK.replace("https:", "http:"), LINK.replace("example.org", "other.example.org"),
                     LINK + "?redirect=elsewhere"):
            with self.subTest(link=link):
                client = self.client(link)
                entry, = self.call(client, FIND, audience="student")["programs"]
                self.assertEqual(entry["enrollment"], "open")
                self.assertNotIn("handoff_url", entry)
                self.assertEqual(self.call(client, GET, id=entry["id"]), {"program": entry})

    def test_invalid_arguments(self):
        client = self.client()
        for name, key in ((FIND, "query"), (FIND, "audience"), (GET, "id")):
            for arguments in ({}, {key: ""}, {key: "   "}, {key: "a" * 81}, {key: 42},
                              {key: "ok", "extra": 1}, {"audience": "student", "query": "ok"}):
                with self.subTest(name=name, arguments=arguments):
                    result = self.rpc(client, "tools/call", name=name, arguments=arguments)
                    self.assertTrue(result["isError"])
                    self.assertEqual(result["content"][0]["text"], "INVALID_ARGUMENTS")
