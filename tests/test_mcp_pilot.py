"""Independent JSON-RPC and MCP SDK clients against real local pilot processes."""

import asyncio
from contextlib import asynccontextmanager, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class PilotTest(unittest.TestCase):
    def cli(self):
        self.assertTrue((ROOT / "examples/mcp_pilot_cli.py").is_file(), "missing pilot CLI")
        from examples import mcp_pilot_cli
        return mcp_pilot_cli

    def test_cli_evidence(self):
        cli = self.cli()
        output = StringIO()
        with redirect_stdout(output):
            cli.main(["--smoke"])
        report = json.loads(output.getvalue())
        self.assertEqual(set(report), {"elapsed_ms", "outcomes"})
        self.assertGreater(report["elapsed_ms"], 0)
        self.assertEqual(report["outcomes"], [
            "member_discovery", "partner_tool_denied", "pending", "accepted",
            "partner_discovery", "member_tool_denied", "quota_enforced", "disabled", "revoked",
        ])

    def test_independent_sdk(self):
        cli = self.cli()
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        @asynccontextmanager
        async def connect(actor):
            async with httpx2.AsyncClient(headers=cli.headers(actor), trust_env=False, timeout=4) as http:
                async with streamable_http_client(url, http_client=http, terminate_on_close=False) as streams:
                    async with ClientSession(*streams) as client:
                        init = await client.initialize()
                        self.assertEqual(init.server_info.name, "gmg-mcp-protected")
                        tools = {tool.name for tool in (await client.list_tools()).tools}
                        yield client, tools

        async def exercise():
            async with connect("entrepreneur") as (member, tools):
                self.assertIn("gmg_request_introduction", tools)
                self.assertNotIn("gmg_partner_fixture", tools)
                denied = await member.call_tool("gmg_partner_fixture")
                self.assertTrue(denied.is_error)
                self.assertEqual(denied.content[0].text, "ACCESS_DENIED")
                pending = await member.call_tool("gmg_request_introduction",
                                                 {"recipient": "mentor", "idempotency_key": "demo"})
                self.assertEqual(pending.structured_content["status"], "pending")
            async with connect("mentor") as (mentor, tools):
                self.assertIn("gmg_respond_introduction", tools)
                accepted = await mentor.call_tool("gmg_respond_introduction", {
                    "request_id": pending.structured_content["request_id"], "action": "accept"})
                self.assertEqual(accepted.structured_content["status"], "accepted")
            async with connect("partner") as (partner, tools):
                self.assertEqual(tools, {"gmg_partner_fixture", "gmg_partner_usage"})
                denied = await partner.call_tool("gmg_member_fixture")
                self.assertTrue(denied.is_error)
                self.assertEqual(denied.content[0].text, "ACCESS_DENIED")
                ok = await partner.call_tool("gmg_partner_fixture")
                self.assertEqual(ok.structured_content, {"fixture_id": "partner-demo"})
                limited = await partner.call_tool("gmg_partner_fixture")
                self.assertTrue(limited.is_error)
                self.assertEqual(limited.content[0].text, "QUOTA_EXCEEDED")
                command("disable")
                self.assertEqual([t.name for t in (await partner.list_tools()).tools], ["gmg_partner_usage"])
                command("revoke")
                self.assertEqual(cli.request(port, "partner", "tools/list")[0], 401)

        with cli.pilot() as (port, command, child):
            url = f"http://127.0.0.1:{port}/mcp"
            asyncio.run(asyncio.wait_for(exercise(), 12))
        self.assertIsNotNone(child.poll())

    def test_cleanup_on_failure(self):
        cli = self.cli()
        processes = []
        popen = subprocess.Popen

        def track(*args, **kwargs):
            processes.append(popen(*args, **kwargs))
            return processes[-1]

        with patch.object(subprocess, "Popen", side_effect=track):
            with self.assertRaises(TimeoutError), cli.pilot(startup_timeout=0):
                self.fail("Expected a startup timeout")
            with self.assertRaisesRegex(AssertionError, "simulated"), cli.pilot():
                raise AssertionError("simulated smoke failure")
        self.assertEqual(len(processes), 2)
        self.assertTrue(all(p.poll() is not None for p in processes))
