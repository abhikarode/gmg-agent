"""Exercise the MCP wire contract against a real loopback ASGI process."""

from contextlib import contextmanager
from http.client import HTTPConnection
from importlib.metadata import version
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
PROTOCOL = "2025-11-25"
TOOL_NAME = "gmg_fixture_lookup"
CHILD_ENV = {"PYTHONUNBUFFERED": "1"}
COMMUNITY = {
    "schema_version": 1,
    "id": "community-demo",
    "title": "Fixture workshop",
    "summary": "Synthetic GMG workshop record.",
    "source_url": "https://example.org/gmg-mcp/fixtures/community-demo",
    "as_of": "2026-01-15T00:00:00Z",
}
SERVER_CODE = """
import socket
import sys
import uvicorn

with socket.socket(fileno=int(sys.argv[1])) as listener:
    config = uvicorn.Config("gmg_mcp.server:app", lifespan="on")
    uvicorn.Server(config).run(sockets=[listener])
"""


def request(port, method, path, message=None, protocol=None, timeout=2):
    headers = {}
    body = None
    if message is not None:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        body = json.dumps(message)
    if protocol is not None:
        headers["MCP-Protocol-Version"] = protocol

    connection = HTTPConnection(HOST, port, timeout=timeout)
    try:
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        return response.status, dict(response.headers.items()), response.read()
    finally:
        connection.close()


@contextmanager
def start_child(code=SERVER_CODE):
    # Hand off the bound socket so another process cannot claim the ephemeral port.
    with socket.socket() as listener:
        listener.bind((HOST, 0))
        port = listener.getsockname()[1]
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(listener.fileno())],
            cwd=ROOT,
            env=CHILD_ENV,
            pass_fds=(listener.fileno(),),
        )
        try:
            yield child, port
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)


def wait_for_health(child, port, startup_timeout=10):
    deadline = time.monotonic() + startup_timeout
    while (remaining := deadline - time.monotonic()) > 0:
        if child.poll() is not None:
            raise AssertionError(f"MCP server exited during startup with code {child.returncode}")
        try:
            status, _, body = request(port, "GET", "/healthz", timeout=min(0.2, remaining))
            if status == 200:
                health = json.loads(body)
                if health == {"status": "ok"}:
                    return status, health
        except (OSError, ValueError):
            pass
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    raise AssertionError("MCP server did not become healthy before the startup deadline")


