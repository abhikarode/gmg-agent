"""Member-authorized smoke test. No persistent tokens or directory output.

Usage: python -m examples.mcp_member_agent --runs 5
Pass --open-chrome --profile-directory "Profile 2" to launch that Chrome
profile on macOS instead of printing the one-time authorization URL.
"""

import argparse
import asyncio
from base64 import urlsafe_b64encode
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import math
import re
import secrets
import subprocess
import sys
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import requests

ENDPOINT = "https://gmg-mcp-4dbcc4d1.azurewebsites.net/mcp"
SCOPE = "gmg:member:read"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
TIMEOUT = (5, 45)
AUTH_TIMEOUT = 480


class CheckFailed(Exception):
    """Messages are fixed stage names or HTTP status codes, never server text."""


def check(ok, stage):
    if not ok:
        raise CheckFailed(stage)


def origin_for(endpoint):
    url = urlsplit(endpoint)
    check(url.path == "/mcp" and not url.query and not url.fragment
          and re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[::1\])(?::[0-9]+)?", url.netloc)
          and url.hostname and url.port != 0
          and (url.scheme == "https" or
               (url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1"))),
          "invalid_endpoint")
    origin = f"{url.scheme}://{url.netloc}"
    check(endpoint == origin + "/mcp", "invalid_endpoint")
    return origin


def notify(status, **metrics):
    print(json.dumps({"status": status, **metrics}), flush=True)


def launch(url, profile):
    if profile is None:
        print("Open this one-time authorization URL in your browser:", url, flush=True)
        return
    check(re.fullmatch(r"[a-zA-Z0-9 _.-]{1,80}", profile) and profile not in {".", ".."},
          "invalid_chrome_profile")
    subprocess.Popen([CHROME, "--profile-directory=" + profile, url],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    notify("waiting_for_member_consent")


class Callback(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *args):
        pass  # The callback URL contains the authorization code.

    def do_GET(self):
        try:
            url = urlsplit(self.path)
            values = parse_qs(url.query, keep_blank_values=True, max_num_fields=8)
            valid = (self.headers.get("Host") == self.server.authority and
                     not url.scheme and not url.netloc and url.path == "/callback" and
                     values.get("iss") == [self.server.origin] and
                     len(values.get("state", [])) == 1 and
                     secrets.compare_digest(values["state"][0], self.server.state))
        except (ValueError, TypeError):
            valid = False
        if not valid:
            self.send_error(400)
            return
        codes = values.get("code", [])
        code = codes[0] if len(codes) == 1 and "error" not in values else ""
        self.server.code = code if re.fullmatch(r"[A-Za-z0-9_-]{43}", code) else ""
        self.send_response(200 if self.server.code else 403)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        self.end_headers()
        self.wfile.write(b"GMG approval received. Return to the terminal." if self.server.code
                         else b"GMG authorization declined or expired.")


def oauth(session, endpoint, profile):
    origin = origin_for(endpoint)
    with HTTPServer(("127.0.0.1", 0), Callback) as listener:
        listener.authority = "127.0.0.1:" + str(listener.server_port)
        listener.origin, listener.state, listener.code = origin, secrets.token_urlsafe(32), None
        redirect = f"http://{listener.authority}/callback"
        registration = session.post(origin + "/register", json={
            "client_name": "GMG member pilot check", "redirect_uris": [redirect], "scope": SCOPE,
            "token_endpoint_auth_method": "none", "grant_types": ["authorization_code"],
            "response_types": ["code"],
        }, allow_redirects=False, timeout=TIMEOUT)
        check(registration.status_code == 201, f"register_http_{registration.status_code}")
        client = registration.json()
        check(client["token_endpoint_auth_method"] == "none" and client["redirect_uris"] == [redirect]
              and client["scope"] == SCOPE and not client.get("client_secret"), "registration_mismatch")
        verifier = secrets.token_urlsafe(32)
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        base = {"client_id": client["client_id"], "redirect_uri": redirect, "resource": endpoint}
        url = origin + "/authorize?" + urlencode({
            **base, "scope": SCOPE, "response_type": "code", "code_challenge": challenge,
            "code_challenge_method": "S256", "state": listener.state,
        })
        launch(url, profile)
        deadline = monotonic() + AUTH_TIMEOUT
        while listener.code is None:
            listener.timeout = deadline - monotonic()
            check(listener.timeout > 0, "consent_timeout")
            listener.handle_request()
        check(listener.code, "consent_denied")
    exchange = session.post(origin + "/token", data={
        **base, "grant_type": "authorization_code", "code": listener.code, "code_verifier": verifier,
    }, allow_redirects=False, timeout=TIMEOUT)
    check(exchange.status_code == 200, f"token_http_{exchange.status_code}")
    grant = exchange.json()
    check(grant["token_type"].lower() == "bearer" and grant["scope"] == SCOPE
          and not grant.get("refresh_token") and re.fullmatch(r"[A-Za-z0-9_-]{43}", grant["access_token"]),
          "grant_mismatch")
    return client["client_id"], grant["access_token"]


def denied(session, endpoint, token):
    response = session.post(endpoint, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-11-25",
    }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, timeout=TIMEOUT, allow_redirects=False)
    check(response.status_code == 401, f"unexpected_revoke_http_{response.status_code}")


def cleanup(session, endpoint, client_id, token):
    # MCP SDK 2.3.0 requires the nullable client_secret field even for public clients.
    response = session.post(origin_for(endpoint) + "/revoke", data={
        "client_id": client_id, "client_secret": "", "token": token, "token_type_hint": "access_token",
    }, timeout=TIMEOUT, allow_redirects=False)
    check(response.status_code == 200, f"revoke_http_{response.status_code}")
    denied(session, endpoint, token)
    notify("token_revoked", http_status=401)


async def call(session, name, arguments):
    result = await session.call_tool(name, arguments)
    check(not result.is_error and isinstance(result.structured_content, dict), name + "_failed")
    return result.structured_content


async def drain_acknowledgment(response):
    # The SDK closes 202 replies without reading them. Let the pool keep the
    # same connection for the next request. Do not buffer streaming results.
    if response.status_code == 202:
        await response.aread()


async def measure(endpoint, token, runs):
    samples = []
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token},
                                  event_hooks={"response": [drain_acknowledgment]},
                                  trust_env=False, timeout=45) as http:
        for index in range(runs):
            async with asyncio.timeout(180), streamable_http_client(
                endpoint, http_client=http, terminate_on_close=False
            ) as streams, ClientSession(*streams) as session:
                start = monotonic()
                await session.initialize()
                tools = {tool.name for tool in (await session.list_tools()).tools}
                check({"gmg_find_member", "gmg_find_expertise", "gmg_list_events"} <= tools, "tool_discovery")
                member = await call(session, "gmg_find_member", {"name": "GMG Synthetic Smokecheck"})
                samples.append(round((monotonic() - start) * 1000))
                check(isinstance(member.get("members"), list), "member_shape")
                if index == 0:
                    expertise = await call(session, "gmg_find_expertise",
                                           {"need": "Artificial Intelligence", "location": "Bay Area"})
                    events = await call(session, "gmg_list_events", {})
                    check(isinstance(expertise.get("members"), list)
                          and isinstance(events.get("events"), list) and type(events.get("stale")) is bool,
                          "result_shape")
                    notify("tools_ok", tools=len(tools), member_matches=len(member["members"]),
                           expertise_matches=len(expertise["members"]), events=len(events["events"]),
                           events_stale=events["stale"])
    notify("timings", runs=runs, first_ms=samples[0], warm_ms=samples[1:],
           p95_ms=sorted(samples)[math.ceil(len(samples) * 0.95) - 1])


