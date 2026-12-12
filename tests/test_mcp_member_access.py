"""Exercise the synthetic membership gate over in-process MCP HTTP."""

import inspect
import json
from time import time
import unittest

from starlette.testclient import TestClient

from gmg_mcp.authorization import ISSUER, READ_SCOPE, RESOURCE, TokenRecord, create_protected_app

ORIGIN = "http://127.0.0.1:8766"
BEARER = "synthetic-member-access-bearer"
SUBJECT = "synthetic-member-access-subject"
TOOL = "gmg_member_fixture"
SCOPES = (READ_SCOPE, "gmg:member:read")
FIXTURE = {"schema_version": 1, "fixture_id": "member-demo", "visibility": "members"}
DENIAL = {"isError": True, "content": [{"type": "text", "text": "ACCESS_DENIED"}]}


def client_for(roster, *, kind="member", scopes=SCOPES):
    record = TokenRecord(ISSUER, RESOURCE, int(time()) + 300, scopes, SUBJECT, kind)
    lookup = {BEARER: record}.get
    # The bearer-only D2 predecessor still serves a real tools/list request.
    if roster is not None and "roster" in inspect.signature(create_protected_app).parameters:
        app = create_protected_app(lookup, roster=roster)
    else:
        app = create_protected_app(lookup)
    return TestClient(app, base_url=ORIGIN)


def rpc(client, method, params=None):
    message = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        message["params"] = params
    return client.post("/mcp", json=message, headers={
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {BEARER}",
        "MCP-Protocol-Version": "2025-11-25",
    })


def call_fixture(client):
    return rpc(client, "tools/call", {"name": TOOL, "arguments": {}})


class MCPMemberAccessTest(unittest.TestCase):
    # AC-004.1: The CI verifier runs these in-process tests via unittest discovery.
    def result(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["jsonrpc"], "2.0")
        self.assertEqual(payload["id"], 1)
        self.assertIn("result", payload, payload)
        return payload["result"]

    def assert_no_tools(self, client):
        self.assertEqual(self.result(rpc(client, "tools/list"))["tools"], [])

    def assert_denied(self, client):
        result = self.result(call_fixture(client))
        self.assertEqual(result, DENIAL)
        self.assertIs(result["isError"], True)

    def test_active_member(self):
        with client_for({SUBJECT: True}) as client:
            # AC-001.1, AC-005.1
            tools = self.result(rpc(client, "tools/list"))["tools"]
            self.assertEqual([tool["name"] for tool in tools], [TOOL])
            response = call_fixture(client)
            # AC-001.2, AC-005.1
            result = self.result(response)
            self.assertIs(result["isError"], False)
            self.assertEqual(result["structuredContent"], FIXTURE)
            # AC-001.3
            (item,) = result["content"]
            self.assertEqual(item["type"], "text")
            self.assertEqual(json.loads(item["text"]), FIXTURE)
            # AC-001.4
            self.assertNotIn(SUBJECT, response.text)
            self.assertNotIn(BEARER, response.text)

    def test_partner_with_active_member_subject(self):
        with client_for({SUBJECT: True}, kind="partner") as client:
            self.assert_no_tools(client)  # AC-002.1
            self.assert_denied(client)  # AC-002.2

    def test_member_with_transport_scope_only(self):
        with client_for({SUBJECT: True}, scopes=(READ_SCOPE,)) as client:
            self.assert_no_tools(client)  # AC-002.3
            self.assert_denied(client)  # AC-002.4

    def test_inactive_member(self):
        # AC-002.5
        with client_for({SUBJECT: False}) as client:
            self.assert_no_tools(client)
            self.assert_denied(client)

    def test_member_absent_from_roster(self):
        # AC-002.6
        with client_for({"synthetic-other-subject": True}) as client:
            self.assert_no_tools(client)
            self.assert_denied(client)

    def test_app_without_roster(self):
        # AC-002.7
        with client_for(None) as client:
            self.assert_no_tools(client)
            self.assert_denied(client)

    def test_membership_revocation_on_same_app(self):
        roster = {SUBJECT: True}
        with client_for(roster) as client:
            result = self.result(call_fixture(client))
            self.assertIs(result["isError"], False)
            self.assertEqual(result["structuredContent"], FIXTURE)
            roster[SUBJECT] = False
            self.assert_denied(client)  # AC-003.1
            self.assert_no_tools(client)  # AC-003.2
