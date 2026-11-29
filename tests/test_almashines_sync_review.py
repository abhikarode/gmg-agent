"""Synthetic regressions for roster key continuity and the legacy rollback checkpoint."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

import directory_snapshot as snapshots
import membership

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "infra/azure/almashines-sync"


class SyncReviewTest(unittest.TestCase):
    # AC-003.4
    def test_worker_rejects_wrong_active_key_before_staging(self):
        self.assertTrue((WORKER / "sync_worker.py").is_file())
        self.assertTrue((ROOT / "paired_directory.py").is_file())
        self.assertTrue(hasattr(snapshots, "encode_json"))
        from paired_directory import publish_pair
        from test_almashines_sync import (
            CONTACT, EMPTY_OVERLAYS, ENV, SECRET, MemoryContainer,
            activate_legacy, artifacts, observe, page, source, user,
        )
        import sync_worker

        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                box = MemoryContainer()
                if legacy:
                    activate_legacy(box)
                else:
                    publish_pair(box, observe(box), *artifacts("Previous profile"), 1, SECRET)
                before, writes = observe(box), box.write_attempts
                with patch.dict(os.environ, {**ENV, "GMG_FLEX_ROSTER_SECRET": "wrong-key"}, clear=True):
                    with self.assertLogs(sync_worker.logger):
                        result = sync_worker.run(
                            source_factory=lambda: source([page(user(name="Updated Profile"))]),
                            container_factory=lambda: box, overlays_factory=lambda: EMPTY_OVERLAYS,
                        )
                self.assertEqual((result["outcome"], result["error_category"]),
                                 ("validation_failure", "validation"))
                self.assertEqual((observe(box), box.write_attempts), (before, writes))
                self.assert_sign_in(box, "legacy@example.test" if legacy else CONTACT, SECRET, "active")

    def assert_sign_in(self, box, email, secret, expected):
        snapshots._cached_manifest.cache_clear()
        membership._roster.cache_clear()
        try:
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(snapshots, "snapshot_container", return_value=box),
                patch.object(membership, "snapshot_container", return_value=box),
                snapshots.pin_generation(),
            ):
                self.assertEqual(membership.lookup_member(email, secret), expected)
        finally:
            snapshots._cached_manifest.cache_clear()
            membership._roster.cache_clear()

    # AC-003.8
    def test_first_publish_can_restore_verified_legacy_pair(self):
        self.assertTrue((ROOT / "paired_directory.py").is_file())
        self.assertTrue(hasattr(snapshots, "encode_json"))
        from paired_directory import digest, generation_id, publish_pair, rollback_pair
        from test_almashines_sync import CONTACT, SECRET, MemoryContainer, activate_legacy, artifacts, observe

        box = MemoryContainer()
        activate_legacy(box)
        observed = observe(box)
        legacy_directory = observed[0]["sha256"]
        legacy_roster = box.blobs[membership.ROSTER][1]
        checkpoint = {"version": 1, "sha256": legacy_directory, "roster_sha256": digest(legacy_roster)}
        self.assert_sign_in(box, "legacy@example.test", SECRET, "active")

        outcome, current = publish_pair(box, observed, *artifacts("Updated profile"), 1, SECRET)
        self.assertEqual(outcome, "success")
        self.assert_sign_in(box, "legacy@example.test", SECRET, None)
        self.assert_sign_in(box, CONTACT, SECRET, "active")
        legacy_roster_name = membership.roster_name(checkpoint["roster_sha256"])
        self.assertIn(legacy_roster_name, box.blobs)
        self.assertEqual(box.blobs[legacy_roster_name][1], legacy_roster)
        del box.blobs[membership.ROSTER]  # Rollback must depend only on the immutable artifacts.
        rollback_pair(box, generation_id(checkpoint), generation_id(current), SECRET)
        self.assertEqual(observe(box)[0], checkpoint)
        self.assertEqual(snapshots.load_snapshot_version(box, legacy_directory)["users"][0]["name"],
                         "Legacy profile")
        self.assert_sign_in(box, "legacy@example.test", SECRET, "active")
        self.assert_sign_in(box, CONTACT, SECRET, None)
