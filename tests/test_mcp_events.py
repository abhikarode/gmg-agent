"""Exercise synthetic event discovery through in-process MCP Streamable HTTP."""

from datetime import datetime, timezone
import importlib.util
import json
import unittest

NOW = datetime(2026, 3, 8, 9, tzinfo=timezone.utc)


def event(id="now", **changes):
    return {
        "id": id,
        "version": 1,
        "title": "Synthetic workshop",
        "start": "2026-03-08T09:00:00Z",
        "timezone": "America/Los_Angeles",
        "location": "San Francisco",
        "source_url": "https://example.org/events/workshop",
        "registration_url": "https://example.org/register/workshop",
        **changes,
    }


class EventToolsTest(unittest.TestCase):
    def client(self, source):
        self.assertIsNotNone(
            importlib.util.find_spec("gmg_mcp.events"),
            "The opt-in event discovery app is missing",
        )
        from gmg_mcp.events import create_events_app
        from starlette.testclient import TestClient

        app = create_events_app(source, lambda: NOW)
        return self.enterContext(TestClient(app, base_url="http://127.0.0.1:8765"))

    def request(self, client, method, params=None):
        response = client.request(
            method="POST",
            url="/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        message = response.json()
        self.assertNotIn("error", message)
        return message["result"]

    def call(self, client, name="gmg_list_events", **arguments):
        result = self.request(client, "tools/call", {"name": name, "arguments": arguments})
        self.assertIs(result["isError"], False)
        payload = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return payload

    def test_discovery(self):
        # AC-004.1 is checked by the external CI verifier that runs this suite.
        # AC-001.1: HTTP method POST, route /mcp.
        tools = self.request(self.client(list), "tools/list")["tools"]
        self.assertCountEqual([tool["name"] for tool in tools], ["gmg_list_events", "gmg_get_event"])

    def test_upcoming_and_public_fields(self):
        client = self.client(lambda: [
            event("past", start="2026-03-08T08:59:59Z"),
            event("cancelled", cancelled=True),
            event(),
            event("future", start="2026-03-08T10:00:00Z", location="online"),
        ])
        result = self.call(client)
        now, future = result["events"]
        # AC-001.2
        self.assertEqual([now["id"], future["id"]], ["now", "future"])
        # AC-001.4
        self.assertEqual(now["start"], "2026-03-08T01:00:00-08:00")
        self.assertEqual(future["start"], "2026-03-08T03:00:00-07:00")
        self.assertEqual([now["timezone"], future["timezone"]], ["America/Los_Angeles"] * 2)
        # AC-001.5
        for actual, expected in [(now, event()), (future, event("future", location="online"))]:
            self.assertEqual(set(actual), {
                "id", "title", "start", "timezone", "location", "source_url",
                "registration_url", "snapshot_at",
            })
            for key in ("id", "title", "location", "source_url", "registration_url"):
                self.assertEqual(actual[key], expected[key])
            self.assertEqual(datetime.fromisoformat(actual["snapshot_at"]), NOW)
        # AC-003.2
        self.assertIs(result["stale"], False)

    def test_latest_version_wins(self):
        client = self.client(lambda: [
            event(version=2, title="Updated workshop", location="online"),
            event(),
            event("removed"),
            event("removed", version=2, cancelled=True),
        ])
        latest, = self.call(client)["events"]
        # AC-001.3
        self.assertEqual((latest["id"], latest["title"], latest["location"]),
                         ("now", "Updated workshop", "online"))

    def test_lookup(self):
        client = self.client(lambda: [event()])
        found = self.call(client, "gmg_get_event", id="now")["event"]
        # AC-002.1
        self.assertEqual(found["start"], "2026-03-08T01:00:00-08:00")
        for key in ("id", "timezone", "location", "source_url", "registration_url"):
            self.assertEqual(found[key], event()[key])
        # AC-002.2
        self.assertIsNone(self.call(client, "gmg_get_event", id="missing")["event"])

    def test_empty_upcoming_list(self):
        client = self.client(lambda: [
            event("past", start="2026-03-08T08:59:59Z"),
            event("cancelled", cancelled=True),
        ])
        # AC-002.3
        self.assertEqual(self.call(client), {"events": [], "stale": False})

    def test_stale_cache_and_private_fields(self):
        record = event(attendees=[{"name": "Synthetic attendee"}], RSVP_details={"count": 1})

        def fail():
            raise OSError("Synthetic source failed")

        loads = iter((lambda: [record], fail, fail))
        client = self.client(lambda: next(loads)())
        fresh = self.call(client)
        record["title"] = "Source mutated after loading"
        stale = self.call(client)
        # AC-003.1
        self.assertEqual(stale, {**fresh, "stale": True})
        lookup = self.call(client, "gmg_get_event", id="now")
        self.assertEqual(lookup, {"event": fresh["events"][0], "stale": True})
        # AC-003.3: Check keys at all nesting levels of both outputs.
        for payload in (fresh, stale, lookup):
            def check_keys(pairs):
                for key, _ in pairs:
                    for private in ("attendee", "rsvp"):
                        self.assertNotIn(private, key.lower())

            json.loads(json.dumps(payload), object_pairs_hook=check_keys)
