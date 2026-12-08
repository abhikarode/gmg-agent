import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from threading import Barrier, Lock
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.data.tables import TableEntity, TableServiceClient, UpdateMode

import projects


def _stale_write():
    error = HttpResponseError()
    error.status_code = 412
    return error


class FakeTable:
    """Small locked table double for behavior and route tests."""

    def __init__(self):
        self.rows = {}
        self.lock = Lock()
        self.attempts = 0

    def create_entity(self, entity):
        with self.lock:
            key = (entity["PartitionKey"], entity["RowKey"])
            assert key not in self.rows
            self.rows[key] = (1, dict(entity))

    def get_entity(self, partition, row):
        with self.lock:
            entry = self.rows.get((partition, row))
            if entry is None:
                error = ResourceNotFoundError()
                error.error_code = "EntityNotFound"
                raise error
            version, entity = entry
            record = TableEntity(entity)
            record.metadata["etag"] = str(version)
            return record

    def query_entities(self, query, *, parameters, select):
        assert query == "PartitionKey eq @partition"
        with self.lock:
            return [{name: row[name] for name in select} for (partition, _), (_, row) in self.rows.items()
                    if partition == parameters["partition"]]

    def update_entity(self, entity, *, mode, etag, match_condition):
        assert mode == UpdateMode.REPLACE
        assert match_condition == MatchConditions.IfNotModified
        with self.lock:
            self.attempts += 1
            key = (entity["PartitionKey"], entity["RowKey"])
            version, _ = self.rows[key]
            if str(version) != etag:
                raise _stale_write()
            self.rows[key] = (version + 1, dict(entity))


def _create(*, steward=True, deadline="2099-12-07", roles=None):
    if roles is None:
        roles = [("Design", 1), ("Documentation", 1)]
    return projects.create_project("owner", steward, "Community guide", "Help the CoE prepare a guide.",
                                   "A guide for new volunteers", deadline, roles)


def _update(project_id, actor, action, **form):
    projects.update_project(project_id, actor, f"Fixture {actor}", actor in ("owner", "other-steward"), action, form)


def _detail(project_id, actor="owner"):
    return projects.get_project(project_id, actor, actor in ("owner", "other-steward"))


