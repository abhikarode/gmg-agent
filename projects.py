"""Bay Area CoE projects and volunteer applications in a private Azure table."""

import csv
import json
import os
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from io import StringIO
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.data.tables import TableClient, UpdateMode

from azure_storage import runtime_identity, storage_endpoint
from membership import expertise_key

TABLE = "gmgprojects"
PARTITION = "bay-area-coe"
MAX_ROLES = 5
MAX_ROLE_CAPACITY = 12
MAX_SEATS = 24
MAX_APPLICATIONS = 36
MAX_STATE_BYTES = 60_000
MAX_PLAN_ROWS = 50
MAX_PLAN_TSV_BYTES = 7_900
PLAN_COLUMNS = ("Task", "Owner", "Status")
PROJECT_TASK_STATUSES = ("Not reported", "Not started", "In progress", "Blocked", "Done")
PLAN_STATUSES = {status.casefold(): status for status in PROJECT_TASK_STATUSES}
WRITE_ATTEMPTS = 4
PILOT_TIME = ZoneInfo("America/Los_Angeles")
PROJECT_ID = re.compile(r"[0-9a-f]{32}")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
EMAIL_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MANAGEMENT_ACTIONS = {"accept", "decline", "activate", "complete", "publish_plan", "update_task_status"}
CONFIRMED_VOLUNTEER = {"accepted", "assigned"}


class ProjectError(ValueError):
    """An application or project action can be corrected by the member."""


class ProjectConflict(ProjectError):
    """Concurrent updates exhausted the bounded write retry."""


class ProjectForbidden(ProjectError):
    """This member does not have permission to perform the action."""


class ProjectNotFound(ProjectError):
    """The requested project does not exist."""


@lru_cache(maxsize=1)
def table_client() -> TableClient:
    endpoint = os.getenv("GMG_PROJECTS_TABLE_URL")
    connection = os.getenv("GMG_PROJECTS_TABLE_CONNECTION_STRING")
    if bool(endpoint) == bool(connection):
        raise ValueError("Select one Projects & Requests storage authentication method.")
    options = {"table_name": TABLE, "connection_timeout": 2, "read_timeout": 3, "retry_total": 0}
    if endpoint:
        return TableClient(storage_endpoint(endpoint, "table"), credential=runtime_identity(), **options)
    return TableClient.from_connection_string(connection, **options)


def _actor(member_id: str) -> str:
    if not member_id or not member_id.strip():
        raise ProjectForbidden("Sign in with a verified GMG membership to use Projects & Requests.")
    return expertise_key(f"projects:{member_id}")


def _today() -> date:
    return datetime.now(PILOT_TIME).date()


def _text(value: str, field: str, limit: int, *, optional=False, multiline=False) -> str:
    value = value.replace("\r\n", "\n").strip()
    if not value and not optional:
        raise ProjectError(f"Enter {field}.")
    if len(value) > limit:
        raise ProjectError(f"Use up to {limit} characters for {field}.")
    if CONTROL_CHARACTERS.search(value) or (not multiline and any(char in value for char in "\n\t")):
        raise ProjectError(f"Use plain text for {field}.")
    return value


def _deadline(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ProjectError("Choose a valid application deadline.") from None
    today = _today()
    if value != parsed.isoformat() or not today <= parsed <= today + timedelta(days=365):
        raise ProjectError("Choose an application deadline between today and one year from today.")
    return value


def _artifact_url(value: str) -> str:
    value = _text(value, "the artifact link", 500, optional=True)
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and parts.hostname and parts.username is None
                and not any(char.isspace() or char == "\\" for char in value)):
            return value
    except ValueError:
        pass
    raise ProjectError("Enter an HTTPS artifact link without sign-in credentials.")


def _summary(project_id: str, state: dict) -> dict:
    filled = dict.fromkeys(state["roles"], 0)
    for application in state["applications"].values():
        if application["status"] in CONFIRMED_VOLUNTEER:
            filled[application["role_id"]] += 1
    return {
        "id": project_id,
        **{field: state[field] for field in ("title", "brief", "deliverable", "deadline", "status")},
        "roles": [dict(role, id=role_id, filled=filled[role_id]) for role_id, role in state["roles"].items()],
    }


