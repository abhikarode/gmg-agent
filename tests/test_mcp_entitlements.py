"""Check live fixture enrollment, quota, denial and revocation on one MCP instance."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from inspect import signature
import json
from time import time
import unittest

from starlette.testclient import TestClient

FIXTURE = "gmg_partner_fixture"
USAGE = "gmg_partner_usage"
BOTH = [FIXTURE, USAGE]
START = datetime(2030, 1, 1, 23, 59, 59, tzinfo=timezone.utc)


class EntitlementsTest(unittest.TestCase):
    def client(self):
        from gmg_mcp.authorization import ISSUER, RESOURCE, READ_SCOPE, TokenRecord, create_protected_app
        from gmg_mcp.usage import PartnerUsage

        self.tokens = {
            who: TokenRecord(ISSUER, RESOURCE, int(time()) + 300, (READ_SCOPE, *scopes), who, kind)
            for who, kind, scopes in (
                ("campus", "partner", ("gmg:partner:read", "gmg:member:read")),
                ("club", "partner", ("gmg:partner:read",)),
                ("unknown", "partner", ("gmg:partner:read",)),
                ("member", "member", ("gmg:member:read", "gmg:partner:read")),
                ("unscoped", "partner", ()),
            )
        }
        self.now, self.audit = START, []
        tenants = {"campus": "A", "club": "B", "member": "A", "unscoped": "A"}

        def make(**options):
            usage = PartnerUsage(tenants, enabled=True, clock=lambda: self.now,
                                 audit_sink=self.audit, **options)
            app = create_protected_app(self.tokens.get, roster={"member": True}, usage=usage)
            return TestClient(app, base_url=RESOURCE.removesuffix("/mcp"))

        if "entitlements" not in signature(PartnerUsage).parameters:
            with make() as client:
                self.assertIn(USAGE, self.discover(client, "campus"))

        from gmg_mcp.entitlements import Entitlements, Plan

        self.register = Entitlements()
        self.plan = Plan(frozenset(BOTH), True, START, START + timedelta(days=2), 3)
        return make(entitlements=self.register)

    def post(self, client, actor, method, params):
        return client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {actor}",
            "MCP-Protocol-Version": "2025-11-25",
        }, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def discover(self, client, actor):
        response = self.post(client, actor, "tools/list", {})
        self.assertEqual(response.status_code, 200)
        return [item["name"] for item in response.json()["result"]["tools"]]

    def call(self, client, actor, tool, args=None, error=None):
        response = self.post(client, actor, "tools/call", {"name": tool, "arguments": args or {}})
        self.assertEqual(response.status_code, 200)
        result = response.json()["result"]
        self.assertIs(result["isError"], error is not None)
        if error:
            self.assertEqual(result["content"], [{"type": "text", "text": error}])
            return
        (item,) = result["content"]
        self.assertEqual(item["type"], "text")
        self.assertEqual(json.loads(item["text"]), result["structuredContent"])
        return result["structuredContent"]

    def assert_denied(self, client, actor):
        self.assertTrue(set(BOTH).isdisjoint(self.discover(client, actor)))
        for tool in BOTH:
            self.call(client, actor, tool, error="ACCESS_DENIED")

    def enroll(self):
        self.register.set_plan("A", self.plan)
        self.register.grant("campus", "A")

    def test_enrollment_quota_and_midnight(self):
        with self.client() as client:
            self.assert_denied(client, "campus")
            self.enroll()
            self.assertEqual(self.discover(client, "campus"), BOTH)
            self.assertEqual(self.call(client, "campus", FIXTURE), {"fixture_id": "partner-demo"})
            for _ in range(2):
                usage = self.call(client, "campus", USAGE)
                self.assertEqual(usage, {"used": 1, "limit": 3})
                self.assertTrue(all(type(v) is int for v in usage.values()))
            self.assertEqual(len(self.audit), 1)
            self.call(client, "campus", FIXTURE)
            self.call(client, "campus", FIXTURE)
            self.call(client, "campus", FIXTURE, error="QUOTA_EXCEEDED")
            self.assertEqual(self.call(client, "campus", USAGE), {"used": 3, "limit": 3})
            self.now += timedelta(seconds=1)
            self.assertEqual(self.call(client, "campus", USAGE), {"used": 0, "limit": 3})
            self.assertEqual([e["outcome"] for e in self.audit], ["SUCCESS"] * 3 + ["QUOTA_EXCEEDED"])

    def test_scope_tenant_and_plan_changes(self):
        with self.client() as client:
            self.enroll()
            self.call(client, "campus", FIXTURE)
            self.register.set_plan("B", replace(self.plan, daily_limit=1))
            self.register.grant("club", "A")
            self.assert_denied(client, "club")
            self.register.grant("club", "B")
            self.assertEqual(self.call(client, "club", USAGE), {"used": 0, "limit": 1})
            for tool in BOTH:
                self.call(client, "club", tool, {"tenant": "A"}, "INVALID_ARGUMENTS")
            self.assertEqual(self.call(client, "club", USAGE), {"used": 0, "limit": 1})
            self.assertEqual(self.call(client, "campus", USAGE), {"used": 1, "limit": 3})
            self.call(client, "club", FIXTURE)
            self.call(client, "club", FIXTURE, error="QUOTA_EXCEEDED")
            self.register.set_plan("A", replace(self.plan, tools=frozenset({USAGE})))
            self.assertEqual(self.discover(client, "campus"), [USAGE])
            self.call(client, "campus", FIXTURE, error="ACCESS_DENIED")
            self.assertEqual(self.call(client, "campus", USAGE), {"used": 1, "limit": 3})
            self.register.set_plan("A", replace(self.plan, tools=frozenset({FIXTURE})))
            self.assertEqual(self.discover(client, "campus"), [FIXTURE])
            self.call(client, "campus", USAGE, error="ACCESS_DENIED")

    def test_grant_and_credential_revocation(self):
        with self.client() as client:
            self.enroll()
            for actor in ("unknown", "member", "unscoped"):
                self.register.grant(actor, "A")
                self.assert_denied(client, actor)
            self.assertEqual(self.call(client, "member", "gmg_member_fixture")["visibility"], "members")
            self.now = self.plan.start - timedelta(seconds=1)
            self.assert_denied(client, "campus")
            self.now = self.plan.end
            self.assert_denied(client, "campus")
            self.now = START
            self.register.set_plan("A", replace(self.plan, billing_active=False))
            self.assert_denied(client, "campus")
            self.register.set_plan("A", self.plan)
            self.assertEqual(self.discover(client, "campus"), BOTH)
            self.register.revoke("campus")
            self.assert_denied(client, "campus")
            del self.tokens["campus"]
            self.assertEqual(self.post(client, "campus", "tools/list", {}).status_code, 401)
            self.assertEqual(self.audit, [])

    def test_invalid_plans(self):
        with self.client():
            for limit in (0, -1, True, 1.1):
                with self.assertRaises(ValueError):
                    replace(self.plan, daily_limit=limit)
            with self.assertRaises(ValueError):
                replace(self.plan, end=START)