def _accept_one_of_two(project_id, table):
    for member in ("first", "second"):
        _update(project_id, member, "apply", role_id="role-1")
    application_ids = [app["id"] for app in _detail(project_id)["applications"]]
    simultaneous_writes = Barrier(2, timeout=10)
    actual_update = table.update_entity

    def together(entity, **options):
        simultaneous_writes.wait()
        return actual_update(entity, **options)

    def accept(application_id):
        try:
            _update(project_id, "owner", "accept", application_id=application_id)
        except projects.ProjectError as error:
            return str(error)
        return "accepted"

    with patch.object(table, "update_entity", side_effect=together), ThreadPoolExecutor(max_workers=2) as threads:
        return list(threads.map(accept, application_ids))


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        storage = patch("projects.table_client", return_value=self.table)
        clock = patch("projects._today", return_value=date(2099, 12, 7))
        self.addCleanup(storage.stop)
        self.addCleanup(clock.stop)
        storage.start()
        clock.start()

    def test_coordinator_publishes_an_admin_only_work_plan(self):
        project_id = _create()
        self.assertIsNone(_detail(project_id, "member")["work_plan"])
        self.assertNotIn("work_plan_tsv", _detail(project_id, "member"))
        with patch("projects.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 9, 2, 30, tzinfo=UTC)
            _update(project_id, "owner", "publish_plan", plan_revision="",
                    plan_tsv="task\tOWNER\tStatus\r\nDraft guide\tFixture Writer\tin progress\r\nPublish guide\t\t")
        admin_view = _detail(project_id, "other-steward")
        plan = admin_view["work_plan"]
        self.assertEqual(plan["rows"], [
            {"task": "Draft guide", "owner": "Fixture Writer", "status": "In progress"},
            {"task": "Publish guide", "owner": "Unassigned", "status": "Not reported"},
        ])
        self.assertEqual(plan["published_at"], "2026-12-09T02:30:00+00:00")
        self.assertEqual(plan["published_on"], "2026-12-08")
        self.assertNotIn("work_plan_tsv", admin_view)
        self.assertFalse(admin_view["can_manage"])
        member_view = _detail(project_id, "member")
        self.assertIsNone(member_view["work_plan"])
        self.assertNotIn("work_plan_tsv", member_view)
        self.assertTrue(member_view["can_apply"])
        self.assertIsNone(projects.get_project(project_id, "owner", False)["work_plan"])
        self.assertNotIn("work_plan", projects.list_projects("member", False)[0])
        self.assertEqual(projects._plan_rows(_detail(project_id)["work_plan_tsv"]), plan["rows"])

    def test_work_plan_rejects_invalid_paste_and_non_coordinators(self):
        project_id = _create()
        header = "Task\tOwner\tStatus\n"
        valid = header + "Draft guide\tFixture Writer\tNot started"
        for actor in ("member", "other-steward"):
            with self.subTest(actor=actor), self.assertRaises(projects.ProjectForbidden):
                _update(project_id, actor, "publish_plan", plan_tsv=valid)
        with self.assertRaises(projects.ProjectForbidden):
            projects.update_project(project_id, "owner", "Fixture owner", False, "publish_plan", {"plan_tsv": valid})
        for invalid in (
            '"Task\tOwner\tStatus',
            "Owner\tTask\tStatus\nFixture Writer\tDraft guide\t",
            header,
            header + "Draft guide\tFixture Writer",
            header + "Draft guide\tFixture Writer\tmaybe",
            header + "Draft guide\tprivate@example.test\tDone",
            header + '"Draft\nwith notes"\tFixture Writer\tDone',
            header + 'Draft guide\t"Fixture\tWriter"\tDone',
            header + ("Draft guide\tFixture Writer\tDone\n" * (projects.MAX_PLAN_ROWS + 1)),
            header + ("ट" * projects.MAX_PLAN_TSV_BYTES),
        ):
            with self.subTest(tsv=invalid[:60]), self.assertRaises(projects.ProjectError):
                _update(project_id, "owner", "publish_plan", plan_tsv=invalid)
        self.assertIsNone(_detail(project_id, "member")["work_plan"])
        self.assertEqual(self.table.attempts, 0)

    def test_task_status_updates_one_current_row_and_survives_project_delivery(self):
        project_id = _create()
        tsv = "Task\tOwner\tStatus\nDraft guide\tFixture member\t\nPublish guide\t\tNot started"
        _update(project_id, "owner", "publish_plan", plan_tsv=tsv)
        starting_plan = _detail(project_id)["work_plan"]
        revision = starting_plan["revision"]
        _update(project_id, "member", "apply", role_id="role-1", note="Private applicant note")
        _update(project_id, "owner", "accept", application_id=_detail(project_id)["applications"][0]["id"])
        _update(project_id, "owner", "activate")
        for actor in ("member", "other-steward"):
            with self.subTest(actor=actor), self.assertRaises(projects.ProjectForbidden):
                _update(project_id, actor, "update_task_status", plan_revision=revision,
                        task_index="0", task_status="Done")
        for index, status in (("00", "Done"), ("-1", "Done"), ("2", "Done"), ("0", "done"), ("0", "")):
            with self.subTest(index=index, status=status), self.assertRaises(projects.ProjectError):
                _update(project_id, "owner", "update_task_status", plan_revision=revision,
                        task_index=index, task_status=status)
        _update(project_id, "owner", "update_task_status", plan_revision=revision,
                task_index="0", task_status="Done")
        updated_plan = _detail(project_id, "other-steward")["work_plan"]
        self.assertNotEqual(updated_plan["revision"], revision)
        self.assertEqual(updated_plan["rows"][0], dict(starting_plan["rows"][0], status="Done"))
        self.assertEqual(updated_plan["rows"][1], starting_plan["rows"][1])
        with self.assertRaises(projects.ProjectConflict):
            _update(project_id, "owner", "update_task_status", plan_revision=revision,
                    task_index="1", task_status="Blocked")
        with self.assertRaises(projects.ProjectConflict):
            _update(project_id, "owner", "publish_plan", plan_revision=revision, plan_tsv=tsv)
        _update(project_id, "owner", "complete", outcome="Published guide")
        member_view = _detail(project_id, "member")
        self.assertEqual(member_view["status"], "completed")
        self.assertEqual(member_view["my_application"]["status"], "accepted")
        self.assertIsNone(member_view["work_plan"])
        self.assertEqual(_detail(project_id, "other-steward")["work_plan"], updated_plan)
        self.assertNotIn("Private applicant note", str(member_view))

    def test_existing_volunteers_fill_places_and_keep_names_private(self):
        project_id = _create()
        _update(project_id, "member", "apply", role_id="role-1", note="Preserve this note.")
        row = self.table.get_entity(projects.PARTITION, project_id)
        before = json.loads(row["Snapshot"])
        roles = [("Design", 2), ("Documentation", 1)]
        volunteers = [("member", "Confirmed Designer", "role-1"), (None, "Worksheet Writer", "role-2")]
        updated = projects.record_assigned_volunteers(before, roles, volunteers)
        self.assertEqual(updated, projects.record_assigned_volunteers(updated, roles, volunteers))
        linked = [("member", "Confirmed Designer", "role-1"), ("writer", "Worksheet Writer", "role-2")]
        updated = projects.record_assigned_volunteers(updated, roles, linked)
        self.assertEqual(len(updated["applications"]), 2)
        self.assertEqual(updated, projects.record_assigned_volunteers(updated, roles, volunteers))
        entity = projects._entity(project_id, updated)
        self.assertNotIn("Worksheet Writer", entity["Summary"])
        self.table.update_entity(entity, mode=UpdateMode.REPLACE, etag=row.metadata["etag"],
                                 match_condition=MatchConditions.IfNotModified)
        manager = _detail(project_id)
        self.assertEqual(manager["applications"], [])
        self.assertEqual({person["name"] for person in manager["assigned_volunteers"]},
                         {"Confirmed Designer", "Worksheet Writer"})
        self.assertEqual([role["filled"] for role in manager["roles"]], [1, 1])
        self.assertEqual(_detail(project_id, "writer")["my_assignment"], {"role_id": "role-2"})
        self.assertEqual(_detail(project_id, "writer")["assigned_volunteers"], [])
        self.assertIsNone(_detail(project_id, "another")["my_assignment"])
        with self.assertRaisesRegex(projects.ProjectError, "already have"):
            _update(project_id, "writer", "apply", role_id="role-1")
        with self.assertRaisesRegex(projects.ProjectError, "role is full"):
            _update(project_id, "another", "apply", role_id="role-2")
        self.assertTrue(manager["can_activate"])
        _update(project_id, "owner", "activate")
        self.assertEqual(_detail(project_id)["status"], "active")

    def test_assignment_rejects_duplicate_people_and_over_capacity(self):
        project_id = _create()
        row = self.table.get_entity(projects.PARTITION, project_id)
        before = json.loads(row["Snapshot"])
        roles = [("Design", 1), ("Documentation", 1)]
        with self.assertRaisesRegex(projects.ProjectError, "only once"):
            projects.record_assigned_volunteers(before, roles,
                                               [("member", "Volunteer", "role-1"), (None, "Volunteer", "role-2")])
        with self.assertRaisesRegex(projects.ProjectError, "Increase the capacity"):
            projects.record_assigned_volunteers(before, roles,
                                               [("member", "First Volunteer", "role-1"), (None, "Second Volunteer", "role-1")])
        self.assertEqual(before["applications"], {})

    def test_assignment_can_add_a_workstream_and_preserve_existing_roles(self):
        project_id = _create()
        row = self.table.get_entity(projects.PARTITION, project_id)
        before = json.loads(row["Snapshot"])
        roles = [("Design", 1), ("Documentation", 1), ("Sponsor outreach", 1)]
        updated = projects.record_assigned_volunteers(before, roles, [("partner", "Fixture Sponsor Lead", "role-3")])
        self.assertEqual(list(updated["roles"]), ["role-1", "role-2", "role-3"])
        self.assertEqual({key: updated["roles"][key] for key in before["roles"]}, before["roles"])
        self.assertEqual([role["filled"] for role in projects._summary(project_id, updated)["roles"]], [0, 0, 1])
        with self.assertRaisesRegex(projects.ProjectError, "Preserve the existing role IDs"):
            projects.record_assigned_volunteers(updated, roles[:2], [])

    def test_validation_and_verified_member_access(self):
        self.assertEqual(projects.list_projects("member", False), [])
        with self.assertRaises(projects.ProjectForbidden):
            projects.list_projects("", True)
        with self.assertRaises(projects.ProjectForbidden):
            _create(steward=False)
        for deadline in ("2099-12-06", "20991207", "2101-01-01", "invalid"):
            with self.subTest(deadline=deadline), self.assertRaises(projects.ProjectError):
                _create(deadline=deadline)
        for roles in ([], [("Design", 0)], [("Design", 13)], [("Design", True)],
                      [("Design lead", 1), ("dEsIgn  lead", 2)], [(f"Role {i}", 12) for i in range(3)],
                      [(f"Role {i}", 1) for i in range(projects.MAX_ROLES + 1)]):
            with self.subTest(roles=roles), self.assertRaises(projects.ProjectError):
                _create(roles=roles)
        project_id = _create()
        self.assertEqual(projects.list_projects("member", False)[0]["id"], project_id)
        self.assertIsNone(_detail(uuid4().hex, "member"))
        with self.assertRaises(projects.ProjectNotFound):
            _update("bad-id", "member", "apply", role_id="role-1")
        self.assertEqual(self.table.attempts, 0)

    def test_private_application_details_and_replacement(self):
        project_id = _create()
        _update(project_id, "member", "apply", role_id="role-1", note="Private applicant note")
        application = _detail(project_id, "member")["my_application"]
        self.assertEqual(application["role_id"], "role-1")
        self.assertEqual(application["status"], "pending")
        self.assertEqual(set(application), {"id", "role_id", "status"})
        self.assertEqual(_detail(project_id)["applications"][0]["note"], "Private applicant note")
        for actor in ("observer", "other-steward"):
            view = _detail(project_id, actor)
            self.assertFalse(view["can_manage"])
            self.assertIsNone(view["my_application"])
            self.assertEqual(view["applications"], [])
            self.assertNotIn("Fixture member", str(view))
            self.assertNotIn("Fixture member", str(projects.list_projects(actor, True)))
            with self.assertRaises(projects.ProjectForbidden):
                _update(project_id, actor, "accept", application_id=application["id"])
        with self.assertRaisesRegex(projects.ProjectError, "already have"):
            _update(project_id, "member", "apply", role_id="role-2")
        _update(project_id, "member", "withdraw")
        self.assertEqual(_detail(project_id)["applications"][0]["note"], "")
        _update(project_id, "member", "apply", role_id="role-2")
        replacement = _detail(project_id, "member")["my_application"]
        self.assertNotEqual(replacement["id"], application["id"])
        with self.assertRaisesRegex(projects.ProjectError, "no longer pending"):
            _update(project_id, "owner", "accept", application_id=application["id"])
        _update(project_id, "owner", "decline", application_id=replacement["id"])
        self.assertEqual(_detail(project_id, "member")["my_application"]["status"], "declined")

    def test_revoked_steward_cannot_manage_or_apply_to_their_project(self):
        project_id = _create()
        _update(project_id, "member", "apply", role_id="role-1")
        application = _detail(project_id)["applications"][0]
        ordinary_view = projects.get_project(project_id, "owner", False)
        self.assertEqual(ordinary_view["applications"], [])
        self.assertFalse(ordinary_view["can_manage"])
        self.assertFalse(ordinary_view["can_apply"])
        with self.assertRaises(projects.ProjectForbidden):
            projects.update_project(project_id, "owner", "Fixture owner", False, "accept",
                                    {"application_id": application["id"]})
        with self.assertRaises(projects.ProjectForbidden):
            projects.update_project(project_id, "owner", "Fixture owner", False, "apply", {"role_id": "role-1"})

    def test_deadline_is_inclusive_and_does_not_block_owner_decisions(self):
        project_id = _create()
        _update(project_id, "first", "apply", role_id="role-1")
        with patch("projects._today", return_value=date(2099, 12, 8)):
            self.assertFalse(projects.list_projects("other", False)[0]["recruiting_open"])
            self.assertFalse(_detail(project_id, "other")["can_apply"])
            with self.assertRaisesRegex(projects.ProjectError, "Applications have closed"):
                _update(project_id, "other", "apply", role_id="role-1")
            application = _detail(project_id)["applications"][0]
            _update(project_id, "owner", "accept", application_id=application["id"])
        self.assertEqual(_detail(project_id, "first")["my_application"]["status"], "accepted")

    def test_activation_freezes_the_team_and_members_see_delivery(self):
        project_id = _create()
        with self.assertRaisesRegex(projects.ProjectError, "at least one"):
            _update(project_id, "owner", "activate")
        _update(project_id, "first", "apply", role_id="role-1")
        _update(project_id, "second", "apply", role_id="role-2")
        first, second = _detail(project_id)["applications"]
        _update(project_id, "owner", "accept", application_id=first["id"])
        _update(project_id, "owner", "activate")
        self.assertEqual(_detail(project_id, "second")["my_application"]["status"], "closed")
        for actor, action, form in [("owner", "accept", {"application_id": second["id"]}),
                                    ("first", "withdraw", {}), ("owner", "complete", {}),
                                    ("second", "complete", {"outcome": "Wrong actor"})]:
            with self.subTest(action=action), self.assertRaises(projects.ProjectError):
                _update(project_id, actor, action, **form)
        for url in ("http://example.test", "javascript:alert(1)", "https:///missing-host",
                    "https://name:secret@example.test", "https://example.test\\@other.test"):
            with self.subTest(url=url), self.assertRaises(projects.ProjectError):
                _update(project_id, "owner", "complete", outcome="Published guide", artifact_url=url)
        self.assertEqual(_detail(project_id, "first")["status"], "active")
        _update(project_id, "owner", "complete", outcome="Published guide", artifact_url="https://example.test/guide")
        view = _detail(project_id, "observer")
        self.assertEqual(view["status"], "completed")
        self.assertEqual(view["outcome"], "Published guide")
        self.assertEqual(view["artifact_url"], "https://example.test/guide")
        self.assertEqual(view["applications"], [])

    def test_concurrent_acceptances_cannot_overfill_a_role(self):
        project_id = _create()
        self.assertCountEqual(_accept_one_of_two(project_id, self.table), ["accepted", "This role is already full."])
        self.assertEqual(_detail(project_id)["roles"][0]["filled"], 1)

    def test_stale_write_retry_is_bounded(self):
        project_id = _create()
        with patch.object(self.table, "update_entity", side_effect=_stale_write()) as writes:
            with self.assertRaises(projects.ProjectConflict):
                _update(project_id, "member", "apply", role_id="role-1")
        self.assertEqual(writes.call_count, projects.WRITE_ATTEMPTS)
        self.assertIsNone(_detail(project_id, "member")["my_application"])


@unittest.skipUnless(os.getenv("GMG_TEST_TABLE_CONNECTION_STRING"), "Azurite Table endpoint not configured")
class ProjectAzuriteTests(unittest.TestCase):
    def test_round_trip_and_simultaneous_acceptance_via_azure_sdk(self):
        connection = os.environ["GMG_TEST_TABLE_CONNECTION_STRING"]
        settings = dict(field.split("=", 1) for field in connection.split(";") if field)
        if urlsplit(settings.get("TableEndpoint", "")).hostname not in ("localhost", "127.0.0.1", "::1"):
            self.skipTest("Projects writes require a local Azurite Table endpoint")
        with TableServiceClient.from_connection_string(connection) as service:
            table = service.create_table(f"testprojects{uuid4().hex}")
            try:
                with (patch("projects.table_client", return_value=table),
                      patch("projects._today", return_value=date(2099, 12, 7))):
                    project_id = _create()
                    self.assertEqual(projects.list_projects("member", False)[0]["id"], project_id)
                    self.assertCountEqual(_accept_one_of_two(project_id, table), ["accepted", "This role is already full."])
                    self.assertEqual(_detail(project_id)["roles"][0]["filled"], 1)
            finally:
                service.delete_table(table.table_name)
