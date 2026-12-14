"""A local, consent-based Marathi example with no enrollment or outreach."""

from pathlib import Path
import unittest
from unittest.mock import patch

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "mcp_marathi_journey.py"


class JourneyTest(unittest.TestCase):
    def check_journey(self, scenario, expected):
        self.assertTrue(EXAMPLE.is_file(), "Missing Marathi journey harness")
        from examples.mcp_marathi_journey import run
        from gmg_mcp.introductions import IntroductionRegister

        with patch("socket.socket.connect", side_effect=AssertionError("outbound request")) as connect:
            if "accepted" in expected:
                result = run(scenario)
            else:
                with patch.object(IntroductionRegister, "call", side_effect=AssertionError("unexpected intro")):
                    result = run(scenario)
        self.assertEqual(result, {"scenario": scenario, "outcome": expected})
        connect.assert_not_called()

    def test_success(self):
        self.check_journey("success", [
            "marathi_search", "mentor_matched", "workshop_eligible",
            "https://example.org/register/workshop", "accepted",
        ])

    def test_no_match(self):
        self.check_journey("no-match", ["marathi_search", "no_match"])

    def test_stale(self):
        self.check_journey("stale", ["marathi_search", "mentor_matched", "stale"])
