"""Interactive synthetic MCP checks. Run with python -m examples.mcp_pilot_cli."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import sys
from threading import Thread
import time

HOST = "127.0.0.1"
PROTOCOL = "2025-11-25"
ROOT = Path(__file__).resolve().parents[1]
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"


def headers(actor):
    return {"Authorization": f"Bearer synthetic-{actor}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json", "MCP-Protocol-Version": PROTOCOL}


def serve():
    """The control socket is inherited privately, never bound to an HTTP route."""
    import uvicorn
    from gmg_mcp.authorization import ISSUER, READ_SCOPE, RESOURCE, TokenRecord, create_protected_app
    from gmg_mcp.entitlements import Entitlements, Plan
    from gmg_mcp.introductions import IntroductionRegister
    from gmg_mcp.usage import PARTNER_TOOL_NAME, USAGE_TOOL_NAME, PartnerUsage

    roster = {"entrepreneur": True, "mentor": True}
    records = {}
    for actor in (*roster, "partner"):
        kind = "member" if actor in roster else "partner"
        records[f"synthetic-{actor}"] = TokenRecord(
            ISSUER, RESOURCE, int(time.time()) + 300, (READ_SCOPE, f"gmg:{kind}:read"), actor, kind)
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    register = Entitlements()
    register.grant("partner", "campus")
    register.set_plan("campus", Plan(frozenset({PARTNER_TOOL_NAME, USAGE_TOOL_NAME}),
                                    True, now, now + timedelta(days=1), 1))
    usage = PartnerUsage({"partner": "campus"}, enabled=True, clock=lambda: now,
                         audit_sink=[], entitlements=register)
    app = create_protected_app(records.get, roster=roster, usage=usage,
                               introductions=IntroductionRegister(lambda: now, roster, {"mentor"}))

    def operator(channel):
        while action := channel.recv(1):
            if action == b"D":
                usage.enabled = False
            elif action == b"R":
                records.pop("synthetic-partner", None)
            else:
                break
            channel.sendall(b"Y")

    with socket.socket(fileno=int(sys.argv[1])) as listener, socket.socket(fileno=int(sys.argv[2])) as channel:
        Thread(target=operator, args=(channel,), daemon=True).start()
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical"))
        server.run(sockets=[listener])


def request(port, actor=None, method=None, params=None, *, timeout=3):
    client = HTTPConnection(HOST, port, timeout=timeout)
    try:
        if actor is None:
            client.request("GET", METADATA_PATH)
        else:
            body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if method != "notifications/initialized":
                body["id"] = 1
            client.request("POST", "/mcp", json.dumps(body), headers(actor))
        response = client.getresponse()
        data = response.read()
        return response.status, json.loads(data) if data else {}
    finally:
        client.close()


@contextmanager
def pilot(startup_timeout=10):
    """Start on an inherited ephemeral loopback socket and always reap the child."""
    control, worker = socket.socketpair()
    with socket.socket() as listener, control, worker:
        listener.bind((HOST, 0))
        port = listener.getsockname()[1]
        fds = (listener.fileno(), worker.fileno())
        child = subprocess.Popen(
            [sys.executable, "-c", "from examples.mcp_pilot_cli import serve; serve()", *map(str, fds)],
            cwd=ROOT, pass_fds=fds, env={"PYTHONUNBUFFERED": "1"}, stdin=subprocess.DEVNULL,
        )
        try:
            worker.close()
            listener.close()
            control.settimeout(2)

            def command(action):
                control.sendall({"disable": b"D", "revoke": b"R"}[action])
                if control.recv(1) != b"Y":
                    raise RuntimeError("Operator action failed")

            deadline = time.monotonic() + startup_timeout
            while (remaining := deadline - time.monotonic()) > 0:
                if child.poll() is not None:
                    raise RuntimeError("Pilot failed to start")
                try:
                    status, metadata = request(port, timeout=min(remaining, 0.2))
                    if status == 200 and "resource" in metadata:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(min(remaining, 0.05))
            else:
                raise TimeoutError("Pilot startup deadline reached")
            yield port, command, child
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)


def check(condition, stage):
    if not condition:
        raise RuntimeError(f"Pilot failed at {stage}")


def smoke(path):
    """Use raw JSON-RPC independently of the SDK client exercised in the tests."""
    start = time.monotonic()
    outcomes = []
    with pilot() as (port, command, _):
        def initialize(actor):
            status, response = request(port, actor, "initialize", {
                "protocolVersion": PROTOCOL, "capabilities": {},
                "clientInfo": {"name": "gmg-cli", "version": "1"},
            })
            check(status == 200 and response["result"]["protocolVersion"] == PROTOCOL, "initialize")
            check(request(port, actor, "notifications/initialized")[0] == 202, "initialized")
            status, response = request(port, actor, "tools/list")
            check(status == 200, "discovery")
            return {item["name"] for item in response["result"]["tools"]}

        def call(actor, name, arguments=None, error=None):
            status, response = request(port, actor, "tools/call", {"name": name, "arguments": arguments or {}})
            check(status == 200, "transport")
            result = response["result"]
            check(result["isError"] is (error is not None), "tool result")
            if error:
                check(result["content"] == [{"type": "text", "text": error}], "tool denial")
                return
            return result["structuredContent"]

        if path in {"both", "member"}:
            check("gmg_request_introduction" in initialize("entrepreneur"), "request discovery")
            check("gmg_respond_introduction" in initialize("mentor"), "response discovery")
            call("entrepreneur", "gmg_partner_fixture", error="ACCESS_DENIED")
            pending = call("entrepreneur", "gmg_request_introduction",
                           {"recipient": "mentor", "idempotency_key": "demo"})
            check(pending["status"] == "pending", "consent request")
            accepted = call("mentor", "gmg_respond_introduction",
                            {"request_id": pending["request_id"], "action": "accept"})
            check(accepted["status"] == "accepted", "consent decision")
            outcomes.extend(["member_discovery", "partner_tool_denied", "pending", "accepted"])
        if path in {"both", "partner"}:
            check(initialize("partner") == {"gmg_partner_fixture", "gmg_partner_usage"}, "partner discovery")
            call("partner", "gmg_member_fixture", error="ACCESS_DENIED")
            check(call("partner", "gmg_partner_fixture") == {"fixture_id": "partner-demo"}, "partner call")
            call("partner", "gmg_partner_fixture", error="QUOTA_EXCEEDED")
            check(call("partner", "gmg_partner_usage") == {"used": 1, "limit": 1}, "usage")
            command("disable")
            call("partner", "gmg_partner_fixture", error="TOOL_DISABLED")
            command("revoke")
            check(request(port, "partner", "tools/list")[0] == 401, "revocation")
            outcomes.extend(["partner_discovery", "member_tool_denied", "quota_enforced", "disabled", "revoked"])
    return {"outcomes": outcomes, "elapsed_ms": round(1000 * (time.monotonic() - start))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="run both local checks without prompting")
    args = parser.parse_args(argv)
    path = "both" if args.smoke else input("Test member, partner or both [both]? ").strip() or "both"
    if path not in {"member", "partner", "both"}:
        parser.error("choose member, partner or both")
    print(json.dumps(smoke(path)))


if __name__ == "__main__":
    main()