def wait_for_revoke():
    # Do not misattribute an expired token to a Desk revocation.
    from select import select
    print("Revoke agent access in the Community Desk, then press Enter to verify.", flush=True)
    check(bool(select([sys.stdin], [], [], 480)[0]), "waiting_for_revocation_timed_out")
    check(bool(sys.stdin.readline()), "revocation_not_confirmed")


def run(args):
    with requests.Session() as session:
        session.trust_env = False
        client_id, token = oauth(session, args.endpoint, args.profile_directory if args.open_chrome else None)
        try:
            asyncio.run(measure(args.endpoint, token, args.runs))
            if args.wait_revoke:
                wait_for_revoke()
                denied(session, args.endpoint, token)
                notify("desk_revoked", http_status=401)
        finally:
            cleanup(session, args.endpoint, client_id, token)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=ENDPOINT)
    parser.add_argument("--runs", type=int, default=3, help="1-28 runs. The probe spends N + 2 tool calls.")
    parser.add_argument("--wait-revoke", action="store_true")
    parser.add_argument("--open-chrome", action="store_true")
    parser.add_argument("--profile-directory", help="Chrome directory name, e.g. Default or Profile 2")
    args = parser.parse_args(argv)
    if not 1 <= args.runs <= 28:
        parser.error("choose between 1 and 28 runs")
    if args.open_chrome != bool(args.profile_directory):
        parser.error("supply --open-chrome and --profile-directory together")
    # No transport diagnostics. SDK exceptions can include private response text.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        run(args)
    except (Exception, KeyboardInterrupt) as exc:
        while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        notify(str(exc) if isinstance(exc, CheckFailed) else "check_failed", error_type=type(exc).__name__)
        return 1
    finally:
        logging.disable(previous)
    return 0


if __name__ == "__main__":
    sys.exit(main())
