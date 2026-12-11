"""Exercise the local MCP authorization contract in process."""

from dataclasses import replace
from importlib import import_module
from time import time
import unittest

from starlette.testclient import TestClient


ORIGIN = "http://127.0.0.1:8766"
RESOURCE = f"{ORIGIN}/mcp"
ISSUER = "https://issuer.example.org/"
READ_SCOPE = "gmg:mcp:read"
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
METADATA_CHALLENGE = f'resource_metadata="{ORIGIN}{METADATA_PATH}"'
BEARER = "synthetic-partner-bearer"
PROTOCOL = "2025-11-25"


def rpc(client, method="initialize", bearer=None):
    headers = {"Accept": "application/json, text/event-stream"}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    message = {"jsonrpc": "2.0", "id": 1, "method": method}
    if method == "initialize":
        message["params"] = {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "authorization-test", "version": "1"},
        }
    else:
        headers["MCP-Protocol-Version"] = PROTOCOL
    return client.post("/mcp", headers=headers, json=message)


class MCPAuthorizationTest(unittest.TestCase):
    def authorization(self):
        # AC-005.1: On the pinned base this assertion runs inside a collected test.
        try:
            return import_module("gmg_mcp.authorization")
        except ModuleNotFoundError as error:
            if error.name != "gmg_mcp.authorization":
                raise
            self.fail("gmg_mcp.authorization is absent")

    def fixture(self):
        authorization = self.authorization()
        now = int(time())
        record = authorization.TokenRecord(
            issuer=ISSUER,
            audience=RESOURCE,
            expires_at=now + 300,
            scopes=(READ_SCOPE,),
            subject="fixture-subject",
            principal_kind="partner",
        )
        records = {BEARER: record}
        client = TestClient(authorization.create_protected_app(records.get), base_url=ORIGIN)
        return client, records, now

    def assert_initialize(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"], "application/json")
        payload = response.json()
        self.assertEqual(payload["id"], 1)
        self.assertEqual(payload["result"]["protocolVersion"], PROTOCOL)
        self.assertIn("serverInfo", payload["result"])

    def assert_bearer_challenge(self, response):
        challenge = response.headers["www-authenticate"]
        self.assertTrue(challenge.startswith("Bearer "))
        self.assertIn(METADATA_CHALLENGE, challenge)
        return challenge

    def assert_bearer_not_disclosed(self, response, bearer):
        # AC-002.4
        if bearer is not None:
            self.assertNotIn(bearer, response.text)
            for _, value in response.headers.multi_items():
                self.assertNotIn(bearer, value)

    def test_anonymous_discovery(self):
        # AC-001.1
        client, _, _ = self.fixture()
        with client:
            response = client.get(METADATA_PATH)
        self.assertEqual(response.status_code, 200, response.text)
        metadata = response.json()
        self.assertEqual(metadata["resource"], RESOURCE)
        self.assertEqual(metadata["authorization_servers"], [ISSUER])
        self.assertIn(READ_SCOPE, metadata["scopes_supported"])

    def test_stateless_initialize_and_empty_tool_list(self):
        client, _, _ = self.fixture()
        with client:
            # AC-001.2
            response = rpc(client, bearer=BEARER)
            self.assert_initialize(response)
            self.assertNotIn("mcp-session-id", response.headers)

            # AC-001.3
            response = rpc(client, "tools/list", BEARER)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["result"]["tools"], [])

    def test_invalid_bearers(self):
        client, records, now = self.fixture()
        valid = records[BEARER]
        records.update({
            "synthetic-wrong-issuer": replace(valid, issuer="https://other.example.org/"),
            "synthetic-no-expiration": replace(valid, expires_at=None),
            "synthetic-expired": replace(valid, expires_at=now - 1),
            "synthetic-wrong-audience": replace(valid, audience=f"{ORIGIN}/other"),
        })
        cases = (
            None, "synthetic-unknown", "synthetic-wrong-issuer",
            "synthetic-no-expiration", "synthetic-expired", "synthetic-wrong-audience",
        )
        with client:
            for bearer in cases:
                with self.subTest(bearer=bearer):
                    response = rpc(client, bearer=bearer)
                    # AC-002.1
                    self.assertEqual(response.status_code, 401, response.text)
                    # AC-002.2
                    self.assert_bearer_challenge(response)
                    self.assert_bearer_not_disclosed(response, bearer)

    def test_insufficient_scope(self):
        # AC-002.3
        client, records, _ = self.fixture()
        records[BEARER] = replace(records[BEARER], scopes=("fixture:other",))
        with client:
            response = rpc(client, bearer=BEARER)
        self.assertEqual(response.status_code, 403, response.text)
        challenge = self.assert_bearer_challenge(response)
        self.assertIn("insufficient_scope", challenge)
        self.assertIn(READ_SCOPE, challenge)
        self.assert_bearer_not_disclosed(response, BEARER)

    def test_revocation_on_same_app(self):
        # AC-003.1
        client, records, _ = self.fixture()
        with client:
            self.assert_initialize(rpc(client, bearer=BEARER))
            del records[BEARER]
            response = rpc(client, bearer=BEARER)
        self.assertEqual(response.status_code, 401, response.text)
        self.assert_bearer_challenge(response)
        self.assert_bearer_not_disclosed(response, BEARER)

    def test_public_app_accepts_anonymous_initialize(self):
        # AC-004.1: The external CI verifier runs this suite via unittest discovery.
        # AC-004.2
        from gmg_mcp.server import app

        with TestClient(app, base_url=ORIGIN) as client:
            self.assert_initialize(rpc(client))
