"""Exercise the hosted transport with isolated synthetic identities and no Azure calls."""

import base64
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from itertools import count
import secrets
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from starlette.testclient import TestClient

from agent_grants import SCOPE, decide, digest, generation
from gmg_mcp.hosted import Roster, create_app, from_env
from gmg_mcp.member_tools import MemberDirectory

ORIGIN = "https://agent.example.org"
DESK = "https://desk.example.org"
RETURN = "http://127.0.0.1:5678/cb"
MEMBER = "fixture-profile"
KEY = "c" * 64


class Records:
    def __init__(self):
        self.data = {}
        self.ids = count(1)

    def get(self, key):
        return deepcopy(self.data.get(key, (None, None)))

    def put(self, key, row, version=None):
        if version != self.get(key)[1]:
            return False
        self.data[key] = deepcopy(row), next(self.ids)
        return True

    def consume(self, key, version):
        if version != self.get(key)[1]:
            return False
        del self.data[key]
        return True


class Membership:
    enabled = True

    def current(self, key, owner):
        if self.enabled and key == KEY and owner == digest(MEMBER):
            return {"sha256": "snapshot", "roster_sha256": "roster"}

    def directory(self, snapshot, roster):
        assert (snapshot, roster) == ("snapshot", "roster")
        return MemberDirectory([{"name": "Test Person", "visible_to_members": True, "email": "private@example.org"}])