class MCPContractTest(unittest.TestCase):
    def post(self, port, method, params=None, request_id=None, protocol=PROTOCOL):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        status, headers, body = request(port, "POST", "/mcp", message, protocol)
        # AC-001.5: Every response is checked, and request() sets no session header.
        self.assertNotIn("mcp-session-id", {key.lower() for key in headers})
        # AC-004.8: The oversized summary must never appear on the wire.
        self.assertNotIn(b"x" * 1500, body)
        if request_id is None:
            self.assertEqual((status, body), (202, b""))
            return None
        self.assertEqual(status, 200, body)
        self.assertTrue(headers["content-type"].startswith("application/json"))
        response = json.loads(body)
        self.assertEqual(response["id"], request_id)
        self.assertEqual(response["jsonrpc"], "2.0")
        return response

    def call(self, port, arguments, request_id, name=TOOL_NAME):
        return self.post(port, "tools/call", {"name": name, "arguments": arguments}, request_id)

    def test_wire_contract(self):
        # AC-005.1 and AC-005.2: Both external verifiers discover and run this
        # test via the existing manifest. Run them externally to avoid recursion.
        with start_child() as (child, port):
            # AC-001.1, AC-004.1: First request, on the same socket as all MCP posts.
            self.assertEqual(CHILD_ENV, {"PYTHONUNBUFFERED": "1"})
            self.assertEqual(wait_for_health(child, port), (200, {"status": "ok"}))

            # AC-001.3, AC-004.3
            initialized = self.post(port, "initialize", {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "contract-test", "version": "1.0.0"},
            }, request_id=1, protocol=None)["result"]
            self.assertEqual(initialized["protocolVersion"], PROTOCOL)
            self.assertEqual(initialized["serverInfo"], {"name": "gmg-mcp", "version": "1.0.0"})
            self.assertIs(initialized["capabilities"]["tools"]["listChanged"], False)
            # AC-001.4
            self.post(port, "notifications/initialized")

            # AC-002.1, AC-004.4
            listed = self.post(port, "tools/list", request_id=2)["result"]
            self.assertNotIn("nextCursor", listed)
            self.assertEqual([tool["name"] for tool in listed["tools"]], [TOOL_NAME])
            tool = listed["tools"][0]

            # AC-002.2
            self.assertEqual(tool["inputSchema"], {
                "type": "object",
                "properties": {
                    "fixture_id": {"type": "string", "enum": ["community-demo", "oversized-demo"]},
                },
                "required": ["fixture_id"],
                "additionalProperties": False,
            })
            # AC-002.3, AC-004.4
            output = tool["outputSchema"]
            self.assertEqual(output["type"], "object")
            self.assertCountEqual(output["required"], COMMUNITY)
            self.assertEqual(output["properties"], {
                **{key: {"type": "string"} for key in COMMUNITY if key != "schema_version"},
                "schema_version": {"type": "integer", "const": 1},
            })

            # AC-002.4, AC-002.5, AC-004.5
            arguments = {"fixture_id": "community-demo"}
            result = self.call(port, arguments, 3)["result"]
            self.assertIs(result["isError"], False)
            self.assertEqual(result["structuredContent"], COMMUNITY)
            content, = result["content"]
            self.assertEqual(content["type"], "text")
            self.assertEqual(json.loads(content["text"]), COMMUNITY)
            # AC-002.6
            self.assertEqual(self.call(port, arguments, 3)["result"], result)

            # AC-003.1, AC-004.6, AC-006.1
            self.assertEqual(self.call(port, {}, 4, name="unknown_tool"), {
                "jsonrpc": "2.0",
                "id": 4,
                "error": {"code": -32602, "message": "Unknown tool"},
            })

            # AC-003.2, AC-004.7
            invalid = ({}, {"fixture_id": 123}, {"fixture_id": "missing-demo"},
                       {"fixture_id": "community-demo", "extra": True})
            for request_id, arguments in enumerate(invalid, 5):
                with self.subTest(arguments=arguments):
                    self.assertEqual(self.call(port, arguments, request_id), {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": "INVALID_ARGUMENTS"}],
                        },
                    })

            # AC-003.4, AC-004.8: Exact envelope also excludes partial fixture data.
            self.assertEqual(self.call(port, {"fixture_id": "oversized-demo"}, 9), {
                "jsonrpc": "2.0",
                "id": 9,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "RESULT_TOO_LARGE"}],
                },
            })

        # AC-001.2: Normal completion reaps the real server.
        self.assertIsNotNone(child.poll())

    def test_child_cleanup_on_startup_timeout(self):
        # AC-001.2, AC-004.2: A live child that never serves health is reaped.
        with self.assertRaisesRegex(AssertionError, "before the startup deadline"):
            with start_child("import time; time.sleep(60)") as (child, port):
                wait_for_health(child, port, startup_timeout=0.25)
        self.assertIsNotNone(child.poll())

    def test_child_cleanup_on_assertion_failure(self):
        # AC-001.2: The real server is also reaped when a test assertion fails.
        with self.assertRaisesRegex(AssertionError, "contract assertion"):
            with start_child() as (child, port):
                wait_for_health(child, port)
                self.fail("contract assertion")
        self.assertIsNotNone(child.poll())

    def test_oversized_fixture(self):
        # AC-003.3
        from gmg_mcp.server import OVERSIZED_DEMO

        self.assertEqual(OVERSIZED_DEMO["id"], "oversized-demo")
        self.assertTrue(OVERSIZED_DEMO["source_url"].endswith("/oversized-demo"))
        self.assertEqual(OVERSIZED_DEMO["summary"], "x" * 1500)
        payload = json.dumps(OVERSIZED_DEMO, ensure_ascii=False, separators=(",", ":"))
        self.assertGreater(len(payload.encode("utf-8")), 1024)

    def test_dependency_wiring(self):
        # AC-001.6
        self.assertIn("mcp==2.3.0", (ROOT / "requirements-mcp.txt").read_text().splitlines())
        imports = (ROOT / "requirements-import.txt").read_text().splitlines()
        self.assertIn("openpyxl>=3.1.5,<4", imports)
        self.assertIn("-r requirements-mcp.txt", imports)
        workflow = (ROOT / ".github/workflows/codex-verification.yml").read_text()
        self.assertRegex(workflow, re.compile(
            r"^\s*run:.*\bpip install\b[^\n]*\s-r requirements-import\.txt(?:\s|$)", re.M
        ))

    def test_installed_mcp_version(self):
        # AC-001.7
        self.assertEqual(version("mcp"), "2.3.0")
