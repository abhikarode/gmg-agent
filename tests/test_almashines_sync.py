"""Synthetic worker, paired reader, and publisher acceptance tests."""

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from azure.core import MatchConditions
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from requests.exceptions import Timeout

import directory_snapshot as snapshots
import membership
import seed_local_directory as seed
from almashines_extractor import AlmaShinesExtractor

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "infra/azure/almashines-sync"
FLEX = ROOT / "infra/azure/flex-auth"
sys.path.extend([str(WORKER), str(FLEX)])

SECRET = "synthetic-roster-key-canary"
ENV = {
    "GMG_ALMASHINES_SYNC_ENABLED": "true",
    "GMG_FLEX_ROSTER_SECRET": SECRET,
    "GMG_ALMASHINES_BASELINE_COUNT": "1",
}
EMPTY_OVERLAYS = ({"version": 1, "members": []}, {"version": 1, "members": {}}, {})
JOBS = [{"designation": "Synthetic job", "company": "Fixture Company"}]
CONTACT = "active@example.test"
LOG_KEYS = {
    "outcome", "utc_time", "duration_ms", "source_count", "directory_count", "roster_count",
    "duplicate_alias_exclusions", "inactive_alias_exclusions", "previous_generation", "generation",
    "error_category",
}


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def user(identifier="active", *, email=CONTACT, name="Profile Canary", active=True):
    return {
        "unique_profile_id": identifier, "primary_email": email, "name": name,
        "aunthentication_status": "authenticated", "year-of-leaving": "0000" if active else "2026",
    }


def page(*users):
    return {"success": 1, "data": list(users)}


def source(pages):
    extractor = AlmaShinesExtractor("fixture-api-key-canary", "fixture-api-secret-canary", quiet=True)
    extractor._make_request = Mock(side_effect=pages)
    return extractor


def artifacts(name, email=CONTACT):
    return (snapshots.encode_json({"users": [seed.member_record(user(name=name))], "jobs": JOBS}),
            snapshots.encode_json(membership.build_roster([user(email=email)], SECRET)))


class MemoryContainer:
    def __init__(self):
        self.blobs = {}
        self.write_attempts = 0
        self.failure_prefix = None

    def download_blob(self, name, offset=0, length=None):
        if name not in self.blobs:
            raise ResourceNotFoundError("fixture blob missing")
        etag, data = self.blobs[name]
        selected = data[offset:] if length is None else data[offset:offset + length]
        return SimpleNamespace(properties=SimpleNamespace(etag=etag), readall=lambda: selected)

    def upload_blob(self, name, data, *, overwrite, etag=None, match_condition=None):
        self.write_attempts += 1
        if self.failure_prefix and name.startswith(self.failure_prefix):
            raise AzureError("raw failure canary")
        if not overwrite and name in self.blobs:
            raise ResourceExistsError("fixture collision")
        if match_condition == MatchConditions.IfNotModified:
            if name not in self.blobs or self.blobs[name][0] != etag:
                raise ResourceModifiedError("fixture stale ETag")
        self.blobs[name] = (str(self.write_attempts), data)


def observe(container):
    return snapshots.observe_manifest(container, missing_ok=True)


def activate_legacy(container):
    directory, roster = artifacts("Legacy profile", "legacy@example.test")
    sha = hashlib.sha256(directory).hexdigest()
    container.upload_blob(snapshots.snapshot_name(sha), directory, overwrite=False)
    container.upload_blob(membership.ROSTER, roster, overwrite=False)
    snapshots.update_manifest(container, {"version": 1, "sha256": sha}, None)