class HostedTests(unittest.TestCase):
    def setUp(self):
        self.tokens, self.grants, self.roster = Records(), Records(), Membership()
        self.app = create_app(ORIGIN, DESK, self.grants, self.tokens, self.roster, member_daily=2)
        self.c = self.enterContext(TestClient(self.app, base_url=ORIGIN, follow_redirects=False))
        self.reg = {"client_name": "Synthetic connector", "redirect_uris": [RETURN],
                    "grant_types": ["authorization_code","refresh_token"], "token_endpoint_auth_method": "none"}
        self.verifier = secrets.token_urlsafe(40)

    def consent(self, allow=True):
        r = self.c.post("/register", json=self.reg)
        self.assertEqual(r.status_code, 201, r.text)
        self.client_id = r.json()["client_id"]
        args = {"client_id": self.client_id, "redirect_uri": RETURN, "resource": ORIGIN + "/mcp"}
        challenge = base64.urlsafe_b64encode(sha256(self.verifier.encode()).digest()).decode().rstrip("=")
        r = self.c.get("/authorize", params={**args, "code_challenge": challenge, "code_challenge_method": "S256",
                                             "response_type": "code", "state": "request-1", "scope": SCOPE})
        self.assertEqual(r.status_code, 302, r.text)
        self.assertTrue(r.headers["location"].startswith(DESK+"/api/desk/agents?ticket="))
        ticket = parse_qs(urlsplit(r.headers["location"]).query)["ticket"][0]
        self.assertTrue(decide(self.grants, ticket, ORIGIN, {"rosterKey": KEY}, MEMBER, allow))
        self.assertFalse(decide(self.grants, ticket, ORIGIN, {"rosterKey": KEY}, MEMBER, True))
        finish = "/finish?ticket=" + ticket
        with TestClient(create_app(ORIGIN, DESK, self.grants, self.tokens, self.roster), base_url=ORIGIN) as other:
            self.assertEqual(other.get(finish).status_code, 400)
        r = self.c.get(finish)
        self.assertEqual(r.status_code, 303, r.text)
        self.assertEqual(self.c.get(finish).status_code, 400)
        result = parse_qs(urlsplit(r.headers["location"]).query)
        self.assertEqual(result["state"], ["request-1"])
        self.assertEqual(result["iss"], [ORIGIN])
        if not allow:
            self.assertNotIn("code", result)
            self.assertEqual(result["error"], ["access_denied"])
            return
        return {**args, "code": result["code"][0], "grant_type": "authorization_code", "code_verifier": self.verifier}

    def exchange(self):
        args = self.consent()
        self.assertEqual(self.c.post("/token", data={**args, "code_verifier": "x"*60}).status_code, 400)
        self.assertEqual(self.c.post("/token", data={**args, "resource": DESK}).status_code, 400)
        r = self.c.post("/token", data=args)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.c.post("/token", data=args).status_code, 400)
        return r.json()

    def rpc(self, token, method="tools/list", params=None):
        return self.c.post("/mcp", json={"jsonrpc":"2.0","id":1,"method":method,"params": params or {}},
                           headers={"Accept":"application/json, text/event-stream", "Authorization": "Bearer "+token})

    def test_discovery_and_inputs(self):
        self.assertEqual(self.c.get("/healthz").json(), {"status": "ok"})
        self.assertEqual(self.c.get("/.well-known/oauth-protected-resource/mcp").json()["resource"], ORIGIN+"/mcp")
        auth = self.c.get("/.well-known/oauth-authorization-server").json()
        self.assertIn("none", auth["token_endpoint_auth_methods_supported"])
        self.assertTrue(auth["authorization_response_iss_parameter_supported"])
        self.assertEqual(self.rpc("wrong").status_code, 401)
        self.assertEqual(self.c.post("/mcp", json={}, headers={"Origin":DESK}).status_code, 403)
        self.assertEqual(self.c.post("/mcp", content=b"1"*17000).status_code, 413)
        self.assertEqual(self.c.post("/register",json={**self.reg,"redirect_uris":["http://example.org"]}).status_code,400)
        self.assertEqual(self.c.post("/register",json={**self.reg,"scope":"gmg:partner:read"}).status_code,400)
        with patch.dict("os.environ", {"GMG_MCP_ENABLED":"0"}):
            with TestClient(from_env()) as client:
                self.assertEqual(client.post("/mcp").status_code, 503)

    def test_refusal(self):
        self.consent(False)

    def test_member_scopes_limit_and_revocation(self):
        tokens = self.exchange()
        token = tokens["access_token"]
        tools = self.rpc(token).json()["result"]["tools"]
        self.assertEqual({i["name"] for i in tools}, {"gmg_find_member","gmg_find_expertise","gmg_list_events",
                                                      "gmg_get_event","gmg_find_programs","gmg_get_program"})
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))
        args = {"name": "gmg_find_member", "arguments":{"name":"Test Person"}}
        result = self.rpc(token,"tools/call",args)
        self.assertNotIn("private@",result.text)
        self.assertEqual(result.json()["result"]["structuredContent"]["members"][0]["name"],"Test Person")
        self.assertIn("error", self.rpc(token,"tools/call",{"name":"gmg_fixture_lookup"}).json())
        self.assertIn("Test Person",self.rpc(token,"tools/call",args).text)
        self.assertIn("DAILY_LIMIT_REACHED",self.rpc(token,"tools/call",args).text)
        self.roster.enabled = False
        self.assertEqual(self.rpc(token).status_code,401)
        self.roster.enabled = True
        generation(self.grants,digest(MEMBER),revoke=True)
        self.assertEqual(self.rpc(token).status_code,401)
        self.assertEqual(self.c.post("/token",data={"client_id": self.client_id,"grant_type":"refresh_token",
                                                    "refresh_token":tokens["refresh_token"]}).status_code,400)

    def test_pilot_limits_keep_existing_counts_and_report_resets(self):
        token = self.exchange()["access_token"]
        other = self.exchange()["access_token"]
        env = {"GMG_MCP_ENABLED": "1", "GMG_MCP_STORAGE": "fixture", "GMG_MCP_ORIGIN": ORIGIN,
               "GMG_MCP_DESK": DESK, "GMG_MCP_MEMBER_DAILY": "501", "GMG_MCP_DAILY": "2001",
               "GMG_MCP_MONTHLY": "10001"}
        with patch.dict("os.environ", env), patch("gmg_mcp.hosted.records", side_effect=[self.grants, self.tokens]), \
                patch("gmg_mcp.hosted.snapshot_container"), patch("gmg_mcp.hosted.Roster", return_value=self.roster):
            app = from_env()
        self.c = self.enterContext(TestClient(app, base_url=ORIGIN))
        args = {"name": "gmg_find_member", "arguments": {"name": "Test Person"}}

        def call(access=token):
            return self.rpc(access, "tools/call", args).json()["result"]

        def seed(bucket, value):
            key = "limits/" + bucket
            self.assertTrue(self.tokens.put(key, {"count": value}, self.tokens.get(key)[1]))

        def blocked(access, message):
            result = call(access)
            self.assertTrue(result["isError"])
            self.assertEqual(result["content"][0]["text"], message)

        member = "2026-12-29/member-" + digest(MEMBER)
        with patch("gmg_mcp.hosted.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 29, 23, 59, tzinfo=timezone.utc)
            seed(member, 30)
            seed("2026-12-29/service", 200)
            self.assertEqual(call()["structuredContent"]["members"][0]["name"], "Test Person")
            self.assertEqual(self.tokens.get("limits/" + member)[0]["count"], 31)
            self.assertEqual(self.tokens.get("limits/2026-12-29/service")[0]["count"], 201)
            seed(member, 499)
            self.assertFalse(call()["isError"])
            blocked(other, "DAILY_LIMIT_REACHED scope=member limit=500 resets=2026-12-30T00:00:00Z")
            clock.now.return_value = datetime(2026, 12, 30, tzinfo=timezone.utc)
            seed("2026-12-30/service", 1999)
            self.assertFalse(call(other)["isError"])
            blocked(token, "DAILY_LIMIT_REACHED scope=service limit=2000 resets=2026-12-31T00:00:00Z")
            self.assertEqual(self.tokens.get("limits/2026-12/service")[0]["count"], 3)
            clock.now.return_value = datetime(2026, 12, 31, tzinfo=timezone.utc)
            seed("2026-12/service", 9999)
            self.assertFalse(call()["isError"])
            blocked(other, "MONTHLY_LIMIT_REACHED scope=service limit=10000 resets=2027-01-01T00:00:00Z")
            clock.now.return_value = datetime(2027, 1, 1, tzinfo=timezone.utc)
            self.assertFalse(call()["isError"])

    def test_limit_contention_does_not_report_exhaustion_or_return_data(self):
        token = self.exchange()["access_token"]
        args = {"name": "gmg_find_member", "arguments": {"name": "Test Person"}}
        with patch.object(self.tokens, "put", return_value=False) as write:
            result = self.rpc(token, "tools/call", args).json()["result"]
            self.assertEqual(write.call_count, 5)
            self.assertTrue(result["isError"])
            self.assertEqual(result["content"][0]["text"], "SERVICE_BUSY")
            self.assertNotIn("structuredContent", result)

    def test_refresh_rotation_and_revoke(self):
        tokens = self.exchange()
        refresh = {"client_id":self.client_id,"grant_type":"refresh_token","refresh_token":tokens["refresh_token"]}
        r = self.c.post("/token", data=refresh)
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.c.post("/token", data=refresh).status_code,400)
        token = r.json()["access_token"]
        self.assertEqual(self.rpc(token).status_code,200)
        self.assertEqual(self.c.post("/revoke",data={"token": token, "client_id":self.client_id}).status_code,200)
        self.assertEqual(self.rpc(token).status_code,401)

    def test_search_visibility_is_separate_from_caller_eligibility(self):
        source = Roster(None)
        rows = [{"unique_profile_id": mid, "name":"Profile "+mid, "profile_url_linkedin":"linkedin.com/in/"+mid}
                for mid in ("a","b","c")]
        rows[1]["visible_to_members"] = False
        contacts = [{"unique_profile_id":"gmg-directory:linkedin:in/"+mid, "name":"Profile "+mid,
                     "profile_url_linkedin":"https://www.linkedin.com/in/"+mid+"/",
                     "_gmg_connection_source":"private donor name", "phone":"555-555-0123",
                     "_gmg_linkedin_work":{"company":"Fixture Ltd", "designation":"Wrong Title"}}
                    for mid in ("a","b","d","e")]
        contacts[-1]["visible_to_members"] = False
        sets = {"snapshot":rows, "contacts":contacts}
        with patch.object(source, "entries", return_value={"1":"a","2":"b"}), \
                patch("gmg_mcp.hosted.observe_manifest",return_value=({"roster_sha256":"roster"}, "etag")), \
                patch("gmg_mcp.hosted.load_snapshot_version",side_effect=lambda _, v: {"users":sets[v]}) as fetch, \
                patch.dict("os.environ", {"GMG_FLEX_NETWORK_PILOT_SHA256":"contacts"}), \
                patch("gmg_mcp.hosted.expertise_entries",return_value=()) as topics:
            directory = source.directory("snapshot","roster")
            self.assertEqual(len(directory.find_member("Profile a")), 1)
            self.assertEqual(directory.find_member("Profile a")[0]["organization"], "Fixture Ltd")
            self.assertEqual(directory.find_member("Profile b"), [])
            self.assertEqual(directory.find_member("Profile e"), [])
            self.assertIsNone(source.current("3", digest("c")))
            self.assertIsNone(source.current("4", digest(contacts[2]["unique_profile_id"])))
            self.assertEqual(directory.find_member("Profile d"), [{
                "name":"Profile d","source":"LinkedIn contact","organization":"Fixture Ltd",
                "role":"","location":"","linkedin":"https://www.linkedin.com/in/d"}])
            self.assertEqual(directory.find_expertise("Fixture Ltd", "Bay Area", 0)[1], 0)
            self.assertEqual(directory.find_expertise("AI", "", 0)[1], 0)
            topics.return_value = ((digest("c"), ("Artificial intelligence and machine learning",)),)
            updated = source.directory("snapshot","roster")
            self.assertEqual(updated.find_expertise("AI", "", 0)[0][0]["name"], "Profile c")
            self.assertEqual(fetch.call_count, 2)
            with patch.dict("os.environ", {"GMG_FLEX_NETWORK_PILOT_SHA256":""}):
                self.assertEqual(source.directory("snapshot","roster").find_member("Profile d"), [])
