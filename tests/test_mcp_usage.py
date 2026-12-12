"""Exercise partner quota and audit through the in-process MCP HTTP endpoint."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from inspect import signature
import json
from threading import Barrier
from time import time
import unittest

TOOL = "gmg_partner_fixture"
FIXTURE = {"fixture_id": "partner-demo"}
START = datetime(2030, 1, 1, 23, 59, 59, tzinfo=timezone.utc)
MIDNIGHT = datetime(2030, 1, 2, tzinfo=timezone.utc)


def client_for(*, options=None):
    from starlette.testclient import TestClient

    from gmg_mcp.authorization import ISSUER, READ_SCOPE, RESOURCE, TokenRecord, create_protected_app

    expiry = int(time()) + 300
    records = {
        name: TokenRecord(ISSUER, RESOURCE, expiry, (READ_SCOPE, *scopes), f"subject-{name}", kind)
        for name, kind, scopes in (
            ("a1", "partner", ("gmg:partner:read", "gmg:member:read")),
            ("a2", "partner", ("gmg:partner:read",)),
            ("b", "partner", ("gmg:partner:read",)),
            ("unmapped", "partner", ("gmg:partner:read",)),
            ("no-scope", "partner", ()),
            ("member", "member", ("gmg:partner:read", "gmg:member:read")),
        )
    }
    tokens = {f"bearer-{name}": record for name, record in records.items()}
    return TestClient(
        create_protected_app(tokens.get, roster={"subject-a1": True, "subject-member": True},
                             **(options or {})),
        base_url="http://127.0.0.1:8766",
    )


class UsageTest(unittest.TestCase):
    # AC-004.1: The CI verifier runs this suite through unittest discovery.
    def rpc(self, client, actor, method, params=None):
        message = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            message["params"] = params
        response = client.post("/mcp", json=message, headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer bearer-{actor}",
            "MCP-Protocol-Version": "2025-11-25",
        })
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertIn("result", payload, payload)
        return payload["result"]

    def names(self, client, actor):
        return [tool["name"] for tool in self.rpc(client, actor, "tools/list")["tools"]]

    def call(self, client, actor, arguments=None, *, tool=TOOL):
        params = {"name": tool}
        if arguments is not None:
            params["arguments"] = arguments
        return self.rpc(client, actor, "tools/call", params)

    def assert_error(self, result, code):
        self.assertIs(result["isError"], True)
        self.assertEqual(result["content"], [{"type": "text", "text": code}])

    def assert_success(self, result):
        self.assertIs(result["isError"], False)
        self.assertEqual(result["structuredContent"], FIXTURE)
        (item,) = result["content"]
        self.assertEqual(item["type"], "text")
        self.assertEqual(json.loads(item["text"]), FIXTURE)

    def configured_client(self):
        from gmg_mcp.authorization import create_protected_app

        if "usage" not in signature(create_protected_app).parameters:
            with client_for() as client:
                self.assertIn(TOOL, self.names(client, "a1"))  # AC-001.1 D2

        from gmg_mcp.usage import PartnerUsage

        self.now = START
        self.clock_reads = []
        self.audit = []

        def clock():
            self.clock_reads.append(self.now)
            return self.now

        self.usage = PartnerUsage(
            {"subject-a1": "tenant-A", "subject-a2": "tenant-A", "subject-b": "tenant-B",
             "subject-no-scope": "tenant-A", "subject-member": "tenant-A"},
            enabled=True, clock=clock, audit_sink=self.audit,
        )
        return client_for(options={"usage": self.usage})

    def test_discovery_and_success(self):
        with self.configured_client() as client:
            for actor in ("a1", "a2", "b"):
                self.assertEqual(self.names(client, actor), [TOOL])  # AC-001.1
            self.assert_success(self.call(client, "a1"))  # AC-001.7

    def test_access_denials(self):
        with self.configured_client() as client:
            for actor, criterion in (
                ("unmapped", "AC-001.3"),
                ("no-scope", "AC-001.4"),
                ("member", "AC-001.5"),
            ):
                with self.subTest(actor=actor, criterion=criterion):
                    self.assertNotIn(TOOL, self.names(client, actor))
                    self.assert_error(self.call(client, actor), "ACCESS_DENIED")
            # AC-001.6
            self.assert_error(self.call(client, "a1", tool="gmg_member_fixture"), "ACCESS_DENIED")
            self.assertEqual(self.audit, [])  # AC-003.5
            self.assertEqual(self.clock_reads, [])

    def test_without_usage(self):
        # AC-001.2
        with client_for() as client:
            self.assertNotIn(TOOL, self.names(client, "a1"))
            self.assert_error(self.call(client, "a1"), "ACCESS_DENIED")

    def assert_audit(self, start, tenant, outcomes):
        records = self.audit[start:]
        self.assertEqual(len(records), len(outcomes))  # AC-003.1
        self.assertCountEqual([record["outcome"] for record in records], outcomes)  # AC-003.3
        for record in records:
            # AC-003.1, AC-003.2, AC-003.6: Compare the entire record, including its values.
            self.assertEqual(record, {
                "tenant_id": tenant,
                "tool": TOOL,
                "timestamp": self.now.isoformat(),
                "outcome": record["outcome"],
            })
        self.assertEqual(self.clock_reads[start:], [self.now] * len(outcomes))

    def test_quota_and_audit(self):
        with self.configured_client() as client:
            for _ in range(3):
                self.assertEqual(self.names(client, "a1"), [TOOL])
            self.assertEqual(self.audit, [])  # AC-003.5
            for index, (arguments, criterion) in enumerate((
                ({"tenant": "spoofed-tenant"}, "AC-002.1"),
                ({"prompt": "private synthetic prompt"}, "AC-002.2"),
            )):
                with self.subTest(criterion=criterion):
                    self.assert_error(self.call(client, "a1", arguments), "INVALID_ARGUMENTS")
                    self.assert_audit(index, "tenant-A", ["INVALID_ARGUMENTS"])

            # AC-002.3
            barrier = Barrier(10, timeout=10)

            def worker(actor):
                barrier.wait()
                return self.call(client, actor, {})

            with ThreadPoolExecutor(max_workers=10) as pool:
                futures = [pool.submit(worker, actor) for actor in ("a1", "a2") * 5]
                results = [future.result(timeout=15) for future in futures]
            self.assertEqual(Counter(result["isError"] for result in results), {False: 2, True: 8})
            for result in results:
                if result["isError"]:
                    self.assert_error(result, "QUOTA_EXCEEDED")
                else:
                    self.assert_success(result)
            self.assert_audit(2, "tenant-A", ["SUCCESS"] * 2 + ["QUOTA_EXCEEDED"] * 8)  # AC-003.4

            # AC-002.4
            start = len(self.audit)
            for _ in range(2):
                self.assert_success(self.call(client, "b"))
            self.assert_error(self.call(client, "b"), "QUOTA_EXCEEDED")
            self.assert_audit(start, "tenant-B", ["SUCCESS", "SUCCESS", "QUOTA_EXCEEDED"])

            # AC-002.5
            start = len(self.audit)
            self.usage.enabled = False
            self.assertNotIn(TOOL, self.names(client, "a1"))
            self.assert_error(self.call(client, "a1"), "TOOL_DISABLED")
            self.assert_error(self.call(client, "a1", {"prompt": "disabled input"}), "TOOL_DISABLED")
            self.assert_error(self.call(client, "unmapped"), "ACCESS_DENIED")
            self.assert_audit(start, "tenant-A", ["TOOL_DISABLED", "TOOL_DISABLED"])

            # AC-002.6
            start = len(self.audit)
            self.usage.enabled = True
            self.assert_error(self.call(client, "a2"), "QUOTA_EXCEEDED")
            self.assert_audit(start, "tenant-A", ["QUOTA_EXCEEDED"])

            # AC-002.7
            start = len(self.audit)
            self.now = MIDNIGHT
            self.assert_success(self.call(client, "a1"))
            self.assert_success(self.call(client, "a2"))
            self.assert_error(self.call(client, "a1"), "QUOTA_EXCEEDED")
            self.assert_audit(start, "tenant-A", ["SUCCESS", "SUCCESS", "QUOTA_EXCEEDED"])