def _entity(project_id: str, state: dict) -> dict:
    snapshot = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()
    if len(snapshot) > MAX_STATE_BYTES:
        raise ProjectError("This project has reached its application storage limit.")
    return {
        "PartitionKey": PARTITION,
        "RowKey": project_id,
        "Summary": json.dumps(_summary(project_id, state), ensure_ascii=False, separators=(",", ":")),
        "Snapshot": snapshot,
    }


def _read_project(table: TableClient, project_id: str):
    if not PROJECT_ID.fullmatch(project_id):
        return None
    try:
        return table.get_entity(PARTITION, project_id)
    except ResourceNotFoundError as error:
        if error.error_code in ("ResourceNotFound", "EntityNotFound"):
            return None
        raise


def _applications_open(project: dict, today: date) -> bool:
    return project["status"] == "recruiting" and date.fromisoformat(project["deadline"]) >= today


def list_projects(member_id: str, steward: bool) -> list[dict]:
    _actor(member_id)
    rows = table_client().query_entities(
        "PartitionKey eq @partition", parameters={"partition": PARTITION}, select=["Summary"],
    )
    projects = [json.loads(row["Summary"]) for row in rows]
    today = _today()
    for project in projects:
        project["recruiting_open"] = _applications_open(project, today)
    order = {"recruiting": 0, "active": 1, "completed": 2}
    return sorted(projects, key=lambda project: (order[project["status"]], project["deadline"],
                                                  project["title"].casefold()))


def _application_summary(application: dict) -> dict:
    return {field: application[field] for field in ("id", "role_id", "status")}


def _format_work_plan(plan: dict | None) -> str:
    result = StringIO(newline="")
    writer = csv.writer(result, dialect="excel-tab", lineterminator="\n")
    writer.writerow(PLAN_COLUMNS)
    if plan:
        writer.writerows(
            (row["task"], "" if row["owner"] == "Unassigned" else row["owner"],
             "" if row["status"] == "Not reported" else row["status"])
            for row in plan["rows"]
        )
    return result.getvalue()


def get_project(project_id: str, member_id: str, steward: bool) -> dict | None:
    actor = _actor(member_id)
    row = _read_project(table_client(), project_id)
    if row is None:
        return None
    state = json.loads(row["Snapshot"])
    project = _summary(project_id, state)
    applications = state["applications"]
    mine = applications.get(actor)
    is_owner = actor == state["owner"]
    can_manage = steward and is_owner
    recruiting = state["status"] == "recruiting"
    recruiting_open = _applications_open(state, _today())
    has_room = any(role["filled"] < role["capacity"] for role in project["roles"])
    my_assignment = mine if mine and mine["status"] == "assigned" else None
    work_plan = state.get("work_plan") if steward else None
    project.update(
        can_manage=can_manage,
        recruiting_open=recruiting_open,
        can_apply=(recruiting_open and has_room and not is_owner
                   and (not mine or mine["status"] in ("declined", "withdrawn"))
                   and (mine is not None or len(applications) < MAX_APPLICATIONS)),
        can_withdraw=recruiting and bool(mine and mine["status"] == "pending"),
        can_activate=can_manage and recruiting and any(role["filled"] for role in project["roles"]),
        my_application=_application_summary(mine) if mine and not my_assignment else None,
        my_assignment={"role_id": my_assignment["role_id"]} if my_assignment else None,
        applications=[dict(_application_summary(app), name=app["name"], note=app["note"])
                      for app in applications.values() if app["status"] != "assigned"] if can_manage else [],
        assigned_volunteers=[{"name": app["name"], "role_id": app["role_id"]}
                             for app in applications.values() if app["status"] == "assigned"] if can_manage else [],
        outcome=state["outcome"],
        artifact_url=state["artifact_url"],
        work_plan=None if work_plan is None else {
            "rows": [{field: row[field] for field in ("task", "owner", "status")} for row in work_plan["rows"]],
            "revision": work_plan["revision"],
            "published_at": work_plan["published_at"],
            "published_on": datetime.fromisoformat(work_plan["published_at"]).astimezone(PILOT_TIME).date().isoformat(),
        },
    )
    if can_manage:
        project["work_plan_tsv"] = _format_work_plan(work_plan)
    return project


