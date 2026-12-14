"""Member pilot against the real ASGI handlers on loopback with synthetic storage."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import socket
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
import uvicorn

from agent_grants import decide, digest, generation
from examples import mcp_member_agent as agent
from gmg_mcp.hosted import create_app
from gmg_mcp.hosted_auth import COOKIE
from gmg_mcp.member_tools import MemberDirectory
from gmg_mcp.catalog import _success


class Store:
    def __init__(self):
        self.rows = {}

    def get(self, key):
        return deepcopy(self.rows.get(key, (None, None)))

    def put(self, key, value, version=None):
        if self.get(key)[1] != version:
            return False
        self.rows[key] = deepcopy(value), (version or 0) + 1
        return True

    def consume(self, key, version):
        if self.get(key)[1] != version:
            return False
        del self.rows[key]
        return True


class Roster:
    def current(self, key, owner):
        if key == "synthetic-roster-key" and owner == digest("synthetic-member"):
            return {"sha256": "sample", "roster_sha256": "roster"}

    def directory(self, version, roster):
        return MemberDirectory([{"name": "GMG Synthetic Smokecheck", "visible_to_members": True}])


class MemberAgentTest(unittest.TestCase):
    def test_endpoint_validation(self):
        self.assertTrue(agent.origin_for(agent.ENDPOINT).startswith("https://"))
        self.assertEqual(agent.origin_for("http://127.0.0.1:8123/mcp"), "http://127.0.0.1:8123")
        for bad in ("http://example.org/mcp", "https://user@example.org/mcp",
                    "https://example.org/mcp#fragment", "https://example.org/home"):
            with self.assertRaises(agent.CheckFailed):
                agent.origin_for(bad)

    def test_chrome_launch(self):
        with patch.object(agent.subprocess, "Popen") as launch, redirect_stdout(StringIO()) as out:
            agent.launch("https://example.org/authorize?state=sensitive", "Profile 3")
            self.assertNotIn("sensitive", out.getvalue())
            self.assertEqual(launch.call_args.args[0][1], "--profile-directory=Profile 3")
            with self.assertRaises(agent.CheckFailed):
                agent.launch("https://example.org", "../unsafe")

    def exercise(self, desk_revoke):
        consent, tokens = Store(), Store()
        with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool, requests.Session() as browser:
            browser.trust_env = False
            listener.bind(("127.0.0.1", 0))
            origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            app = create_app(origin, "https://desk.example.org", consent, tokens, Roster())
            server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical", log_config=None))
            worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            worker.start()
            deadline = time.monotonic() + 5
            while worker.is_alive() and not server.started and time.monotonic() < deadline:
                time.sleep(.01)

            def simulate_browser(url, profile):
                self.assertTrue(url.startswith(origin + "/authorize?"))
                params = parse_qs(urlsplit(url).query)
                self.assertEqual(params["resource"], [origin + "/mcp"])
                self.assertEqual(params["code_challenge_method"], ["S256"])
                consent_page = browser.get(url, allow_redirects=False, timeout=3)
                self.assertIn(consent_page.status_code, (302, 303))
                ticket = parse_qs(urlsplit(consent_page.headers["location"]).query)["ticket"][0]
                self.assertTrue(decide(consent, ticket, origin, {"rosterKey": "synthetic-roster-key"},
                                       "synthetic-member", True))
                # On loopback HTTP, explicitly supply the otherwise HTTPS-only test cookie.
                finish = browser.get(origin + "/finish", params={"ticket": ticket},
                                     cookies={COOKIE: consent_page.cookies[COOKIE]}, allow_redirects=False, timeout=3)
                self.assertEqual(finish.status_code, 303)
                callback = finish.headers["location"]
                self.assertTrue(callback.startswith(params["redirect_uri"][0] + "?"))

                def complete():
                    forged = browser.get(callback + "&state=invalid", timeout=4, allow_redirects=False)
                    self.assertEqual(forged.status_code, 400)
                    return browser.get(callback, timeout=4, allow_redirects=False).status_code

                self.callback = pool.submit(complete)

            def revoke():
                generation(consent, digest("synthetic-member"), revoke=True)
                return ""

            try:
                self.assertTrue(server.started)
                args = argparse.Namespace(endpoint=origin + "/mcp", runs=2, open_chrome=False,
                                          wait_revoke=desk_revoke)
                with patch.object(agent, "launch", side_effect=simulate_browser), \
                        patch.object(agent, "wait_for_revoke", side_effect=revoke), \
                        patch("gmg_mcp.hosted.catalog_result",
                              return_value=_success({"events": [{"title": "synthetic private title"}],
                                                     "stale": False})) as catalog, \
                        patch.object(agent, "AUTH_TIMEOUT", 5), redirect_stdout(StringIO()) as out:
                    agent.run(args)
                self.assertEqual(self.callback.result(timeout=5), 200)
                catalog.assert_called_once_with("gmg_list_events", {})
                evidence = out.getvalue()
                self.assertNotIn("synthetic", evidence.lower())
                self.assertNotIn("smokecheck", evidence.lower())
                statuses = [json.loads(line) for line in evidence.splitlines()]
                self.assertEqual(statuses[0]["member_matches"], 1)
                self.assertEqual(statuses[0]["events"], 1)
                self.assertEqual(statuses[1]["runs"], 2)
                self.assertEqual(len(statuses[1]["warm_ms"]), 1)
                self.assertEqual(statuses[1]["p95_ms"], max(statuses[1]["first_ms"], *statuses[1]["warm_ms"]))
                if desk_revoke:
                    self.assertEqual(statuses[2], {"status": "desk_revoked", "http_status": 401})
                self.assertEqual(statuses[-1], {"status": "token_revoked", "http_status": 401})
            finally:
                server.should_exit = True
                worker.join(5)
                self.assertFalse(worker.is_alive())

    def test_automatic_cleanup(self):
        self.exercise(False)

    def test_desk_revocation(self):
        self.exercise(True)
