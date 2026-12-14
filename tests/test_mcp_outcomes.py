"""Synthetic tenant outcomes, suppression and handoff semantics."""

from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import json
import unittest

START = datetime(2030, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(days=7)


class OutcomeTest(unittest.TestCase):
    def window(self):
        self.assertIsNotNone(find_spec("gmg_mcp.outcomes"), "missing outcome reporting entry point")
        from gmg_mcp.outcomes import OutcomeReport

        self.tenant = "campus-a"
        return OutcomeReport(START, END, verified_tenant=lambda: self.tenant)

    def test_isolation_and_denials(self):
        window = self.window()
        for _ in range(2):
            window.record("service_successes", "trusted-id", START)
        window.record("service_errors", "trusted-id", START)
        self.assertEqual(window.report()["counts"], {"service_successes": 1, "service_errors": 1})
        self.tenant = "campus-b"
        self.assertEqual(window.report()["counts"], {"service_successes": 0, "service_errors": 0})
        window.record("service_successes", "trusted-id", START)
        self.assertEqual(window.report()["counts"], {"service_successes": 1, "service_errors": 0})
        with self.assertRaises(TypeError):
            window.report(tenant="campus-a")
        with self.assertRaises(TypeError):
            window.report(event_id="trusted-id")
        self.tenant = None
        with self.assertRaises(PermissionError):
            window.report()
        with self.assertRaises(PermissionError):
            window.record("service_successes", "trusted-id", START)

    def test_click_is_not_a_confirmation(self):
        window = self.window()
        for index in range(3):
            window.record("attempted_handoffs", f"event-{index}", START)
            window.record("confirmed_enrollments", f"event-{index}", START)
        for _ in range(2):
            window.record("attempted_handoffs", "event-4", START)
        self.assertEqual(window.report()["counts"]["attempted_handoffs"], 4)
        self.assertEqual(window.report()["counts"]["confirmed_enrollments"], 3)
        window.record("confirmed_enrollments", "event-4", START)
        self.assertEqual(window.report()["counts"]["confirmed_enrollments"], 4)

    def test_window_and_private_bucket_suppression(self):
        window = self.window()
        window.record("service_successes", "too-early", START - timedelta(seconds=1))
        window.record("service_errors", "too-late", END)
        for kind in ("accepted_introductions", "attempted_handoffs", "confirmed_enrollments"):
            window.record(kind, "trusted-1", START)
            window.record(kind, "trusted-2", START)
        self.assertEqual(window.report()["counts"], {"service_successes": 0, "service_errors": 0})
        window.record("accepted_introductions", "trusted-3", END - timedelta(seconds=1))
        result = window.report()
        self.assertEqual(set(result), {"window", "counts", "definitions"})
        self.assertEqual(result["window"], {"start": START.isoformat(), "end": END.isoformat()})
        self.assertEqual(result["counts"], {
            "service_successes": 0, "service_errors": 0, "accepted_introductions": 3,
        })
        self.assertEqual(set(result["definitions"]), set(result["counts"]))
        for private in ("trusted-", "campus-a", "attempted_handoffs", "confirmed_enrollments", "total"):
            self.assertNotIn(private, json.dumps(result))

    def test_reject_untrusted_kinds_and_invalid_inputs(self):
        window = self.window()
        for kind, event, when in (("arbitrary_event", "x", START), ("service_errors", " ", START),
                                  ("service_errors", "x", START.replace(tzinfo=None))):
            with self.assertRaises(ValueError):
                window.record(kind, event, when)
        self.assertEqual(window.report()["counts"], {"service_successes": 0, "service_errors": 0})