def read_pair(container):
    current, _ = observe(container)
    return (snapshots.load_snapshot_version(container, current["sha256"]),
            membership.load_paired_roster(container, current["roster_sha256"], SECRET))


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / "paired_directory.py").is_file(), "Paired publishing module is required")
        self.assertTrue((WORKER / "sync_worker.py").is_file(), "Sync worker is required")
        self.assertTrue(hasattr(snapshots, "encode_json"), "Canonical artifact encoding is required")
        global sync_worker, generation_id, publish_pair, rollback_pair
        import sync_worker
        from paired_directory import generation_id, publish_pair, rollback_pair

        self.box = MemoryContainer()
        self.env = patch.dict(os.environ, ENV, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        pause = patch("almashines_extractor.time.sleep")
        pause.start()
        self.addCleanup(pause.stop)
        self.clear_reader_cache()
        self.addCleanup(self.clear_reader_cache)

    @staticmethod
    def clear_reader_cache():
        snapshots._cached_manifest.cache_clear()
        membership._roster.cache_clear()

    def run_worker(self, pages=None, *, overlays=EMPTY_OVERLAYS, dry=False, factory=None, overlay_factory=None):
        fixture = source(pages or [page(user())])
        with self.assertLogs(sync_worker.logger, "INFO") as captured:
            result = sync_worker.run(
                source_factory=factory or (lambda: fixture), container_factory=lambda: self.box,
                overlays_factory=overlay_factory or (lambda: overlays), dry_run=dry,
            )
        self.assertEqual(len(captured.records), 1)
        self.assertEqual(json.loads(captured.records[0].getMessage()), result)
        self.assertEqual(set(result), LOG_KEYS)
        self.assertIsNotNone(datetime.fromisoformat(result["utc_time"]).utcoffset())
        self.assertGreaterEqual(result["duration_ms"], 0)
        return result, captured.output[0]

    def bootstrap(self, count=1):
        return publish_pair(self.box, observe(self.box), *artifacts("Previous profile"), count, SECRET)[1]

    def test_scheduled_sync_rejects_blank_leaving_status_for_all_authenticated_members(self):
        self.bootstrap()
        before = observe(self.box), self.box.write_attempts
        result, _ = self.run_worker([page({**user(), "year-of-leaving": ""})])
        self.assertEqual(result["source_count"], 1)
        self.assertEqual(result["roster_count"], 0)
        self.assertEqual((result["outcome"], result["error_category"]), ("validation_failure", "validation"))
        self.assertEqual((observe(self.box), self.box.write_attempts), before)

    # AC-001.1
    def test_disabled_timer_never_constructs_source_or_storage(self):
        self.bootstrap()
        before = observe(self.box)
        timer = load_module("worker_timer_disabled", WORKER / "function_app.py")
        with patch.object(sync_worker, "live_source") as live, patch.object(sync_worker, "snapshot_container") as storage:
            with patch.object(timer, "run", lambda: sync_worker.run(source_factory=live, container_factory=storage)):
                for setting in (None, "false", "True", "1", ""):
                    with self.subTest(setting=setting), self.assertLogs(sync_worker.logger) as logs:
                        if setting is None:
                            os.environ.pop("GMG_ALMASHINES_SYNC_ENABLED", None)
                        else:
                            os.environ["GMG_ALMASHINES_SYNC_ENABLED"] = setting
                        timer.almashines_directory_sync.build().get_user_function()(None)
                        self.assertEqual(json.loads(logs.records[0].getMessage())["outcome"], "disabled")
                        self.assertEqual(len(logs.records), 1)
                        self.assertEqual(observe(self.box), before)
            live.assert_not_called()
            storage.assert_not_called()

    # AC-001.5 AC-005.5
    def test_manual_dry_run_uses_local_pages_and_writes_no_blobs(self):
        self.bootstrap()
        before = observe(self.box), self.box.write_attempts
        pages = [page(*(user(str(i), email=None) for i in range(200))), page(user())]
        with tempfile.TemporaryDirectory() as temp:
            fixture = Path(temp) / "pages.json"
            fixture.write_text(json.dumps(pages), encoding="utf-8")
            with (
                patch.object(sys, "argv", ["sync_worker.py", "--dry-run", str(fixture)]),
                patch.dict(os.environ, dict(zip(sync_worker.PRIVATE_SETTINGS, map(json.dumps, EMPTY_OVERLAYS)))),
                self.assertLogs(sync_worker.logger) as logs,
            ):
                self.assertEqual(sync_worker.main(), 0)
            result = json.loads(logs.records[0].getMessage())
            self.assertEqual([result[key] for key in ("source_count", "directory_count", "roster_count")],
                             [201, 201, 1])
            result, _ = self.run_worker(dry=True, factory=lambda: sync_worker.FixtureSource(fixture))
            self.assertEqual(result["outcome"], "dry_run")
        self.assertEqual(result["duplicate_alias_exclusions"], 0)
        self.assertEqual((observe(self.box), self.box.write_attempts), before)

    # AC-001.6 AC-005.6 AC-007.1 AC-007.2 AC-007.3
    def test_one_sanitized_result_for_all_outcomes(self):
        unexpected = RuntimeError(f"{CONTACT} Profile Canary {SECRET} fixture-api-secret-canary")
        for expected, category, kwargs in (
            ("disabled", "none", {}),
            ("success", "none", {}),
            ("unchanged", "none", {}),
            ("validation_failure", "validation", {"pages": [page()]}),
            ("transient_failure", "dependency", {"pages": [Timeout(str(unexpected))]}),
            ("failure", "unexpected", {"pages": [unexpected]}),
        ):
            with self.subTest(expected=expected), patch.dict(
                    os.environ, {"GMG_ALMASHINES_SYNC_ENABLED": "false" if expected == "disabled" else "true"}):
                result, log = self.run_worker(**kwargs)
                self.assertEqual((result["outcome"], result["error_category"]), (expected, category))
                for canary in (CONTACT, "Profile Canary", SECRET, "fixture-api-secret-canary"):
                    self.assertNotIn(canary, log)
                if expected in ("success", "unchanged"):
                    self.assertEqual(result["generation"], generation_id(observe(self.box)[0]))

    # AC-001.7 AC-002.1 AC-002.2 AC-002.3 AC-002.4
    def test_multipage_publish_preserves_reviewed_data_and_revokes_stale_aliases(self):
        activate_legacy(self.box)
        additions = {"version": 1, "members": [{"name": "Directory Only", "linkedin": "linkedin.com/in/directory-only"}]}
        enrichment = {"version": 1, "members": {"active": {"company": "Review Co", "title": "Engineer"}}}
        aliases = {
            "alias@example.test": "active", "inactive-alias@example.test": "inactive",
            "missing@example.test": "gone", "directory-only@example.test": "gmg-directory:linkedin:in/directory-only",
            "shared@example.test": "active",
        }
        first = [user(str(i), email=None) for i in range(200)]
        second = [
            {**user(name="Corrected Profile"), "private_notes": "private profile payload canary",
             "private_token": SECRET},
            user("inactive", email="inactive@example.test", active=False),
            user("one", email="shared@example.test"), user("two", email="shared@example.test"),
        ]
        import expertise

        table = Mock()
        table.get_entity.return_value = {"member": "active", "topics": ["Synthetic Expertise"]}
        with patch.object(expertise, "table_client", return_value=table) as table_client:
            result, _ = self.run_worker([page(*first), page(*second)], overlays=(additions, enrichment, aliases))
        self.assertEqual(result["outcome"], "success")
        table_client.assert_not_called()
        self.assertEqual(table.get_entity()["topics"], ["Synthetic Expertise"])
        directory, roster = read_pair(self.box)
        self.assertEqual(directory["jobs"], JOBS)
        keyed = {entry["unique_profile_id"]: entry for entry in directory["users"]}
        self.assertEqual(keyed["active"]["name"], "Corrected Profile")
        self.assertEqual(keyed["active"]["work_experiences"], [{"company": "Review Co", "designation": "Engineer"}])
        self.assertEqual(keyed["gmg-directory:linkedin:in/directory-only"]["name"], "Directory Only")
        self.assertEqual(result["inactive_alias_exclusions"], 3)
        self.assertEqual(result["duplicate_alias_exclusions"], 1)
        for email in (CONTACT, "alias@example.test"):
            key = membership.roster_lookup_key(email, SECRET)
            self.assertEqual(roster[key], "active")
        for email in ("inactive@example.test", "inactive-alias@example.test", "shared@example.test",
                      "missing@example.test", "directory-only@example.test"):
            self.assertIsNone(membership.member_id_for(email, roster, SECRET))
        active, _ = observe(self.box)
        for name in (snapshots.snapshot_name(active["sha256"]), membership.roster_name(active["roster_sha256"])):
            published = self.box.blobs[name][1]
            for canary in (b"@example.test", b"private profile payload canary", SECRET.encode()):
                self.assertNotIn(canary, published)

    # AC-002.4
    def test_last_active_member_can_be_revoked(self):
        self.bootstrap()
        result, _ = self.run_worker([page(user(active=False))], overlays=(*EMPTY_OVERLAYS[:2], {CONTACT: "active"}))
        self.assertEqual(result["outcome"], "success")
        self.assertEqual(result["inactive_alias_exclusions"], 1)
        self.assertEqual(read_pair(self.box)[1], {})

    # AC-002.5
    def test_invalid_exports_leave_both_active_digests(self):
        self.bootstrap()
        before = observe(self.box), self.box.write_attempts
        full = page(*(user(str(i)) for i in range(200)))
        for pages in ([page()], [full, {"success": 0}], [page(user(), user())],
                      [page(user(" "))], [page("malformed")], [full] * 100,
                      [page(*(user(str(i)) for i in range(201)))]):
            with self.subTest(case=len(pages), first_count=len(pages[0]["data"])):
                result, _ = self.run_worker(pages)
                self.assertEqual(result["outcome"], "validation_failure")
                self.assertEqual((observe(self.box), self.box.write_attempts), before)
        # Unique full pages exercise the page cap independently of the duplicate ID guard.
        pages = [page(*(user(str(n * 200 + i)) for i in range(200))) for n in range(100)]
        result, _ = self.run_worker(pages)
        self.assertEqual(result["outcome"], "validation_failure")
        self.assertEqual((observe(self.box), self.box.write_attempts), before)

    # AC-002.6 AC-002.7
    def test_reviewed_baseline_and_configurable_source_count_guard(self):
        del os.environ["GMG_ALMASHINES_BASELINE_COUNT"]
        self.assertEqual(self.run_worker()[0]["outcome"], "validation_failure")
        self.assertEqual(observe(self.box), (None, None))
        os.environ["GMG_ALMASHINES_BASELINE_COUNT"] = "10"
        self.assertEqual(self.run_worker([page(*(user(str(i), email=f"{i}@example.test") for i in range(10)))])[0]["outcome"],
                         "success")
        before = observe(self.box)
        pages = [page(*(user(str(i), email=f"{i}@example.test") for i in range(8)))]
        os.environ["GMG_ALMASHINES_BASELINE_COUNT"] = "1"
        self.assertEqual(self.run_worker(pages)[0]["outcome"], "validation_failure")
        self.assertEqual(observe(self.box), before)
        os.environ["GMG_ALMASHINES_MAX_DROP_PERCENT"] = "20"
        self.assertEqual(self.run_worker(pages)[0]["outcome"], "success")
        self.assertEqual(observe(self.box)[0]["source_count"], 8)

    # AC-002.8
    def test_required_overlays_and_aliases_fail_before_staging(self):
        self.bootstrap()
        before = observe(self.box), self.box.write_attempts
        for overlays in (
            (None, *EMPTY_OVERLAYS[1:]),
            ({"version": 1, "members": [{"name": "Bad entry"}]}, *EMPTY_OVERLAYS[1:]),
            (EMPTY_OVERLAYS[0], {"version": 1, "members": {"active": {"linkedin_work": []}}}, {}),
            (*EMPTY_OVERLAYS[:2], {"bad-email": "active"}),
            (*EMPTY_OVERLAYS[:2], {CONTACT: ["active"]}),
        ):
            self.assertEqual(self.run_worker(overlays=overlays)[0]["outcome"], "validation_failure")
            self.assertEqual((observe(self.box), self.box.write_attempts), before)
        for factory in (sync_worker.private_overlays, Mock(side_effect=OSError("fixture inaccessible"))):
            self.assertEqual(self.run_worker(overlay_factory=factory)[0]["outcome"], "validation_failure")
            self.assertEqual((observe(self.box), self.box.write_attempts), before)

    # AC-002.9
    def test_source_timeouts_retries_and_failure_keep_last_valid_generation(self):
        self.bootstrap()
        before = observe(self.box)
        extractor = AlmaShinesExtractor("synthetic-api-key", "synthetic-api-secret", quiet=True)
        retry = extractor.session.get_adapter(extractor.base_url).max_retries
        self.assertEqual(retry.total, 3)
        self.assertEqual(retry.allowed_methods, {"POST"})
        self.assertFalse(retry.respect_retry_after_header)
        with patch.object(extractor.session, "post", side_effect=Timeout("fixture")) as post:
            result, _ = self.run_worker(factory=lambda: extractor)
        self.assertEqual(post.call_args.kwargs["timeout"], 10)
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(post.call_args.args[0].rsplit("/", 1)[1], "listUsers")
        self.assertEqual(result["outcome"], "transient_failure")
        self.assertEqual(observe(self.box), before)

    # AC-003.3
    def test_paired_content_addresses_and_unchanged_etag(self):
        self.assertEqual(self.run_worker()[0]["outcome"], "success")
        before = observe(self.box)
        manifest, _ = before
        for name, digest in ((snapshots.snapshot_name, manifest["sha256"]),
                             (membership.roster_name, manifest["roster_sha256"])):
            self.assertEqual(hashlib.sha256(self.box.blobs[name(digest)][1]).hexdigest(), digest)
        writes = self.box.write_attempts
        self.assertEqual(self.run_worker()[0]["outcome"], "unchanged")
        self.assertEqual(observe(self.box), before)
        self.assertEqual(self.box.write_attempts, writes)

    # AC-003.1
    def test_staging_failures_leave_readers_on_previous_pair_until_retry(self):
        self.bootstrap()
        before = observe(self.box)
        old_pair = read_pair(self.box)
        latest = [page(user(email="changed@example.test", name="Changed Profile"))]
        for prefix in ("rosters/", "generations/"):
            self.box.failure_prefix = prefix
            result, log = self.run_worker(latest)
            self.assertEqual((result["outcome"], result["error_category"]), ("transient_failure", "dependency"))
            self.assertNotIn("raw failure canary", log)
            self.assertNotIn(SECRET, log)
            self.assertEqual(observe(self.box), before)
            self.assertEqual(read_pair(self.box), old_pair)
        self.box.failure_prefix = None
        self.assertEqual(self.run_worker(latest)[0]["outcome"], "success")
        pair = read_pair(self.box)
        self.assertNotEqual(old_pair[0], pair[0])
        self.assertNotEqual(old_pair[1], pair[1])

    # AC-003.4
    def test_invalid_staged_key_and_digest_cannot_activate(self):
        self.bootstrap()
        before = observe(self.box)
        directory, roster = artifacts("Updated profile")
        wrong_roster = snapshots.encode_json(membership.build_roster([user()], "wrong-key"))
        with self.assertRaisesRegex(ValueError, "Invalid GMG membership roster"):
            publish_pair(self.box, before, directory, wrong_roster, 1, SECRET)
        self.assertEqual(observe(self.box), before)
        expected_name = snapshots.snapshot_name(hashlib.sha256(directory).hexdigest())
        self.box.upload_blob(expected_name, b"wrong contents", overwrite=True)
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            publish_pair(self.box, before, directory, roster, 1, SECRET)
        self.assertEqual(observe(self.box), before)

    # AC-003.2 AC-003.8
    def test_same_etag_conflict_and_reviewed_rollback_scenario(self):
        evidence = exercise_publish_conflict_rollback(self.box)
        self.assertEqual(evidence["before"], evidence["after_bad_key"])
        self.assertEqual(evidence["before"], evidence["after_rollback"])
        self.assertEqual(evidence["after_switch"], evidence["after_conflict"])
        self.assertTrue(all(old != new for old, new in zip(evidence["before"], evidence["after_switch"])))

    # AC-003.5 AC-005.3
    def test_actual_desk_request_stays_pinned_across_pointer_change(self):
        self.bootstrap()
        flex_env = {
            "GMG_FLEX_ROSTER_SECRET": SECRET, "GMG_FLEX_SESSION_SECRET": "fixture-session",
            "GMG_FLEX_BROKER_SECRET": "fixture-broker", "GMG_FLEX_ORIGIN": "https://fixture.azurewebsites.net",
            "LINKEDIN_CLIENT_ID": "fixture-client", "LINKEDIN_CLIENT_SECRET": "fixture-client-secret",
        }
        with patch.dict(os.environ, flex_env):
            flex = load_module("sync_test_desk", FLEX / "function_app.py")
        import member_desk

        real_lookup = membership.lookup_member_key

        def change_pointer(key, secret):
            member_id = real_lookup(key, secret)
            publish_pair(self.box, observe(self.box), *artifacts("New profile", "new@example.test"), 1, SECRET)
            self.clear_reader_cache()  # A request may straddle the manifest cache's time window.
            return member_id

        with (
            patch.object(flex, "desk_identity", return_value={"rosterKey": membership.roster_lookup_key(CONTACT, SECRET)}),
            patch.object(flex, "lookup_member_key", side_effect=change_pointer),
            patch.object(snapshots, "snapshot_container", return_value=self.box),
            patch.object(membership, "snapshot_container", return_value=self.box),
            patch.object(member_desk, "snapshot_container", return_value=self.box),
        ):
            response = flex.web.test_client().post("/api/desk", base_url=flex.origin,
                                                   headers={"Origin": flex.origin}, data={"name": "Previous profile"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Previous profile", response.data)
        self.assertEqual(read_pair(self.box)[0]["users"][0]["name"], "New profile")

    # AC-005.4
    def test_manifest_cache_expires_and_reader_uses_runtime_identity(self):
        self.bootstrap()
        service = Mock()
        reader = Mock(wraps=self.box)
        service.get_container_client.return_value = reader
        identity = object()
        with (
            patch.dict(os.environ, {"GMG_BLOB_ACCOUNT_URL": "https://fixture.blob.core.windows.net"}),
            patch.object(snapshots, "runtime_identity", return_value=identity),
            patch.object(snapshots, "BlobServiceClient", return_value=service) as blob_service,
            patch.object(snapshots, "monotonic", return_value=0) as clock,
        ):
            self.assertEqual(snapshots.load_snapshot()["users"][0]["name"], "Previous profile")
            publish_pair(self.box, observe(self.box), *artifacts("Updated", "new@example.test"), 1, SECRET)
            clock.return_value = 29
            self.assertEqual(membership.lookup_member(CONTACT, SECRET), "active")
            self.assertEqual(snapshots.load_snapshot()["users"][0]["name"], "Previous profile")
            self.assertEqual(sum(call.args[0] == snapshots.MANIFEST for call in reader.download_blob.call_args_list), 1)
            clock.return_value = 30
            self.assertEqual(snapshots.load_snapshot()["users"][0]["name"], "Updated")
            self.assertIsNone(membership.lookup_member(CONTACT, SECRET))
            self.assertEqual(sum(call.args[0] == snapshots.MANIFEST for call in reader.download_blob.call_args_list), 2)
            self.assertTrue(all(call.kwargs["credential"] is identity for call in blob_service.call_args_list))
            reader.upload_blob.assert_not_called()

    # AC-003.6 AC-003.7
    def test_legacy_pair_and_invalid_paired_reference_never_falls_back(self):
        activate_legacy(self.box)
        with patch.object(snapshots, "snapshot_container", return_value=self.box), \
                patch.object(membership, "snapshot_container", return_value=self.box):
            with snapshots.pin_generation():
                self.assertEqual(snapshots.load_snapshot()["users"][0]["name"], "Legacy profile")
                self.assertEqual(membership.lookup_member("legacy@example.test", SECRET), "active")
            self.assertIsNone(membership.lookup_member("unknown@example.test", SECRET))
            for invalid in (None, "", "1" * 64):
                before, etag = observe(self.box)
                snapshots.update_manifest(self.box, {**before, "roster_sha256": invalid}, etag)
                self.clear_reader_cache()
                with self.assertRaises((ValueError, ResourceNotFoundError)):
                    membership.lookup_member("legacy@example.test", SECRET)

    # AC-003.9
    def test_legacy_operator_commands_cannot_split_an_active_pair(self):
        self.bootstrap()
        manifest, etag = observe(self.box)
        with tempfile.TemporaryDirectory() as temp:
            source_file = Path(temp) / "members.json"
            source_file.write_bytes(snapshots.encode_json({"users": [user()]}))
            with patch.dict(os.environ, {"GMG_INTERNAL_TOKEN": SECRET}), \
                    patch.object(seed, "snapshot_container", return_value=self.box), \
                    patch.object(snapshots, "snapshot_container", return_value=self.box):
                for command in (["activate", manifest["sha256"]], ["membership", "--members", str(source_file)],
                                ["seed", "--members", str(source_file)]):
                    with patch.object(sys, "argv", ["seed_local_directory.py", *command]):
                        with self.assertRaisesRegex(ValueError, "requires a paired update"):
                            seed.main()
        self.assertEqual(observe(self.box), (manifest, etag))
        self.assertNotIn(membership.ROSTER, self.box.blobs)


class WorkerConfigurationTest(unittest.TestCase):
    # AC-001.2 AC-006.1
    def test_only_monitored_timer_and_schedule_override(self):
        self.assertTrue((WORKER / "function_app.py").is_file(), "Timer binding is required")
        for override in (None, "0 5 13 * * *"):
            with patch.dict(os.environ, {} if override is None else {"GMG_ALMASHINES_SYNC_SCHEDULE": override},
                            clear=True):
                timer = load_module("timer_binding_test", WORKER / "function_app.py")
            [function] = timer.app.get_functions()
            self.assertEqual(function.get_function_name(), "AlmaShinesDirectorySync")
            [binding] = json.loads(function.get_function_json())["bindings"]
            self.assertEqual(binding["type"], "timerTrigger")
            self.assertEqual(binding["schedule"], override or "0 0 13 * * *")
            self.assertIs(binding["useMonitor"], True)
            self.assertIs(binding["runOnStartup"], False)

    # AC-001.3 AC-005.1 AC-005.2 AC-006.2 AC-006.3
    def test_opt_in_template_defaults_and_storage_authentication(self):
        self.assertTrue((WORKER / "worker.bicep").is_file(), "Worker template is required")
        config = (WORKER / "worker.bicep").read_text()
        secret_roles = (WORKER / "secret-access.bicep").read_text()
        self.assertIn("scope: secret", secret_roles)
        self.assertIn("principalId: identity.properties.principalId", config)
        self.assertNotIn("deskIdentity", config)
        settings = dict(re.findall(r"{ name: '([^']+)', value: '([^']+)' }", config))
        self.assertEqual(settings["AzureWebJobs.AlmaShinesDirectorySync.Disabled"], "true")
        self.assertEqual(settings["GMG_ALMASHINES_SYNC_ENABLED"], "false")
        self.assertEqual(settings["AzureWebJobsStorage__credential"], "managedidentity")
        self.assertRegex(config, r"AzureWebJobsStorage__clientId', value: identity.properties.clientId")
        self.assertRegex(config, r"AzureWebJobsStorage__blobServiceUri', value: workerStorage.properties.primaryEndpoints.blob")
        self.assertIn("alwaysReady: []", config)
        self.assertEqual(re.findall(r"(?m)^\s+sku: \{\s+name: '([^']+)'", config), ["FC1"])
        self.assertIn("type: 'UserAssignedIdentity'", config)
        self.assertIn("name: '${name}-worker'", config)
        self.assertIn("scope: directory", config)
        self.assertIn("scope: workerStorage", config)
        self.assertNotRegex(config, r"(?i)connectionstring|accountkey|httpTrigger")

    # AC-004.1 AC-003.10
    def test_azurite_runner_uses_validated_fixture_endpoint(self):
        script = WORKER / "test-azurite.sh"
        self.assertTrue(script.is_file(), "Azurite integration runner is required")
        for connection in (
            "BlobEndpoint=https://127.0.0.1:10000/test",
            "BlobEndpoint=http://localhost:10000/test",
            "BlobEndpoint=http://127.0.0.1:10000@elsewhere.test/test",
            " BlobEndpoint=http://127.0.0.1:10000/test",
            "UseDevelopmentStorage=true;BlobEndpoint=http://127.0.0.1:10000/test",
        ):
            env = {**os.environ, "NIGHTSHIFT_AZURITE_CONNECTION_STRING": connection}
            result = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Azurite Blob endpoint must use HTTP on 127.0.0.1", result.stderr)
        if "NIGHTSHIFT_AZURITE_CONNECTION_STRING" in os.environ:
            result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("PASS: directory and roster publish, conflict, and rollback", result.stdout)

    # AC-001.4
    def test_existing_deployment_workflows_do_not_reference_worker(self):
        workflows = ROOT / ".github/workflows"
        files = list(workflows.glob("*.yml")) + list(workflows.glob("*.yaml"))
        self.assertTrue(files)
        for path in files:
            self.assertNotIn("almashines-sync", path.read_text())

    # AC-001.8 AC-005.7
    def test_operator_runbook_covers_activation_diagnostics_and_revocations(self):
        self.assertTrue((WORKER / "README.md").is_file(), "Operator runbook is required")
        runbook = (WORKER / "README.md").read_text()
        for phrase in (
            "0 0 13 * * *", "GMG_ALMASHINES_SYNC_ENABLED", "AzureWebJobs.AlmaShinesDirectorySync.Disabled",
            "GMG_ALMASHINES_BASELINE_COUNT", "reviewed positive baseline", "greater than 10%",
            "Blob Data Owner", "Blob Data Contributor", "Key Vault Secrets User",
            "GMG_ALMASHINES_API_KEY", "GMG_ALMASHINES_API_SECRET", "GMG_FLEX_ROSTER_SECRET",
            "Release and verify paired Desk readers", "No production rollout is included",
            "Inspect the single result", "validation or dependency failure", "turn the worker off",
            "review membership revocations", "--revocations-reviewed", "atomically switches both references",
            "no public sync endpoint", "no new paid always-on service",
            "https://learn.microsoft.com/en-us/azure/azure-functions/functions-bindings-timer",
            "https://learn.microsoft.com/en-us/azure/azure-functions/disable-function",
            "https://learn.microsoft.com/en-us/azure/azure-functions/manage-connections",
        ):
            self.assertIn(phrase, runbook)
        self.assertNotRegex(runbook, r"(?i)AccountKey=|https://[\w.-]+\.azurewebsites\.net|@example.test")


def exercise_publish_conflict_rollback(container):
    def active_digests():
        pair, _ = observe(container)
        return [pair["sha256"], pair["roster_sha256"]]

    _, first = publish_pair(container, observe(container), *artifacts("First profile"), 1, SECRET)
    evidence = {"before": active_digests()}
    observed = observe(container)
    try:
        publish_pair(container, observed, *artifacts("Denied profile"), 1, "different-key")
    except ValueError:
        pass
    else:
        raise AssertionError("Wrong key check did not block publication.")
    evidence["after_bad_key"] = active_digests()
    assert evidence["before"] == evidence["after_bad_key"]
    winner = artifacts("Second profile", "different@example.test")
    _, second = publish_pair(container, observed, *winner, 1, SECRET)
    evidence["after_switch"] = active_digests()
    assert all(old != new for old, new in zip(evidence["before"], evidence["after_switch"]))
    try:
        publish_pair(container, observed, *artifacts("Stale profile", "stale@example.test"), 1, SECRET)
    except ResourceModifiedError:
        pass
    else:
        raise AssertionError("Stale ETag was accepted.")
    evidence["after_conflict"] = active_digests()
    assert evidence["after_conflict"] == evidence["after_switch"]
    rollback_pair(container, generation_id(first), generation_id(second), SECRET)
    evidence["after_rollback"] = active_digests()
    assert evidence["after_rollback"] == evidence["before"]
    assert read_pair(container)[0]["users"][0]["name"] == "First profile"
    return evidence


if __name__ == "__main__":
    if sys.argv[1:] == ["--azurite"]:
        from paired_directory import generation_id, publish_pair, rollback_pair

        from azure.storage.blob import BlobServiceClient

        service = BlobServiceClient.from_connection_string(
            os.environ["GMG_BLOB_CONNECTION_STRING"], api_version="2023-11-03",
            retry_total=0, connection_timeout=4, read_timeout=8, use_env_settings=False,
        )
        container = service.get_container_client(f"gmg-sync-fixture-{uuid4().hex}")
        container.create_container()
        try:
            evidence = exercise_publish_conflict_rollback(container)
        finally:
            container.delete_container()
        print(json.dumps(evidence, sort_keys=True))
        print("PASS: directory and roster publish, conflict, and rollback")
    else:
        unittest.main()
