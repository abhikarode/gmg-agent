from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location(
    "heartbeat", Path(__file__).resolve().parents[1] / "infra/azure/heartbeat.py",
)
heartbeat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(heartbeat)


class JobsFreshnessTests(unittest.TestCase):
    now = datetime(2026, 12, 7, 14, tzinfo=timezone.utc)
    old = datetime(2026, 11, 23, 21, tzinfo=timezone.utc)
    jobs = [{"designation": "Synthetic role"}]

    def test_unchanged_historical_list_is_stale(self):
        snapshot = {"jobs": self.jobs}
        passed, message = heartbeat.jobs_state(snapshot, snapshot, self.old, self.now)
        self.assertFalse(passed)
        self.assertIn("match the 2026-11-23 Azure snapshot", message)
        self.assertNotIn("Synthetic role", message)

    def test_verified_source_refresh_can_leave_jobs_unchanged(self):
        snapshot = {"jobs": self.jobs, "jobs_refreshed_at": "2026-12-07T13:00:00Z"}
        self.assertTrue(heartbeat.jobs_state(snapshot, snapshot, self.old, self.now)[0])

    def test_old_and_future_refresh_timestamps_fail(self):
        for timestamp in ("2026-12-05T14:00:00Z", "2026-12-08T13:00:00Z"):
            with self.subTest(timestamp=timestamp):
                snapshot = {"jobs": self.jobs, "jobs_refreshed_at": timestamp}
                self.assertFalse(heartbeat.jobs_state(snapshot, None, None, self.now)[0])

    def test_missing_refresh_and_empty_jobs_fail(self):
        for snapshot in ({"jobs": self.jobs}, {"jobs": []}):
            self.assertFalse(heartbeat.jobs_state(snapshot, None, None, self.now)[0])