def _role_specs(roles: list[tuple[str, int]]) -> dict:
    if not 1 <= len(roles) <= MAX_ROLES:
        raise ProjectError(f"Add between one and {MAX_ROLES} named roles.")
    titles = set()
    role_specs = {}
    for index, (title_for_role, capacity) in enumerate(roles, start=1):
        title_for_role = _text(title_for_role, "a role title", 70)
        key = " ".join(title_for_role.casefold().split())
        if key in titles:
            raise ProjectError("Give each role a different title.")
        if type(capacity) is not int or not 1 <= capacity <= MAX_ROLE_CAPACITY:
            raise ProjectError(f"Set each role capacity between one and {MAX_ROLE_CAPACITY}.")
        titles.add(key)
        role_specs[f"role-{index}"] = {"title": title_for_role, "capacity": capacity}
    if sum(role["capacity"] for role in role_specs.values()) > MAX_SEATS:
        raise ProjectError(f"This pilot supports up to {MAX_SEATS} volunteer seats per project.")
    return role_specs


def create_project(member_id: str, steward: bool, title: str, brief: str, deliverable: str,
                   deadline: str, roles: list[tuple[str, int]]) -> str:
    actor = _actor(member_id)
    if not steward:
        raise ProjectForbidden("Only a Bay Area CoE steward can publish a project.")
    state = {
        "owner": actor,
        "title": _text(title, "the project title", 90),
        "brief": _text(brief, "the project brief", 700, multiline=True),
        "deliverable": _text(deliverable, "the planned deliverable", 300, multiline=True),
        "deadline": _deadline(deadline),
        "status": "recruiting",
        "roles": _role_specs(roles),
        "applications": {},
        "outcome": "",
        "artifact_url": "",
    }
    project_id = uuid4().hex
    table_client().create_entity(_entity(project_id, state))
    return project_id


def record_assigned_volunteers(state: dict, roles: list[tuple[str, int]],
                               volunteers: list[tuple[str | None, str, str]]) -> dict:
    """Prepare an operator-reviewed staffing update without writing to storage."""
    if state["status"] != "recruiting":
        raise ProjectError("Existing volunteers can be recorded while the project is recruiting.")
    new_roles = _role_specs(roles)
    if not state["roles"].keys() <= new_roles.keys():
        raise ProjectError("Preserve the existing role IDs when recording assigned volunteers.")
    applications = state["applications"].copy()
    actors = set()
    names = set()
    for member_id, raw_name, role_id in volunteers:
        name = _text(raw_name, "the assigned volunteer’s name", 100)
        name_key = " ".join(name.casefold().split())
        unlinked_actor = expertise_key(f"projects:unlinked:{name_key}")
        actor = _actor(member_id) if member_id else unlinked_actor
        if not member_id:
            actor = next((key for key, app in applications.items()
                          if app["status"] == "assigned" and " ".join(app["name"].casefold().split()) == name_key), actor)
        if name_key in names or actor in actors:
            raise ProjectError("Each assigned volunteer must appear only once.")
        if role_id not in new_roles:
            raise ProjectError("Choose an existing role for every assigned volunteer.")
        actors.add(actor)
        names.add(name_key)
        unlinked = applications.pop(unlinked_actor, None) if actor != unlinked_actor else None
        if unlinked and unlinked["role_id"] != role_id:
            raise ProjectError("An assigned volunteer already has a different role. Review the existing assignment first.")
        existing = applications.get(actor) or unlinked
        if existing:
            if existing["role_id"] != role_id:
                raise ProjectError("An assigned volunteer already has a different role. Review the existing request first.")
            if existing["status"] in CONFIRMED_VOLUNTEER:
                applications[actor] = existing
                continue
        applications[actor] = {
            "id": existing["id"] if existing else uuid4().hex,
            "role_id": role_id,
            "status": "assigned",
            "name": name,
            "note": existing["note"] if existing else "",
        }
    if len(applications) > MAX_APPLICATIONS:
        raise ProjectError("This project has reached its application storage limit.")
    updated = {**state, "roles": new_roles, "applications": applications}
    if any(_filled(updated, role_id) > role["capacity"] for role_id, role in new_roles.items()):
        raise ProjectError("Increase the capacity to cover the confirmed volunteers.")
    return updated


