"""Offline contract checks for the hosted catalog, including the landing HTTP boundary."""

from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from http.client import IncompleteRead
import json
import unittest
from unittest.mock import MagicMock, patch

from gmg_mcp import catalog


NOW = datetime(2030, 1, 3, 10, tzinfo=timezone.utc)


def listing(event_id="1", title="Workshop", until="2030-01-03T14:00:00.000Z"):
    return (
        f'<li data-until="{until}"><time datetime="2030-01-03">Jan 3, 2030</time>'
        f'<a class="text-link" href="https://www.garjemarathi.com/events/{event_id}" lang="mr">'
        f'{title}</a></li>'
    )


def page(*rows):
    section = (
        '<ul class="news-list">' + "".join(rows) + "</ul>" if rows
        else "<p>No upcoming events are currently listed on the calendar.</p>"
    )
    return (
        '<article data-until="2050-01-01">Not an event</article>'
        '<div class="news"><h3>Upcoming on the GMG calendar</h3>'
        f'{section}<a class="updates text-link" href="{catalog.CALENDAR_URL}">More</a></div>'
        '<div class="news">RSVP private@example.test</div>'
    )


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.connection = self.enterContext(patch.object(catalog, "HTTPSConnection"))
        self.enterContext(patch.object(catalog, "_CALENDAR", catalog._Calendar()))
        self.clock = self.enterContext(patch.object(catalog, "datetime", wraps=datetime))
        self.clock.now.return_value = NOW

    def result(self, name, args):
        result = catalog.catalog_result(name, args)
        self.assertIs(result.is_error, False)
        self.assertEqual(json.loads(result.content[0].text), result.structured_content)
        return result.structured_content

    def assert_error(self, name, args, code):
        result = catalog.catalog_result(name, args)
        self.assertIs(result.is_error, True)
        self.assertIsNone(result.structured_content)
        self.assertEqual([item.text for item in result.content], [code])

    def test_programs_are_reviewed_links_and_no_network(self):
        names = {tool.name for tool in catalog.CATALOG_TOOLS if tool.annotations.read_only_hint}
        self.assertEqual(names, {"gmg_list_events", "gmg_get_event", "gmg_find_programs", "gmg_get_program"})
        programs = self.result("gmg_find_programs", {})
        self.assertEqual([item["id"] for item in programs["programs"]], ["ewc", "vcat", "innovation"])
        self.assertTrue(programs["stale"])  # Fixed test clock is beyond the review interval.
        self.assertNotIn("example.org", json.dumps(programs))
        self.assertNotIn("fixture", json.dumps(programs))
        self.assertTrue(self.result("gmg_get_program", {"id": "missing"})["empty"])
        self.assertTrue(self.result("gmg_find_programs", {"query": "unknown"})["empty"])
        ewc = self.result("gmg_find_programs", {"query": "उद्योजिका"})["programs"]
        self.assertEqual(ewc, [self.result("gmg_get_program", {"id": "ewc"})["program"]])
        self.assertEqual(ewc[0]["handoff_url"], "https://ewc.garjemarathi.com/#contact")
        self.assertEqual(ewc[0]["enrollment"], "unknown")
        self.assertEqual(len(self.result("gmg_find_programs", {"audience": "entrepreneur"})["programs"]), 2)
        self.connection.assert_not_called()

    def test_validation_precedes_fetch(self):
        for name, args in (
            ("gmg_list_events", {"url": "https://example.org"}),
            ("gmg_get_event", {"id": "../123"}), ("gmg_get_event", {"id": 1}),
            ("gmg_get_event", {"id": "1" * 13}), ("gmg_get_event", {}),
            ("gmg_get_program", {"id": " "}), ("gmg_find_programs", {"query": "x" * 81}),
            ("gmg_find_programs", {"audience": None}), ("gmg_find_programs", {"id": "ewc"}),
        ):
            with self.subTest(name=name, args=args):
                self.assert_error(name, args, "INVALID_ARGUMENTS")
        self.connection.assert_not_called()

    def test_signed_out_shape_limited_ordered_and_filtered(self):
        html = page(
            listing("3"), listing("2", "Old time"), listing("1", "Expired", "2030-01-03T08:00:00Z"),
            listing("2", "हिशेब &amp; कर", "2030-01-03T11:00:00Z"), listing("4"), listing("5"),
        )
        with patch.object(catalog, "_fetch", return_value=(html, NOW)) as read:
            payload = self.result("gmg_list_events", {})
            self.assertFalse(payload["stale"])
            self.assertFalse(payload["empty"])
            self.assertNotIn("private", json.dumps(payload))
            self.assertEqual([item["id"] for item in payload["events"]], ["2", "3", "4"])
            event = self.result("gmg_get_event", {"id": "2"})["event"]
            self.assertEqual(event, {
                "id": "2", "title": "हिशेब & कर", "date": "2030-01-03",
                "listing_until_utc": "2030-01-03T11:00:00+00:00",
                "timezone": None, "location": None, "registration_url": None,
                "source_url": "https://www.garjemarathi.com/events/2",
            })
            self.assertTrue(self.result("gmg_get_event", {"id": "1"})["empty"])
            read.assert_called_once_with()

    def test_cache_expiry_last_good_snapshot_and_recovery(self):
        html = page(listing(until="2030-01-03T10:01:00.000Z"))
        later = NOW + timedelta(minutes=16)
        with patch.object(catalog, "_fetch", side_effect=[
            (html, NOW), TimeoutError(), (page(listing("9")), later), IncompleteRead(b""),
        ]) as read:
            self.assertFalse(self.result("gmg_list_events", {})["empty"])
            self.clock.now.return_value = NOW + timedelta(minutes=1)
            self.assertTrue(self.result("gmg_list_events", {})["empty"])
            read.assert_called_once_with()
            self.clock.now.return_value = NOW + timedelta(minutes=15)
            failed = self.result("gmg_list_events", {})
            self.assertTrue(failed["stale"])
            self.assertEqual(failed["snapshot_at"], NOW.isoformat())
            self.assertEqual(failed["fetched_at"], NOW.isoformat())
            self.clock.now.return_value = later
            updated = self.result("gmg_list_events", {})
            self.assertFalse(updated["stale"])
            self.assertEqual(updated["events"][0]["id"], "9")
            self.clock.now.return_value = later + timedelta(hours=25)
            self.assert_error("gmg_list_events", {}, "EVENT_SOURCE_UNAVAILABLE")

    def test_old_or_undated_empty_is_distinct_from_failure(self):
        with patch.object(catalog, "_fetch", side_effect=[
            (page(), NOW - timedelta(days=9)), (page(), None), (page(), NOW),
        ]):
            for i, expected in enumerate((True, True, False)):
                self.clock.now.return_value = NOW + timedelta(minutes=15 * i)
                payload = self.result("gmg_list_events", {})
                self.assertEqual(payload["events"], [])
                self.assertTrue(payload["empty"])
                self.assertIs(payload["stale"], expected)

    def test_reject_untrusted_links_and_broken_markup(self):
        for bad in ("", page(listing("../private")), page(listing()).replace("www.garjemarathi", "malicious"),
                    page(listing(title="<a>other</a>")), page(listing(until="not-a-date"))):
            with self.subTest(html=bad), self.assertRaises(ValueError):
                catalog._parse_events(bad)

    def test_https_pinned_host_size_timeout_and_redirect_guards(self):
        server = self.connection.return_value
        response = MagicMock(status=200)
        response.headers = Message()
        response.headers["Content-Type"] = "text/html"
        response.headers["Last-Modified"] = format_datetime(NOW, usegmt=True)
        server.getresponse.return_value.__enter__.return_value = response
        response.read.return_value = page().encode()
        self.assertEqual(catalog._fetch(), (page(), NOW))
        self.connection.assert_called_once_with(catalog.LANDING_HOST, timeout=4)
        server.request.assert_called_once_with("GET", "/", headers={"Accept": "text/html"})
        response.read.assert_called_once_with(catalog.MAX_BYTES + 1)
        response.read.return_value = b"x" * (catalog.MAX_BYTES + 1)
        with self.assertRaises(ValueError):
            catalog._fetch()
        response.status = 302
        response.read.reset_mock()
        with self.assertRaises(ValueError):
            catalog._fetch()
        response.read.assert_not_called()
        self.assertEqual(server.close.call_count, 3)
