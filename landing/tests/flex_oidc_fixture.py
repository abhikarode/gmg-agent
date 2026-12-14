"""Serve the real Flex WSGI routes and a synthetic OAuth provider on separate sites."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlencode

import azure.functions as func
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from joserfc import jwt
from joserfc.jwk import RSAKey
from requests import Response
from requests.exceptions import Timeout
from werkzeug import Request, Response as WsgiResponse
from werkzeug.serving import WSGIRequestHandler, make_server

project = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(project / "infra/azure/flex-auth"), str(project)]
os.environ.update(
    GMG_FLEX_ORIGIN="https://gmg-fixture.azurewebsites.net",
    GMG_FLEX_CLASSIC_ENABLED="0",
    GMG_MCP_ORIGIN="https://fixture-agent.azurewebsites.net",
    GMG_MCP_STORAGE="https://fixture.blob.core.windows.net",
    GMG_FLEX_PROJECTS_ENABLED="1",
    GMG_FLEX_PROJECTS_MEMBER_IDS="fixture-steward,fixture-volunteer",
    GMG_FLEX_PROJECTS_STEWARDS="fixture-steward",
    GMG_FLEX_TOOLS_ENABLED="1",
    GMG_FLEX_PEOPLE_ENABLED="1",
    GMG_INFERENCE_PROVIDER="azure-openai",
    GMG_FLEX_SESSION_SECRET="synthetic-desk-secret",
    GMG_FLEX_BROKER_SECRET="synthetic-broker",
    GMG_FLEX_ROSTER_SECRET="synthetic-roster",
    LINKEDIN_CLIENT_ID="synthetic-client",
    LINKEDIN_CLIENT_SECRET="synthetic-client-secret",
)

import function_app as flex
import member_desk
import projects
from membership import roster_lookup_key
from people_match import MatchResponse, MemberMatch
from relay_fixture import RelayFixture
sys.path.insert(0, str(project / "tests"))
from test_projects import FakeTable

handler = flex.app.get_functions()[0].get_user_function()
linkedin = flex.oauth.linkedin
signing_key = RSAKey.generate_key(auto_kid=True)
member_email = "member@example.test"
steward_email = "steward@example.test"
volunteer_email = "volunteer@example.test"
members = {roster_lookup_key(member_email, flex.roster_secret): "fixture-member",
           roster_lookup_key(steward_email, flex.roster_secret): "fixture-steward",
           roster_lookup_key(volunteer_email, flex.roster_secret): "fixture-volunteer"}
scenario_emails = {"unmatched": "unmatched@example.test",
                   "project-steward": steward_email, "project-volunteer": volunteer_email}
landing = project / "landing"
landing_html = (landing / "index.html").read_text(encoding="utf-8")
landing_assets = {
    "/landing.css": (landing / "landing.css", "text/css"),
    "/landing-flex-desk.js": (landing / "landing.js", "text/javascript"),
    "/garje-marathi-logo.png": (project / "public/garje-marathi-logo.png", "image/png"),
    "/gmg-favicon.jpg": (project / "app/icon.jpg", "image/jpeg"),
}


def provider_response(request, **kwargs):
    if request.url == linkedin.server_metadata["jwks_uri"]:
        payload = {"keys": [signing_key.as_dict()]}
    elif request.url == linkedin.server_metadata["userinfo_endpoint"]:
        code = request.headers.get("Authorization", "").removeprefix("Bearer synthetic-")
        payload = {"sub": scenario_emails.get(code, member_email)}
        if code == "project-volunteer":
            payload["picture"] = "https://media.licdn.com/dms/image/fixture-volunteer"
        elif code == "unsafe-picture":
            payload.update(sub="another-subject", picture="https://media.licdn.com/dms/image/wrong-account")
    else:
        assert request.url == linkedin.access_token_url
        code = parse_qs(request.body)["code"][0]
        if code == "timeout":
            raise Timeout
        email = scenario_emails.get(code, member_email)
        claims = {
            "iss": linkedin.server_metadata["issuer"], "aud": linkedin.client_id,
            "sub": email, "iat": int(time()), "exp": int(time()) + 120,
            "email": email, "email_verified": True,
        }
        if code in {"project-steward", "project-volunteer"}:
            claims["name"] = "Fixture Coordinator" if email == steward_email else "Fixture Volunteer"
        if code in {"approved", "unmatched"}:
            claims.update(name="Maya <QA> & Patil", picture="https://media.licdn-ei.com/dms/image/fixture-picture")
        if code == "azure-cookie-encoding":
            claims.update(sub="fixture-01", name="Maya Susare")
        if code == "unsafe-picture":
            claims.update(name="Fixture No Photo", picture="https://media.licdn.com.example.test/dms/image/unsafe")
        if code == "unavailable-picture":
            claims.update(name="Fixture No Photo", picture="https://media.licdn.com/dms/image/unavailable-photo")
        token = jwt.encode({"alg": "RS256", "kid": signing_key.kid}, claims, signing_key)
        payload = {"access_token": f"synthetic-{code}", "token_type": "Bearer", "id_token": token}
    response = Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(payload).encode()
    return response


@Request.application
def route(request):
    if request.path == "/":
        return WsgiResponse(landing_html.replace("https://gmg-agent-auth-flex-4dbcc4d1.azurewebsites.net", flex.origin),
                            mimetype="text/html")
    if asset := landing_assets.get(request.path):
        file, mimetype = asset
        return WsgiResponse(file.read_bytes(), mimetype=mimetype)
    if request.path == "/oidc/authorize":
        assert request.host.startswith("localhost:")
        assert flex.web.config["SESSION_COOKIE_NAME"] not in request.cookies
        scenario = request.cookies.get("fixture-scenario", "approved")
        state = "wrong-state" if scenario == "expired" else request.args["state"]
        target = request.args["redirect_uri"]
        assert target == f"{flex.origin}/api/callback/linkedin"
        return WsgiResponse(status=302, headers={"Location": f"{target}?{urlencode({'state': state, 'code': scenario})}"})
    azure_request = func.HttpRequest(request.method, request.url, headers=dict(request.headers), body=request.get_data())
    response = handler(azure_request, None)
    result = WsgiResponse(response.get_body(), response.status_code, headers=response.headers.items())
    if request.path == "/api/callback/linkedin" and request.args.get("code") == "stale-cookie":
        result.headers.remove("Set-Cookie")
    if (request.path == flex.desk_complete_route and result.status_code == 303
            and request.cookies.get("fixture-ignore-redirect-cookie") == "1"):
        result.headers.remove("Set-Cookie")
    if request.path == flex.desk_complete_route and request.cookies.get("fixture-azure-cookie-encoding") == "1":
        # Azure Functions reconstructs the worker's cookie through ASP.NET Response.Cookies.Append.
        cookies = result.headers.getlist("Set-Cookie")
        result.headers.remove("Set-Cookie")
        for header in cookies:
            pair, _, flags = header.partition(";")
            name, _, value = pair.partition("=")
            result.headers.add("Set-Cookie", f"{name}={quote(value, safe='')};{flags}")
    return result


class ConsentStore:
    def __init__(self):
        self.rows = {}
        for char in ("c", "w"):
            ticket = char * 43
            self.rows["requests/" + flex.agent_grants.digest(ticket)] = ({
                "name": "Synthetic assistant", "return": "http://127.0.0.1:8111/cb",
                "expires": int(time()) + 300, "aud": os.environ["GMG_MCP_ORIGIN"] + "/mcp",
            }, 1)

    def get(self, name):
        row, version = self.rows.get(name, (None, None))
        return (dict(row) if row else None, version)

    def put(self, name, data, version=None):
        if version != self.get(name)[1]:
            return False
        self.rows[name] = (dict(data), (version or 0) + 1)
        return True


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


def fixture_tls(directory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=10)).sign(key, hashes.SHA256()))
    cert_path, key_path = directory / "fixture.pem", directory / "fixture-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    return str(cert_path), str(key_path)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        server = make_server("127.0.0.1", 0, route, threaded=True,
                             ssl_context=fixture_tls(Path(directory)), request_handler=QuietHandler)
        # Hostnames differ so browsers apply the normal cross-site cookie rules.
        flex.origin = f"https://127.0.0.1:{server.server_port}"
        flex.landing_origin = f"https://localhost:{server.server_port}"
        linkedin.authorize_url = f"https://localhost:{server.server_port}/oidc/authorize"
        print(server.server_port, flush=True)
        with patch("requests.sessions.Session.send", side_effect=provider_response), \
                patch.object(flex, "lookup_member_key", side_effect=lambda key, _: members.get(key)), \
                patch.object(flex.agent_grants, "records", return_value=ConsentStore()), \
                patch.object(flex, "desk_relay_blob", RelayFixture().blob), \
                patch.object(projects, "table_client", return_value=FakeTable()), \
                patch.object(member_desk, "published_version", return_value="browser-fixture"), \
                patch.object(member_desk, "published_snapshot", return_value={"users": [
                    {"name": "Anil Kadlag"},
                    {"name": "Anil Kadlag Patil"},
                    {"name": "Arun Kadlag"},
                    {"name": "Anil Karan"},
                    {"name": "Local Member", "current-city": "Denver", "current-state": "Colorado"},
                    {"name": "Distant Member", "current-city": "London",
                     "work_experiences": [{"company": "University of Edinburgh", "designation": "Colorado advisor"}]},
                    *[{"name": f"Testprefix Person {i:02}", "work_experiences": [{"company": "AWS"}]}
                      for i in range(1, 12)],
                    {"name": "Synthetic Network Contact", "profile_url_linkedin": "https://www.linkedin.com/in/synthetic-contact/",
                     "_gmg_linkedin_work": {"company": "Amazon Web Services", "designation": "Architect"},
                     "_gmg_connection_source": "Private Donor’s connections export"},
                ]}), \
                patch("desk_tools.find_people", side_effect=lambda need, place: (
                    MatchResponse(members=[
                        MemberMatch(name="Example Mentor", evidence="Seed investor", source="GMG website",
                                    expertise=["Finance"], role="Investor", company="Studio"),
                        MemberMatch(name="Example Partner", evidence="Venture fund", source="LinkedIn export",
                                    linkedin="https://www.linkedin.com/in/example-fixture", location="San Jose"),
                    ] if need == "Startup funding" else [], place=place, ranking="directory", model=""), "directory"
                )):
            server.serve_forever()
