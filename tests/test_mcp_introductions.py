"""Protected introduction lifecycle on synthetic identities with no delivery capability."""

from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import json
from unittest import TestCase
from unittest.mock import patch

REQUEST = "gmg_request_introduction"
RESPOND = "gmg_respond_introduction"
GET = "gmg_get_introduction"


class IntroductionTest(TestCase):
    def start(self):
        self.assertIsNotNone(find_spec("gmg_mcp.introductions"), "Introduction status is missing")
        from starlette.testclient import TestClient
        from gmg_mcp.authorization import ISSUER, RESOURCE, READ_SCOPE, TokenRecord, create_protected_app
        from gmg_mcp.introductions import IntroductionRegister

        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.roster = {"requester": True, "mentor": True, "other": True, "inactive": False}
        self.opted_in = {"mentor"}
        records = {
            subject: TokenRecord(
                ISSUER, RESOURCE, 4102444800, (READ_SCOPE, "gmg:member:read"), subject,
                "partner" if subject == "partner" else "member",
            )
            for subject in (*self.roster, "stranger", "partner")
        }
        self.register = IntroductionRegister(lambda: self.now, self.roster, self.opted_in)
        app = create_protected_app(records.get, roster=self.roster, introductions=self.register)
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1:8766"))
        self.assertTrue({GET, REQUEST, RESPOND}.issubset(self.names("requester")))
        self.assertFalse({GET, REQUEST, RESPOND}.intersection(self.names("partner")))

    def rpc(self, subject, method, **params):
        response = self.client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {subject}",
                     "MCP-Protocol-Version": "2025-11-25"},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def names(self, subject):
        return {t["name"] for t in self.rpc(subject, "tools/list")["tools"]}

    def call(self, subject, tool, *, error=None, **arguments):
        result = self.rpc(subject, "tools/call", name=tool, arguments=arguments)
        self.assertEqual(result["isError"], error is not None, result)
        text = result["content"][0]["text"]
        if error:
            self.assertEqual(text, error)
            self.assertNotIn("structuredContent", result)
            return
        public = result["structuredContent"]
        self.assertEqual(public, json.loads(text))
        self.assertEqual(set(public), {"request_id", "status", "handoff"})
        self.assertNotRegex(text, r"@|https?:|mailto:|tel:|requester|mentor|fixture-key")
        return public

    def request(self, subject="requester", key="fixture-key", recipient="mentor", **kwargs):
        return self.call(subject, REQUEST, idempotency_key=key, recipient=recipient, **kwargs)

    @patch("socket.socket.connect", side_effect=AssertionError("outbound request"))
    def test_idempotency_and_consent(self, connect):
        self.start()
        for subject in ("inactive", "stranger", "partner"):
            self.request(subject, error="ACCESS_DENIED")
        self.request(recipient="other", error="ACCESS_DENIED")
        self.request(recipient="requester", error="ACCESS_DENIED")
        self.assertEqual(len(self.register), 0)
        pending = self.request()
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.request(), pending)
        self.assertEqual(self.request(), pending)
        self.assertEqual(len(self.register), 1)
        self.assertNotEqual(self.request("other")["request_id"], pending["request_id"])
        self.assertEqual(len(self.register), 2)
        connect.assert_not_called()

    def test_roles_and_terminal_states(self):
        self.start()
        for actor, action, status in (("mentor", "accept", "accepted"), ("mentor", "decline", "declined"),
                                      ("requester", "cancel", "cancelled")):
            with self.subTest(action=action):
                rid = self.request(key=action)["request_id"]
                wrong_actor = "requester" if actor == "mentor" else "mentor"
                self.call(wrong_actor, RESPOND, request_id=rid, action=action, error="ACCESS_DENIED")
                result = self.call(actor, RESPOND, request_id=rid, action=action)
                self.assertEqual(result["status"], status)
                self.call(actor, RESPOND, request_id=rid, action=action, error="REQUEST_CLOSED")
                self.assertEqual(self.call(wrong_actor, GET, request_id=rid), result)
                self.assertEqual(self.request(key=action), result)

    def test_expiry_and_revocation(self):
        self.start()
        rid = self.request()["request_id"]
        self.now += timedelta(days=8)
        self.assertEqual(self.call("mentor", GET, request_id=rid)["status"], "expired")
        self.call("mentor", RESPOND, request_id=rid, action="accept", error="REQUEST_CLOSED")
        rid = self.request(key="second")["request_id"]
        self.opted_in.clear()
        self.call("mentor", RESPOND, request_id=rid, action="accept", error="REQUEST_CLOSED")
        self.assertEqual(self.call("requester", GET, request_id=rid)["status"], "cancelled")
        self.opted_in.add("mentor")
        rid = self.request(key="third")["request_id"]
        self.roster["requester"] = False
        self.call("requester", GET, request_id=rid, error="ACCESS_DENIED")
        self.call("mentor", RESPOND, request_id=rid, action="accept", error="REQUEST_CLOSED")

    def test_unrelated_callers_and_bad_arguments(self):
        self.start()
        self.request(key="", error="INVALID_ARGUMENTS")
        self.request(key="a" * 81, error="INVALID_ARGUMENTS")
        self.request(subject_override="unrelated", error="INVALID_ARGUMENTS")
        self.assertEqual(len(self.register), 0)
        pending = self.request()
        rid = pending["request_id"]
        for actor in ("other", "partner"):
            self.call(actor, GET, request_id=rid, error="ACCESS_DENIED")
            self.call(actor, RESPOND, request_id=rid, action="accept", error="ACCESS_DENIED")
        self.call("requester", GET, request_id="unknown", error="ACCESS_DENIED")
        self.call("mentor", RESPOND, request_id=rid, action="send", error="INVALID_ARGUMENTS")
        self.assertEqual(self.call("requester", GET, request_id=rid), pending)