def _apply(state: dict, actor: str, display_name: str, form: Mapping[str, str]) -> None:
    if state["owner"] == actor:
        raise ProjectForbidden("Project leads manage roles from this page.")
    if not _applications_open(state, _today()):
        raise ProjectError("Applications have closed for this project.")
    applications = state["applications"]
    if actor in applications and (applications[actor]["status"] == "pending"
                                  or applications[actor]["status"] in CONFIRMED_VOLUNTEER):
        raise ProjectError("You already have an application for this project.")
    role_id = form.get("role_id", "")
    role = state["roles"].get(role_id)
    if role is None:
        raise ProjectError("Choose a role on this project.")
    if _filled(state, role_id) >= role["capacity"]:
        raise ProjectError("That role is full. Choose an open role.")
    if actor not in applications and len(applications) >= MAX_APPLICATIONS:
        raise ProjectError("This project has reached its application limit.")
    applications[actor] = {
        "id": uuid4().hex,
        "role_id": role_id,
        "status": "pending",
        "name": _text(display_name[:100], "your display name", 100, optional=True) or "GMG member",
        "note": _text(form.get("note", ""), "your note", 240, optional=True, multiline=True),
    }


def _filled(state: dict, role_id: str) -> int:
    return sum(app["status"] in CONFIRMED_VOLUNTEER and app["role_id"] == role_id
               for app in state["applications"].values())


def _plan_rows(tsv: str) -> list[dict]:
    if len(tsv.encode("utf-8", errors="surrogatepass")) > MAX_PLAN_TSV_BYTES:
        raise ProjectError("The pasted work plan is too large. Use up to 7,900 bytes.")
    data = csv.reader(StringIO(tsv, newline=""), dialect="excel-tab", strict=True)
    rows = []
    try:
        header = tuple(column.strip().casefold() for column in next(data, ()))
        if header != tuple(column.casefold() for column in PLAN_COLUMNS):
            raise ProjectError("The first row must have the Task, Owner, and Status columns in that order.")
        for row in data:
            if not any(cell.strip() for cell in row):
                continue
            if len(row) != len(PLAN_COLUMNS):
                raise ProjectError(f"Row {data.line_num} must have exactly three columns.")
            task, owner, status = row
            if any(re.search(r"[\t\r\n]", field) or EMAIL_ADDRESS.search(field) for field in (task, owner)):
                raise ProjectError(f"Row {data.line_num} must use one line of text and omit email addresses.")
            progress = PLAN_STATUSES.get(status.strip().casefold() or "not reported")
            if progress is None:
                raise ProjectError(f"Row {data.line_num} must use a status listed on the form.")
            rows.append({
                "task": _text(task, f"a task on row {data.line_num}", 160),
                "owner": _text(owner, f"an owner on row {data.line_num}", 120, optional=True) or "Unassigned",
                "status": progress,
            })
            if len(rows) > MAX_PLAN_ROWS:
                raise ProjectError(f"Use up to {MAX_PLAN_ROWS} tasks per work plan.")
    except csv.Error:
        raise ProjectError("Paste the worksheet cells as tab-separated text.") from None

    if not rows:
        raise ProjectError("Add at least one task to publish a work plan.")
    return rows


