"""Run with python -m examples.mcp_marathi_journey [success|no-match|stale].

All records are synthetic. The two MCP applications run in process, with no
enrollment, outbound request, model, message, or persistent state.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json

from starlette.testclient import TestClient

from gmg_mcp.authorization import ISSUER, READ_SCOPE, RESOURCE, TokenRecord, create_protected_app
from gmg_mcp.events import create_events_app
from gmg_mcp.introductions import IntroductionRegister
from gmg_mcp.programs import PROGRAM_FIXTURES

SCENARIOS = ("success", "no-match", "stale")
REGISTRATION = "https://example.org/register/workshop"


def _call(client, name, *, actor=None, **arguments):
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
    if actor is not None:
        headers["Authorization"] = f"Bearer {actor}"
    response = client.post(
        "/mcp", headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": arguments}},
    )
    response.raise_for_status()
    result = response.json()["result"]
    if result["isError"]:
        raise RuntimeError(f"Fixture call failed for {name}")
    return result["structuredContent"]


def run(scenario="success"):
    if scenario not in SCENARIOS:
        raise ValueError("Unknown scenario")
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    roster = {"entrepreneur": True, "mentor": True}
    tokens = {
        subject: TokenRecord(ISSUER, RESOURCE, 4102444800, (READ_SCOPE, "gmg:member:read"), subject, "member")
        for subject in roster
    }
    mentor = {
        "name": "Synthetic Mentor", "visible_to_members": True,
        "current-city": "Fremont", "current-state": "CA",
        "work_experiences": [{"designation": "Accountant", "company": "Example Inc"}],
    }
    introductions = IntroductionRegister(lambda: now, roster, {"mentor"})
    members = create_protected_app(tokens.get, roster=roster, introductions=introductions,
                                   directory=lambda: [] if scenario == "no-match" else [mentor])
    event = {
        "id": "ewc-workshop", "version": 1, "title": "Synthetic entrepreneurship workshop",
        "start": "2030-01-15T12:00:00Z", "timezone": "Asia/Kolkata", "location": "Pune",
        "source_url": "https://ewc.garjemarathi.com/", "registration_url": REGISTRATION,
    }

    def source():
        if now.day != 1:
            raise OSError("Fixture refresh failed")
        return [event]

    events = create_events_app(source, lambda: now, programs=PROGRAM_FIXTURES)
    outcome = []
    result = {"scenario": scenario, "outcome": outcome}
    with (TestClient(members, base_url="http://127.0.0.1:8766") as protected,
          TestClient(events, base_url="http://127.0.0.1:8765") as catalog):
        found = _call(protected, "gmg_find_expertise", actor="entrepreneur",
                      need="मला हिशेब आणि करासाठी मदत हवी आहे", location="Bay Area")
        outcome.append("marathi_search")
        if not found["members"]:
            outcome.append("no_match")
            return result
        if found["members"][0]["name"] != mentor["name"]:
            raise RuntimeError("Unexpected mentor")
        outcome.append("mentor_matched")

        program, = _call(catalog, "gmg_find_programs", query="उद्योजिका")["programs"]
        # Only the linked workshop offers a handoff. Program enrollment is unknown.
        snapshot = _call(catalog, "gmg_list_events")
        if scenario == "stale":
            now += timedelta(days=2)
            snapshot = _call(catalog, "gmg_list_events")
        if snapshot["stale"]:
            outcome.append("stale")
            return result
        workshop, = [workshop for workshop in snapshot["events"]
                     if workshop["source_url"] == program["source_url"] and workshop["id"] == event["id"]]
        if program["audience"] != "entrepreneur" or workshop["registration_url"] != REGISTRATION:
            raise RuntimeError("Unexpected workshop")
        outcome.extend(["workshop_eligible", workshop["registration_url"]])

        request = _call(protected, "gmg_request_introduction", actor="entrepreneur",
                        recipient="mentor", idempotency_key="synthetic-journey")
        _call(protected, "gmg_respond_introduction", actor="mentor",
              request_id=request["request_id"], action="accept")
        status = _call(protected, "gmg_get_introduction", actor="entrepreneur",
                       request_id=request["request_id"])
        outcome.append(status["status"])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=SCENARIOS, nargs="?", default="success")
    print(json.dumps(run(parser.parse_args().scenario)))