def _change_work_plan(state: dict, action: str, form: Mapping[str, str]) -> None:
    previous_plan = state.get("work_plan")
    revision = previous_plan["revision"] if previous_plan else ""
    if form.get("plan_revision", "") != revision:
        raise ProjectConflict("A newer work plan was published. Reload the project before replacing it.")
    if action == "publish_plan":
        rows = _plan_rows(form.get("plan_tsv", ""))
    else:
        if not previous_plan:
            raise ProjectError("Publish a work plan before updating a task.")
        selection = form.get("task_index", "")
        rows = list(previous_plan["rows"])
        if not re.fullmatch(r"0|[1-9][0-9]?", selection) or int(selection) >= len(rows):
            raise ProjectError("Choose a task on the current work plan.")
        status = form.get("task_status", "")
        if status not in PROJECT_TASK_STATUSES:
            raise ProjectError("Choose a status from the list.")
        index = int(selection)
        rows[index] = dict(rows[index], status=status)
    state["work_plan"] = {
        "rows": rows,
        "revision": uuid4().hex,
        "published_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def _change_state(state: dict, actor: str, display_name: str, steward: bool,
                  action: str, form: Mapping[str, str]) -> None:
    if action == "apply":
        _apply(state, actor, display_name, form)
        return
    applications = state["applications"]
    if action == "withdraw":
        mine = applications.get(actor)
        if state["status"] != "recruiting" or not mine or mine["status"] != "pending":
            raise ProjectError("You can withdraw a pending application while the project is recruiting.")
        mine["status"] = "withdrawn"
        mine["note"] = ""
        return
    if action not in MANAGEMENT_ACTIONS:
        raise ProjectError("Choose a project action shown on this page.")
    if not steward or actor != state["owner"]:
        raise ProjectForbidden("Only the project lead with current CoE steward access can make this change.")
    if action in ("publish_plan", "update_task_status"):
        _change_work_plan(state, action, form)
        return
    if action == "complete":
        if state["status"] != "active":
            raise ProjectError("Only an active project can publish a delivery.")
        state["outcome"] = _text(form.get("outcome", ""), "what the team delivered", 650, multiline=True)
        state["artifact_url"] = _artifact_url(form.get("artifact_url", ""))
        state["status"] = "completed"
        return
    if state["status"] != "recruiting":
        raise ProjectError("The team is already finalized for this project.")
    if action == "activate":
        if not any(app["status"] in CONFIRMED_VOLUNTEER for app in applications.values()):
            raise ProjectError("Confirm at least one volunteer before starting this project.")
        for application in applications.values():
            if application["status"] == "pending":
                application["status"] = "closed"
        state["status"] = "active"
        return
    application_id = form.get("application_id")
    application = next((app for app in applications.values() if app["id"] == application_id), None)
    if not application or application["status"] != "pending":
        raise ProjectError("This application is no longer pending. Refresh the project to see its status.")
    role_id = application["role_id"]
    if action == "accept" and _filled(state, role_id) >= state["roles"][role_id]["capacity"]:
        raise ProjectError("This role is already full.")
    application["status"] = "accepted" if action == "accept" else "declined"


def update_project(project_id: str, member_id: str, display_name: str, steward: bool, action: str,
                   form: Mapping[str, str]) -> None:
    actor = _actor(member_id)
    table = table_client()
    for _ in range(WRITE_ATTEMPTS):
        row = _read_project(table, project_id)
        if row is None:
            raise ProjectNotFound("This project is no longer available.")
        state = json.loads(row["Snapshot"])
        _change_state(state, actor, display_name, steward, action, form)
        try:
            table.update_entity(_entity(project_id, state), mode=UpdateMode.REPLACE, etag=row.metadata["etag"],
                                match_condition=MatchConditions.IfNotModified)
        except HttpResponseError as error:
            if error.status_code != 412:
                raise
        else:
            return
    raise ProjectConflict("The project changed while you were working. Refresh and try again.")
