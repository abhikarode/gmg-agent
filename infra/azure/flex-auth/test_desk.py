import hashlib
import json
import os
import re
import unittest
from base64 import b64encode
from http.cookies import SimpleCookie
from time import time
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import azure.functions as func
from joserfc import jwt
from joserfc.jwk import RSAKey
from requests import Response
from requests.exceptions import Timeout

ORIGIN = "https://gmg-flex-fixture.azurewebsites.net"
DESK_ORIGIN = "https://gmg-fixture.azurecontainerapps.io"
EMAIL = "member@example.test"
ENVIRONMENT = {
    "GMG_FLEX_ORIGIN": ORIGIN,
    "GMG_DESK_ORIGIN": DESK_ORIGIN,
    "GMG_FLEX_BROKER_SECRET": "fixture-broker",
    "GMG_FLEX_ROSTER_SECRET": "fixture-roster",
    "GMG_FLEX_SESSION_SECRET": "fixture-session",
    "LINKEDIN_CLIENT_ID": "fixture-client",
    "LINKEDIN_CLIENT_SECRET": "fixture-client-secret",
}
with patch.dict(os.environ, ENVIRONMENT):
    import function_app as flex
    import member_desk
from hosted_inference import MODEL_LABEL
from membership import roster_lookup_key
from relay_fixture import RelayFixture

KEY = roster_lookup_key(EMAIL, ENVIRONMENT["GMG_FLEX_ROSTER_SECRET"])


class FlexDeskTest(unittest.TestCase):
    def setUp(self):
        self.client = flex.web.test_client()
        relay_patch = patch.object(flex, "desk_relay_blob", RelayFixture().blob)
        relay_patch.start()
        self.addCleanup(relay_patch.stop)

    def get(self, path):
        return self.client.get(path, base_url=ORIGIN)

    def post(self, path, data=None, origin=ORIGIN):
        return self.client.post(path, data=data, base_url=ORIGIN, headers={"Origin": origin})

    def callback(self, mode=True, member="fixture-member", verified=True, complete=True):
        with self.client.session_transaction(base_url=ORIGIN) as auth:
            auth.update(starting=True, desk=mode)
        claims = {"sub": "fixture-sub", "name": "Fixture Name", "email": EMAIL, "email_verified": verified}
        with patch.object(flex.oauth.linkedin, "authorize_access_token", return_value={}), \
                patch.object(flex.oauth.linkedin, "parse_id_token", return_value=claims), \
                patch.object(flex, "lookup_member_key", return_value=member) as roster:
            response = self.get("/api/callback/linkedin")
            if verified and (mode or not flex.classic_enabled):
                roster.assert_called_once_with(KEY, ENVIRONMENT["GMG_FLEX_ROSTER_SECRET"])
            else:
                roster.assert_not_called()
            if complete and response.status_code == 200 and b'/api/desk/complete' in response.data:
                self.assertEqual(self.finish(response).status_code, 200)
        return response

    def finish(self, response, origin=ORIGIN):
        code = re.search(rb'name="code" value="([A-Za-z0-9_-]+)"', response.data)[1].decode()
        return self.post("/api/desk/complete", {"code": code}, origin=origin)

    def test_desk_accepts_azure_encoded_padding_in_legacy_cookies(self):
        # The base64 padding varies with the length of the encrypted identity.
        for name_length, expected_padding in ((0, 1), (20, 0), (42, 2)):
            identity = {"sub": "fixture-sub", "name": "a" * name_length, "rosterKey": KEY}
            padded = flex.cipher.encrypt(json.dumps(identity).encode()).decode()
            self.assertEqual(len(padded) - len(padded.rstrip("=")), expected_padding)
            for cookie in (padded, quote(padded, safe=""), padded.rstrip("=")):
                with self.subTest(padding=expected_padding, escaped="%" in cookie), \
                        patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                        patch.object(flex, "find_members", return_value=[]):
                    self.client.set_cookie(member_desk.DESK_COOKIE, cookie, domain=urlsplit(ORIGIN).hostname)
                    self.assertEqual(self.get(flex.linkedin_desk_route).status_code, 200)

    def test_cookie_transport_preserves_expiry_and_signature_validation(self):
        identity = json.dumps({"sub": "fixture-sub", "name": "", "rosterKey": KEY}).encode()
        expired = flex.cipher.encrypt_at_time(identity, int(time()) - member_desk.DESK_SESSION_AGE - 1).decode()
        valid = flex.cipher.encrypt(identity).decode()
        index = 20
        tampered = valid[:index] + ("B" if valid[index] == "A" else "A") + valid[index + 1:]
        for token in (expired, tampered, valid + "=", valid[:index] + "%26" + valid[index:]):
            with self.subTest(token_length=len(token)), patch.object(flex, "lookup_member_key") as roster:
                self.client.set_cookie(member_desk.DESK_COOKIE, quote(token, safe="%"), domain=urlsplit(ORIGIN).hostname)
                self.assertEqual(self.get(flex.linkedin_desk_route).status_code, 401)
                roster.assert_not_called()

    def test_authenticated_search_and_logout(self):
        self.assertEqual(self.get("/api/desk").status_code, 401)
        self.assertEqual(self.get("/api/callback/linkedin").status_code, 401)
        with patch.object(flex, "relay_blob") as relay:
            response = self.callback(complete=False)
            relay.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'action="/api/desk/complete"', response.data)
        self.assertNotIn("Set-Cookie", response.headers)
        with patch.object(flex, "lookup_member_key", return_value="fixture-member"):
            self.assertEqual(self.finish(response, origin="https://elsewhere.example").status_code, 403)
            joined = self.finish(response)
            self.assertEqual(joined.status_code, 200)
            self.assertIsNone(joined.location)
            self.assertIn(f'href="{flex.linkedin_desk_route}"'.encode(), joined.data)
            delivery_script = re.search(b"<script>(.*?)</script>", joined.data, re.S)[1]
            delivery_hash = b64encode(hashlib.sha256(delivery_script).digest()).decode()
            self.assertIn("sha256-" + delivery_hash, joined.headers["Content-Security-Policy"])
            self.assertEqual(self.finish(response).status_code, 401)
        cookie, = joined.headers.getlist("Set-Cookie")
        self.assertTrue(cookie.startswith(member_desk.DESK_COOKIE + "="))
        self.assertTrue(all(flag in cookie for flag in ("Secure", "HttpOnly", "SameSite=Lax")))
        self.assertNotIn("fixture-sub", cookie)
        with patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(flex, "find_members", return_value=[{"name": "Kavya Deshmukh"}]) as search:
            landing = self.get(flex.linkedin_desk_route)
            self.assertEqual(landing.status_code, 200)
            self.assertIn(b"Find member", landing.data)
            self.assertEqual(landing.headers["Cache-Control"], "no-store")
            style = re.search(b"<style>(.*?)</style>", landing.data, re.S)[1]
            self.assertIn("sha256-" + b64encode(hashlib.sha256(style).digest()).decode(), landing.headers["Content-Security-Policy"])
            self.assertEqual(self.post("/api/desk", {"name": "a"}, "https://external.example").status_code, 403)
            result = self.post("/api/desk", {"name": "Kavya Deshmukh"})
            self.assertIn(b"Kavya Deshmukh", result.data)
            search.assert_called_with("Kavya Deshmukh")
            self.assertEqual(self.post("/api/desk/logout", origin="https://external.example").status_code, 403)
            self.assertEqual(self.get("/api/desk/signed-out").location, "/api/desk")
            with self.client.session_transaction(base_url=ORIGIN) as auth:
                auth["starting"] = True
            logout = self.post("/api/desk/logout")
            self.assertEqual((logout.status_code, logout.location), (303, "/api/desk/signed-out"))
            self.assertEqual(logout.headers["Cache-Control"], "no-store")
            with self.client.session_transaction(base_url=ORIGIN) as auth:
                self.assertFalse(auth)
            signed_out = self.get(logout.location)
            self.assertEqual(signed_out.status_code, 200)
            self.assertIn("You’re signed out".encode(), signed_out.data)
            self.assertIn(b"Continue with LinkedIn", signed_out.data)
            self.assertEqual(self.get("/api/desk").status_code, 401)

    def test_membership_is_rechecked_and_no_results_leak(self):
        with patch.object(flex, "find_members") as search:
            self.assertEqual(self.callback(member=None).status_code, 403)
            self.assertEqual(self.get("/api/desk").status_code, 401)
            self.assertEqual(self.callback().status_code, 200)
            with patch.object(flex, "lookup_member_key", return_value=None):
                self.assertEqual(self.get("/api/desk").status_code, 403)
                self.assertEqual(self.post("/api/desk/full").status_code, 403)
            search.assert_not_called()

    def test_projects_fail_closed_before_storage_is_opened(self):
        path = "/api/desk/projects"
        with patch.dict(os.environ, {"GMG_FLEX_PROJECTS_ENABLED": "0"}):
            self.assertEqual(self.get(path).status_code, 404)
        with patch.dict(os.environ, {"GMG_FLEX_PROJECTS_ENABLED": "1", "GMG_FLEX_PROJECTS_STEWARDS": "other-member",
                                    "GMG_FLEX_PROJECTS_MEMBER_IDS": "fixture-member"}), \
                patch("projects.table_client") as storage:
            self.assertEqual(self.get(path).status_code, 401)
            self.assertEqual(self.post(path, {"action": "create"}, "https://external.example").status_code, 403)
            self.callback()
            with patch.object(flex, "lookup_member_key", return_value=None):
                self.assertEqual(self.get(path).status_code, 403)
            with patch.object(flex, "lookup_member_key", return_value="fixture-member"):
                self.assertEqual(self.post(path, {"action": "create"}).status_code, 403)
            storage.assert_not_called()

    def test_projects_allowlist_excludes_outsiders_before_storage(self):
        board = "/api/desk/projects"
        detail = f"{board}/{'f' * 32}"
        setting = "GMG_FLEX_PROJECTS_MEMBER_IDS"
        self.assertEqual(self.callback().status_code, 200)
        with patch.dict(os.environ, {"GMG_FLEX_PROJECTS_ENABLED": "1", "GMG_FLEX_PROJECTS_STEWARDS": "fixture-member",
                                    "GMG_FLEX_TOOLS_ENABLED": "1", "GMG_FLEX_PEOPLE_ENABLED": "1"}), \
                patch.object(flex, "lookup_member_key", return_value="fixture-member") as roster, \
                patch.object(flex, "find_members", return_value=[]), patch("projects.table_client") as storage:
            for member_ids in (None, "", "fixture-member-extra, another-member"):
                with self.subTest(member_ids=member_ids):
                    if member_ids is None:
                        os.environ.pop(setting, None)
                    else:
                        os.environ[setting] = member_ids
                    for path in ("/api/desk", "/api/desk?view=name", "/api/desk/ask"):
                        roster.reset_mock()
                        page = self.get(path)
                        self.assertEqual(page.status_code, 200)
                        self.assertNotIn(f'href="{board}"'.encode(), page.data)
                        roster.assert_called_once_with(KEY, ENVIRONMENT["GMG_FLEX_ROSTER_SECRET"])
                    for path, action in ((board, "create"), (detail, "apply")):
                        self.assertEqual(self.get(path).status_code, 404)
                        self.assertEqual(self.post(path, {"action": action}).status_code, 404)
            storage.assert_not_called()

    def test_post_linkedin_401_reports_missing_or_unreadable_session(self):
        url = "/api/desk?from=linkedin"
        missing = self.get(url)
        self.assertEqual(missing.status_code, 401)
        self.assertIn(b"GMG-S1", missing.data)
        domain = urlsplit(ORIGIN).hostname
        self.client.set_cookie(member_desk.DESK_COOKIE, "fixture-invalid-cookie", domain=domain)
        invalid = self.get(url)
        self.assertEqual(invalid.status_code, 401)
        self.assertIn(b"GMG-S2", invalid.data)
        self.assertNotIn(b"fixture-invalid-cookie", invalid.data)

    def test_handoff_binds_to_browser_and_preserves_existing_sessions(self):
        response = self.callback(complete=False)
        correct_browser = self.client
        self.client = flex.web.test_client()
        with self.client.session_transaction(base_url=ORIGIN) as auth:
            auth.update(starting=True, unrelated=True)
        self.assertEqual(self.finish(response).status_code, 401)
        self.client = correct_browser
        with patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(flex, "find_members", return_value=[]):
            old_cookie = flex.cipher.encrypt(json.dumps({"sub": "fixture", "rosterKey": KEY}).encode()).decode()
            domain = urlsplit(ORIGIN).hostname
            self.client.set_cookie(member_desk.PREVIOUS_DESK_COOKIE, old_cookie, domain=domain)
            self.assertEqual(self.get("/api/desk").status_code, 200)
            self.assertEqual(self.get("/api/desk?from=linkedin").status_code, 200)
            self.assertEqual(self.get("/api/desk?from=linkedin&session=v2").status_code, 401)
            self.assertEqual(self.finish(response).status_code, 200)
            self.assertEqual(self.get("/api/desk?from=linkedin&session=v2").status_code, 200)
            self.post("/api/desk/logout")
            self.assertEqual(self.get("/api/desk").status_code, 401)

    def test_expired_handoff_cannot_issue_a_session(self):
        response = self.callback(complete=False)
        with patch.object(flex, "time", return_value=time() + flex.relay_lifetime + 1):
            self.assertEqual(self.finish(response).status_code, 401)
        self.assertEqual(self.get("/api/desk").status_code, 401)

    def test_linkedin_denial_identifies_which_email_check_failed(self):
        unmatched = self.callback(member=None)
        self.assertEqual(unmatched.status_code, 403)
        self.assertIn(EMAIL.encode(), unmatched.data)
        self.assertIn(b"Try LinkedIn sign-in again", unmatched.data)
        self.assertEqual(unmatched.headers["Cache-Control"], "no-store")
        unverified = self.callback(verified=False)
        self.assertEqual(unverified.status_code, 403)
        self.assertIn(b"GMG requires a verified LinkedIn email", unverified.data)
        self.assertNotIn(EMAIL.encode(), unverified.data)
        self.assertEqual(self.get("/api/desk").status_code, 401)

    def test_userinfo_email_requires_matching_subject_and_verification(self):
        claims = {"sub": "fixture-sub"}
        token = {"access_token": "fixture-token"}
        for subject, verified, expected in (
            ("fixture-sub", True, EMAIL),
            ("another-sub", True, None),
            ("fixture-sub", False, None),
        ):
            with self.subTest(subject=subject, verified=verified):
                with patch.object(flex.oauth.linkedin, "userinfo", return_value={
                    "sub": subject, "email": EMAIL, "email_verified": verified,
                }):
                    self.assertEqual(flex.verified_profile(claims, token)[0], expected)

    def test_linkedin_avatar_validation_and_cookie_size(self):
        url = "https://media.licdn.com/dms/image/" + "a" * 725
        identity = {"sub": "😀" * 200, "name": "😀" * 200, "rosterKey": KEY}
        self.assertEqual(flex.linkedin_avatar(url), url)
        for invalid in ("http://media.licdn.com/dms/image/a", "https://evil.test/dms/image/a",
                        "https://media.licdn.com@evil.test/dms/image/a",
                        "https://evil.test@media.licdn.com/dms/image/a", url + "left-too-long"):
            self.assertIsNone(flex.linkedin_avatar(invalid))
        with flex.web.test_request_context(base_url=ORIGIN):
            flex.desk_profile(identity, {"picture": url}, {}, None)
            self.assertEqual(identity["picture"], url)
            response = flex.desk_session_delivery(identity)
        cookie, = response.headers.getlist("Set-Cookie")
        self.assertLess(len(cookie), 4096)
        value = cookie.partition("=")[2].partition(";")[0]
        self.assertEqual(member_desk.desk_identity(flex.cipher, value), identity)

    def test_optional_linkedin_picture_timeout_keeps_identity(self):
        claims = {"sub": "fixture-sub"}
        identity = {"sub": claims["sub"], "name": "Fixture Member", "rosterKey": KEY}
        token = {"access_token": "fixture-token"}
        with patch.object(flex.oauth.linkedin, "userinfo", side_effect=Timeout) as userinfo:
            flex.desk_profile(identity, claims, token, None)
        userinfo.assert_called_once_with(token=token, timeout=(1, 1.5))
        self.assertNotIn("picture", identity)

    def test_public_start_redirects_without_outbound_io(self):
        with patch("requests.sessions.Session.send", side_effect=AssertionError("Unexpected outbound request")):
            response = self.get("/api/start?desk=flex")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        target = urlsplit(response.location)
        self.assertEqual((target.scheme, target.netloc, target.path), ("https", "www.linkedin.com", "/oauth/v2/authorization"))
        params = parse_qs(target.query)
        self.assertEqual(params["redirect_uri"], [f"{ORIGIN}/api/callback/linkedin"])
        with self.client.session_transaction(base_url=ORIGIN) as auth:
            self.assertIn(f"_state_linkedin_{params['state'][0]}", auth)

    def test_callback_outbound_timeouts_return_service_error(self):
        linkedin = flex.oauth.linkedin
        for operation in ("authorize_access_token", "userinfo"):
            with self.subTest(operation=operation):
                with self.client.session_transaction(base_url=ORIGIN) as auth:
                    auth.update(starting=True, desk=True)
                with patch.object(linkedin, "parse_id_token", return_value={"sub": "fixture-sub"}), \
                        patch.object(linkedin, "authorize_access_token", return_value={"access_token": "fixture"}), \
                        patch.object(linkedin, operation, side_effect=Timeout), \
                        patch.object(flex, "lookup_member_key") as roster:
                    response = self.get("/api/callback/linkedin")
                    roster.assert_not_called()
                self.assertEqual(response.status_code, 503)
                self.assertIn(b"Try LinkedIn sign-in again", response.data)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertIsNone(self.client.get_cookie(member_desk.DESK_COOKIE, domain=urlsplit(ORIGIN).hostname))

    def test_signed_callback_through_azure_wsgi_adapter(self):
        signed_key = RSAKey.generate_key(auto_kid=True)
        linkedin = flex.oauth.linkedin
        claims = {
            "iss": linkedin.server_metadata["issuer"], "aud": linkedin.client_id,
            "iat": int(time()), "exp": int(time()) + 60, "sub": "fixture-sub",
            "email": EMAIL, "email_verified": True,
            "picture": "https://media.licdn.com/dms/image/fixture-signed-picture",
        }
        middleware = func.WsgiMiddleware(flex.web.wsgi_app)

        def visit(path, cookie="", code=None):
            headers = {"Host": urlsplit(ORIGIN).netloc, "Cookie": cookie}
            if code:
                headers.update(Origin=ORIGIN, **{"Content-Type": "application/x-www-form-urlencoded"})
            request = func.HttpRequest("POST" if code else "GET", ORIGIN + path, headers=headers,
                                       body=urlencode({"code": code}).encode() if code else b"")
            return middleware.handle(request)

        def cookies(response):
            jar = SimpleCookie()
            for value in response.headers.get_all("Set-Cookie"):
                jar.load(value)
            return jar

        for audience, result in [(linkedin.client_id, 200), ("other-client", 401)]:
            with self.subTest(audience=audience):
                started = visit("/api/start?desk=flex")
                state = parse_qs(urlsplit(started.headers["Location"]).query)["state"][0]
                oauth_cookie = cookies(started)[flex.web.config["SESSION_COOKIE_NAME"]]
                token = jwt.encode({"alg": "RS256", "kid": signed_key.kid}, {**claims, "aud": audience}, signed_key)

                def provider_response(request, **options):
                    if request.url == linkedin.access_token_url:
                        payload = {"access_token": "fixture-access-token", "token_type": "Bearer", "id_token": token}
                    else:
                        self.assertEqual(request.url, linkedin.server_metadata["jwks_uri"])
                        payload = {"keys": [signed_key.as_dict()]}
                    self.assertEqual(options["timeout"], flex.linkedin_timeout)
                    response = Response()
                    response.status_code = 200
                    response._content = json.dumps(payload).encode()
                    response.headers["Content-Type"] = "application/json"
                    return response

                with patch("requests.sessions.Session.send", side_effect=provider_response), \
                        patch.dict(linkedin.server_metadata), \
                        patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                        patch.object(flex, "find_members", return_value=[]):
                    callback = visit("/api/callback/linkedin?" + urlencode({"code": "fixture-code", "state": state}),
                                     f"{oauth_cookie.key}={oauth_cookie.value}")
                    self.assertEqual(callback.status_code, result)
                    response_cookies = cookies(callback)
                    if result == 200:
                        self.assertFalse(response_cookies)
                        code = re.search(rb'name="code" value="([A-Za-z0-9_-]+)"', callback.get_body())[1].decode()
                        joined = visit("/api/desk/complete", f"{oauth_cookie.key}={oauth_cookie.value}", code=code)
                        self.assertEqual(joined.status_code, 200)
                        desk_cookie = cookies(joined)[member_desk.DESK_COOKIE]
                        self.assertNotIn(oauth_cookie.key, response_cookies)
                        self.assertTrue(desk_cookie["secure"] and desk_cookie["httponly"])
                        header = f"{desk_cookie.key}={desk_cookie.value}; {oauth_cookie.key}={oauth_cookie.value}"
                        desk = visit(flex.linkedin_desk_route, header)
                        self.assertEqual(desk.status_code, 200)
                        self.assertEqual(cookies(desk)[oauth_cookie.key].value, "")
                    else:
                        self.assertNotIn(member_desk.DESK_COOKIE, response_cookies)

    def test_inactive_callback_requires_new_flex_sign_in(self):
        with patch.object(flex.oauth.linkedin, "authorize_access_token") as exchange, \
                patch.object(flex, "relay_blob") as relay:
            response = self.get("/api/callback/linkedin")
            exchange.assert_not_called()
            relay.assert_not_called()
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn(b"sign-in attempt is no longer active", response.data)
        self.assertIn(b'href="/api/start?desk=flex"', response.data)
        self.assertNotIn(b'href="/api/start"', response.data)
        self.assertEqual(self.get("/api/desk").status_code, 401)

    def test_retired_classic_links_stay_on_flex(self):
        self.assertEqual(self.get("/api/start").status_code, 302)
        with self.client.session_transaction(base_url=ORIGIN) as auth:
            self.assertIs(auth["desk"], True)
        with patch.object(flex, "relay_blob") as relay, \
                patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(flex, "find_members", return_value=[]), \
                patch.dict(os.environ, {"GMG_FLEX_TOOLS_ENABLED": "1", "GMG_FLEX_PEOPLE_ENABLED": "1"}):
            callback = self.callback(mode=False)
            self.assertEqual(callback.status_code, 200)
            response = self.get("/api/desk")
            self.assertIn(b"Find people by expertise", response.data)
            self.assertNotIn(b"/api/desk/full", response.data)
            former_handoff = self.post("/api/desk/full")
            self.assertEqual((former_handoff.status_code, former_handoff.location), (303, "/api/desk"))
            self.assertEqual(self.get("/api/desk").status_code, 200)
            relay.assert_not_called()

    @patch.object(flex, "classic_enabled", True)
    def test_full_desk_uses_the_existing_one_time_relay_when_reenabled(self):
        self.assertEqual(self.callback().status_code, 200)
        with patch.object(flex, "relay_blob") as relay, patch.object(flex, "lookup_member_key", return_value="fixture-member"):
            handoff = self.post("/api/desk/full")
            self.assertIn(f"{DESK_ORIGIN}/api/gmg/flex-session".encode(), handoff.data)
            arguments = relay.return_value.upload_blob.call_args
            identity = json.loads(arguments.args[0])
            self.assertEqual(identity["rosterKey"], KEY)
            self.assertTrue(identity["expires"] > 0)
            self.assertEqual(self.get("/api/desk").status_code, 401)
            self.assertEqual(self.callback(mode=False).status_code, 200)
            self.assertEqual(relay.return_value.upload_blob.call_count, 2)

    def test_index_exposes_only_directory_card_fields(self):
        version = "fixture-version"
        fixture = {"name": "Kavya Deshmukh", "current-city": "San Jose", "email": "private@example.test",
                   "profile_url_linkedin": "https://linkedin.com/in/kavya-test/?extra=one"}
        with patch.object(member_desk, "_manifest", return_value=version), \
                patch.object(member_desk, "snapshot_container", return_value=None), \
                patch.object(member_desk, "load_snapshot_version", return_value={"users": [fixture]}):
            self.assertEqual(member_desk.exact_members(" KAVYA  Deshmukh "), [{
                "name": "Kavya Deshmukh", "location": "San Jose", "role": "", "company": "", "summary": "",
                "source": "GMG website",
                "linkedin": "https://www.linkedin.com/in/kavya-test/",
            }])
            self.assertEqual(member_desk.exact_members("Kavya"), [])

    def test_find_members_ranks_exact_and_whole_words_before_prefixes(self):
        names = ["Anil Kadlag Patil", "Anil Karan", "Arun Kadlag", "Anil Kadlag",
                 "Anil Kadlagkar", "अनिल कडलग"]
        with patch.object(member_desk, "published_version", return_value="name-search-fixture"), \
                patch.object(member_desk, "published_snapshot", return_value={
                    "users": [{"name": name} for name in names]
                }):
            def results(query):
                return [card["name"] for card in member_desk.find_members(query)]

            for query in ("Anil", "Kadlag", "Anil Kad"):
                with self.subTest(query=query):
                    self.assertIn("Anil Kadlag", results(query))

            self.assertEqual(results(" ANIL  Kadlág ")[0], "Anil Kadlag")
            self.assertLess(results("Kadlag").index("Anil Kadlag"), results("Kadlag").index("Anil Kadlagkar"))
            self.assertEqual(results("अनिल"), ["अनिल कडलग"])
            self.assertEqual(results("Anil Anil"), [])
            self.assertEqual(results("A"), [])
            self.assertEqual(results("*"), [])
            self.assertEqual([card["name"] for card in member_desk.exact_members("Anil Kadlag")], ["Anil Kadlag"])
            self.assertEqual(member_desk.exact_members("Anil"), [])

    def test_pages_reach_every_employer_and_partial_name_match(self):
        import desk_tools

        users = [{"name": f"Ash Test {i:02}", "work_experiences": [{"company": "AWS"}]}
                 for i in range(99)]
        users.extend([{"name": "Ash Test", "Specialization": "AWS"},
                      {"name": "Ash Test Extra", "work_experiences": [{"company": "PAWS"}]}])
        question = "Who works at AWS?"
        self.assertEqual(self.post("/api/desk/ask", {"question": question, "page": "2"}).status_code, 401)
        self.assertEqual(self.callback().status_code, 200)
        with patch.object(flex, "lookup_member_key", return_value="fixture-member") as roster, \
                patch.object(member_desk, "published_version", return_value="paging-test"), \
                patch.object(member_desk, "published_snapshot", return_value={"users": users}), \
                patch.object(desk_tools, "published_version", return_value="paging-test"), \
                patch.object(desk_tools, "published_snapshot", return_value={"users": users}), \
                patch.object(desk_tools, "ask_gmg", side_effect=AssertionError("unexpected chat call")):
            for path, form, total in [("/api/desk/ask", {"question": question}, 99),
                                      ("/api/desk", {"name": "Ash"}, 101)]:
                self.assertEqual(self.post(path, form, origin="https://another.example").status_code, 403)
                seen = []
                for page in range(1, (total + 9) // 10 + 1):
                    reply = self.post(path, {**form, "page": str(page)})
                    self.assertEqual(reply.status_code, 200)
                    self.assertEqual(reply.headers["Cache-Control"], "no-store")
                    body = reply.get_data(as_text=True)
                    self.assertIn(f"Showing {(page - 1) * 10 + 1}–{min(page * 10, total)} of {total}", body)
                    self.assertEqual(">Next</button>" in body, page * 10 < total)
                    self.assertEqual(">Previous</button>" in body, page > 1)
                    seen.extend(re.findall(r"<h3>([^<]+)</h3>", body))
                self.assertEqual(len(set(seen)), total)
                self.assertEqual(len(seen), total)
                self.assertIn("Ash Test 98", seen)
            for value in ("-1", "0", "garbage", "1" * 100):
                self.assertIn(b"Page 1 of 11", self.post("/api/desk", {"name": "Ash", "page": value}).data)
            self.assertEqual(self.post("/api/desk", {"name": "Ash", "page": "1" * 5000}).status_code, 413)
            self.assertIn(b"Page 11 of 11", self.post("/api/desk", {"name": "Ash", "page": 999}).data)
            self.assertIn(b"No profiles list", self.post("/api/desk/ask", {"question": "Who works at Unknown?"}).data)
            self.assertIn(b"No members found", self.post("/api/desk", {"name": "Unlisted"}).data)
            escaped = self.post("/api/desk", {"name": "Ash\" onfocus=\"bad"})
            self.assertNotIn(b'" onfocus="bad', escaped.data)
            roster.return_value = None
            for path, form in (("/api/desk", {"name": "Ash"}), ("/api/desk/ask", {"question": question})):
                self.assertEqual(self.post(path, {**form, "page": "2"}).status_code, 403)

    def test_legacy_network_snapshot_keeps_sources_private_and_suspect_roles_out_of_ranking(self):
        from people_match import PeopleIndex

        primary = {"name": "Example Name", "unique_profile_id": "a",
                   "work_experiences": [{"company": "Example Studio", "designation": "Partner"}]}
        other = {"name": "Example Name", "email": "hidden@example.test",
                 "_gmg_connection_source": "Private Donor’s LinkedIn connections export",
                 "profile_url_linkedin": "https://www.linkedin.com/in/test-fixture/?trk=hidden",
                 "_gmg_linkedin_work": {"company": "Example Studio", "designation": "Seed Investor"}}
        with patch.dict(os.environ, {"GMG_FLEX_NETWORK_PILOT_SHA256": "network-fixture"}), \
                patch.object(member_desk, "snapshot_container", return_value=None), \
                patch.object(member_desk, "load_snapshot_version", side_effect=[{"users": [primary]}, {"users": [other]}]), \
                patch.object(member_desk, "published_version", return_value="legacy-network-fixture"):
            users = member_desk.published_snapshot("legacy-network-fixture")["users"]
            self.assertEqual(len(users), 2)
            self.assertNotIn("Private Donor", str(users))
            self.assertNotIn("hidden@example.test", str(users))
            self.assertNotIn("Seed Investor", str(users))
            self.assertEqual(other["_gmg_linkedin_work"]["designation"], "Seed Investor")
            self.assertNotIn("_gmg_possible_overlap", primary)
            self.assertEqual(PeopleIndex(users).suggest("Startup funding", "", "directory").members, [])
            self.callback()
            with patch.object(flex, "lookup_member_key", return_value="fixture-member"):
                text = self.post("/api/desk", {"name": "Example Name"}).get_data(as_text=True)
            self.assertEqual(text.count("Possible duplicate"), 2)
            self.assertEqual(text.count('href="https://www.linkedin.com/in/test-fixture/"'), 1)
            self.assertIn("LinkedIn profile not listed", text)
            self.assertIn("Partner", text)
            self.assertIn("GMG website", text)
            self.assertIn("LinkedIn export", text)
            for private in ("hidden@example.test", "trk=hidden", "Private Donor", "Seed Investor"):
                self.assertNotIn(private, text)

    def test_exact_names_over_ten_still_precede_prefixes(self):
        users = [{"name": "Testprefix Extended"}] + [{"name": "Testprefix"} for _ in range(12)]
        with patch.object(member_desk, "published_version", return_value="large-exact-fixture"), \
                patch.object(member_desk, "published_snapshot", return_value={"users": users}):
            self.assertEqual([x["name"] for x in member_desk.find_members("testprefix")],
                             ["Testprefix"] * 12 + ["Testprefix Extended"])
            self.assertEqual(len(member_desk.exact_members("testprefix")), 10)

    def test_opportunities_navigation_can_be_hidden_and_restored(self):
        import desk_tools

        self.callback()
        with patch.dict(os.environ, {
            "GMG_FLEX_TOOLS_ENABLED": "1", "GMG_FLEX_PROJECTS_ENABLED": "1", "GMG_FLEX_OPPORTUNITIES_VISIBLE": "0",
            "GMG_FLEX_PROJECTS_MEMBER_IDS": " fixture-member , another-member ",
        }), patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
            patch.object(flex, "find_members", return_value=[]):
            response = self.get("/api/desk")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'href="/api/desk/projects"', response.data)
            self.assertNotIn(b'href="/api/desk/opportunities"', response.data)
            with patch.object(desk_tools, "opportunities", return_value="<p>Fixture role</p>"):
                self.assertIn(b"Fixture role", self.get("/api/desk/opportunities").data)
            with patch.dict(os.environ, {"GMG_FLEX_OPPORTUNITIES_VISIBLE": "1"}):
                self.assertIn(b'href="/api/desk/opportunities"', self.get("/api/desk").data)

    def test_tools_require_current_membership_and_same_origin_writes(self):
        for name in ("ask", "opportunities", "expertise", "people"):
            path = f"/api/desk/{name}"
            self.assertEqual(self.get(path).status_code, 401)
            self.assertEqual(self.post(path, {}, "https://foreign.example").status_code, 403)
        self.assertEqual(self.callback().status_code, 200)
        with patch.object(flex, "lookup_member_key", return_value=None):
            self.assertEqual(self.get("/api/desk/expertise").status_code, 403)
            self.assertEqual(self.post("/api/desk/people", {"need": "Software engineering"}).status_code, 403)

    def test_tools_use_scoped_services_and_deployment_switch(self):
        import desk_tools

        self.assertEqual(self.callback().status_code, 200)
        with patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(flex, "find_members", return_value=[]), \
                patch.dict(os.environ, {"GMG_FLEX_TOOLS_ENABLED": "0"}):
            self.assertNotIn(b"Community Desk tools", self.get("/api/desk").data)
            self.assertIn(b"Community Desk tools", self.get("/api/desk?tools=preview").data)
            with patch.dict(os.environ, {"GMG_FLEX_TOOLS_ENABLED": "1"}):
                self.assertIn(b"Community Desk tools", self.get("/api/desk").data)
            with patch.object(desk_tools, "ask_gmg", return_value=("<strong>Fixture</strong>", MODEL_LABEL)) as ask:
                self.assertEqual(self.get("/api/desk/ask").status_code, 200)
                ask.assert_not_called()
                reply = self.post("/api/desk/ask", {"question": "Question"})
                ask.assert_called_once_with("Question")
                self.assertIn(b"<strong>Fixture</strong>", reply.data)
                self.assertIn(f"Answered with {MODEL_LABEL}".encode(), reply.data)
                ask.return_value = ("", "inference paused")
                paused = self.post("/api/desk/ask", {"question": "Question"})
                self.assertEqual(paused.status_code, 200)
                self.assertIn(b"AI answers are paused", paused.data)
                self.assertNotIn(b"allowance has been reached", paused.data)
            with patch.object(desk_tools, "opportunities", return_value="<p>Fixture role</p>") as jobs:
                self.assertIn(b"Fixture role", self.get("/api/desk/opportunities").data)
                jobs.assert_called_once_with("")
            fixture = {"catalog": {"Test group": {"one": "Test topic"}}, "max_topics": 8, "selected": ["one"], "saved": True}
            with patch.object(desk_tools, "expertise_form", return_value=fixture) as save:
                reply = self.post("/api/desk/expertise", {"topics": "one"})
                self.assertIn(b"Your expertise is saved.", reply.data)
                self.assertIn(b'value="one" checked', reply.data)
                save.assert_called_once_with("fixture-member", ["one"])

    def test_markdown_escapes_html_and_rejects_active_urls(self):
        from desk_tools import markdown

        rendered = markdown.render('<script>alert(1)</script>\n\n[link](javascript:alert)%20\n\n![photo](https://example.test/p.png)')
        self.assertNotIn("<script", rendered)
        self.assertNotIn('href="javascript:', rendered)
        self.assertNotIn("<img", rendered)

    def test_expertise_is_the_home_view_with_name_search_still_available(self):
        self.assertEqual(self.callback().status_code, 200)
        with patch.dict(os.environ, {"GMG_FLEX_PEOPLE_ENABLED": "1", "GMG_FLEX_TOOLS_ENABLED": "0"}), \
                patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(flex, "find_members", return_value=[]) as find_name, \
                patch("desk_tools.find_people") as find_expertise:
            home = self.get(flex.linkedin_desk_route)
            self.assertEqual(home.status_code, 200)
            self.assertIn(b"Find people by expertise", home.data)
            self.assertIn(b'action="/api/desk/people"', home.data)
            self.assertIn(b'href="/api/desk?view=name"', home.data)
            self.assertNotIn(b'href="/api/desk/ask"', home.data)
            find_name.assert_not_called()
            find_expertise.assert_not_called()

            search = self.get("/api/desk?view=name")
            self.assertIn(b"Find a member", search.data)
            self.assertIn(b'action="/api/desk?view=name"', search.data)
            with patch.dict(os.environ, {"GMG_FLEX_PEOPLE_ENABLED": "0"}):
                self.assertIn(b"Find a member", self.get("/api/desk").data)

            self.assertEqual(self.post("/api/desk", {"name": "Fixture Name"}).status_code, 200)
            find_name.assert_called_with("Fixture Name")
            find_expertise.assert_not_called()

    def test_other_location_requires_a_specific_place_before_matching(self):
        import desk_tools
        from people_match import MatchResponse

        self.callback()
        request = {"need": "Startup funding", "place_preset": "__custom__"}
        result = MatchResponse(members=[], place="", ranking="directory", model="")
        with patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(desk_tools, "find_people", return_value=(result, "directory")) as match:
            for value in (None, "", "  ", " Anywhere ", "कुठेही", "__custom__"):
                form = request if value is None else {**request, "place": value}
                response = self.post("/api/desk/people", form)
                self.assertEqual(response.status_code, 400)
                self.assertIn(b"Other location requires a specific place", response.data)
                self.assertIn(b'value="__custom__" selected', response.data)
                self.assertIn(b">Startup funding</textarea>", response.data)
            match.assert_not_called()
            for form, place in (({**request, "place": " Colorado "}, "Colorado"),
                                ({**request, "place_preset": "", "place": ""}, ""),
                                ({"need": "Startup funding", "place": ""}, "")):
                self.assertEqual(self.post("/api/desk/people", form).status_code, 200)
                match.assert_called_once_with("Startup funding", place)
                match.reset_mock()

    def test_residence_pages_exclude_workplace_only_matches(self):
        import desk_tools

        self.callback()
        fixture = {"users": [
            {"name": "Unrelated Employee", "current-city": "London",
             "work_experiences": [{"company": "University of Edinburgh", "designation": "Colorado editor"}]},
            *[{"name": f"Local Person {i:02}", "current-city": "Denver", "current-state": "Colorado"}
              for i in range(12)],
        ]}
        with patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(desk_tools, "published_version", return_value="residence-fixture"), \
                patch.object(desk_tools, "published_snapshot", return_value=fixture), \
                patch.object(desk_tools, "ask_gmg", side_effect=AssertionError("unexpected chat call")):
            for page, total in [(1, 10), (2, 2)]:
                body = self.post("/api/desk/ask", {"question": "Who lives in Colorado?", "page": page}).data
                self.assertIn(f"Page {page} of 2".encode(), body)
                self.assertEqual(body.count(b"Denver, Colorado"), total)
                self.assertNotIn(b"Unrelated Employee", body)
            body = self.post("/api/desk/ask", {"question": "Who lives in Edinburgh?"}).data
            self.assertIn(b"No profiles list this location", body)
            self.assertNotIn(b"Unrelated Employee", body)
            self.assertIn(b"Unrelated Employee", self.post("/api/desk/ask", {
                "question": "Who works at University of Edinburgh?"}).data)

    def test_people_topic_pages_use_shared_directory_and_preserve_location(self):
        import desk_tools
        from people_match import _result

        self.callback()
        fixture = {"users": [
            *[{"name": f"Example Scientist {i:02}", "current-city": "San Jose",
               "work_experiences": [{"designation": "AI Engineer" if i % 2 else "Machine Learning Engineer"}]}
              for i in range(12)],
            {"name": "Outside Region", "current-city": "Los Angeles", "Specialization": "AI"},
            {"name": "Unknown City", "Specialization": "Supply Chain Management"},
            {"name": "Example Planner", "current-city": "Fremont", "Specialization": "Supply Chain"},
            {"name": "Example Buyer", "current-city": "Oakland", "Specialization": "Procurement"},
        ]}
        with patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(desk_tools, "published_version", return_value="topic-fixture"), \
                patch.object(desk_tools, "published_snapshot", return_value=fixture), \
                patch.object(desk_tools, "_directory_topics", return_value=()), \
                patch.object(desk_tools, "_agent", side_effect=AssertionError("unexpected model call")), \
                patch("people_match._result", wraps=_result) as project:
            def search(need, page):
                project.reset_mock()
                response = self.post("/api/desk/people", {"need": need, "place": "Bay Area", "page": page})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                body = response.get_data(as_text=True)
                self.assertIn("Matched using the GMG directory", body)
                self.assertNotIn("Outside Region", body)
                self.assertNotIn("Unknown City", body)
                return body

            for query in ("AI", "artificial intelligence"):
                first = search(query, "1")
                self.assertIn("Showing 1–10 of 12", first)
                self.assertIn('name="place" value="Bay Area"', first)
                self.assertIn(f'name="need" value="{query}"', first)
                self.assertIn('name="page" value="2"', first)
                self.assertIn('action="/api/desk/people#directory-results"', first)
                self.assertEqual(first.count('class="member-profile"'), 10)
                self.assertEqual(project.call_count, 10)
                last = search(query, "2")
                self.assertIn("Showing 11–12 of 12", last)
                self.assertIn('name="page" value="1"', last)
                self.assertEqual(project.call_count, 2)
                self.assertEqual(len(set(re.findall(r"Example Scientist \d+", first + last))), 12)

            for query in ("scm", "supply chain management"):
                matches = search(query, "3")
                self.assertIn("Showing 1–2 of 2", matches)
                self.assertIn("Example Planner", matches)
                self.assertIn("Example Buyer", matches)
                self.assertNotIn("Example Scientist", matches)
                self.assertNotIn("Search result pages", matches)
            self.assertEqual(self.post("/api/desk/people", {"need": "test"}).status_code, 400)
            with patch.object(flex, "lookup_member_key", return_value=None):
                self.assertNotIn(b"Example Scientist", self.post("/api/desk/people", {"need": "AI", "page": "2"}).data)

    def test_people_route_has_preview_switch_and_bounded_member_search(self):
        from desk_tools import find_people
        from people_match import MemberMatch, MatchResponse

        result = MatchResponse(place="Bay Area", ranking="directory", model="fixture", members=[
            MemberMatch(name="Fixture Person", evidence="Software engineer", source="GMG directory",
                        linkedin="https://www.linkedin.com/in/fixture-member"),
        ])
        self.assertEqual(self.callback().status_code, 200)
        with patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(flex, "find_members", return_value=[]), \
                patch.dict(os.environ, {"GMG_FLEX_TOOLS_ENABLED": "1", "GMG_FLEX_PEOPLE_ENABLED": "0"}), \
                patch("desk_tools.find_people", autospec=find_people,
                      return_value=(result, "pilot allowance reached")) as search:
            self.assertNotIn(b'href="/api/desk/people"', self.get("/api/desk").data)
            self.assertIn(b'href="/api/desk/people"', self.get("/api/desk?people=preview").data)
            with patch.dict(os.environ, {"GMG_FLEX_PEOPLE_ENABLED": "1"}):
                self.assertIn(b'action="/api/desk/people"', self.get("/api/desk").data)
            self.assertEqual(self.get("/api/desk/people").status_code, 200)
            self.assertEqual(self.post("/api/desk/people", {"need": "short"}).status_code, 400)
            self.assertEqual(self.post("/api/desk/people", {"need": "example need", "place": "x" * 91}).status_code, 400)
            self.assertEqual(self.post("/api/desk/people", {"need": "x" * 24_001}).status_code, 413)
            search.assert_not_called()
            reply = self.post("/api/desk/people", {"need": "Software engineering", "place": "Bay Area"})
            search.assert_called_once_with("Software engineering", "Bay Area")
            self.assertEqual(reply.status_code, 200)
            self.assertIn(b"Fixture Person", reply.data)
            self.assertIn(b"Matched using the GMG directory", reply.data)
            self.assertIn(b"AI allowance is used up", reply.data)
            self.assertIn(b"member profiles and saved expertise", reply.data)
            self.assertIn(b"https://www.linkedin.com/in/fixture-member", reply.data)
            self.assertNotIn(f"Matched with {MODEL_LABEL}".encode(), reply.data)
            self.assertEqual(reply.headers["Cache-Control"], "no-store")
            search.return_value = (result, "inference paused")
            paused = self.post("/api/desk/people", {"need": "Software engineering", "place": "Bay Area"})
            self.assertIn(b"AI matching is paused", paused.data)
            self.assertIn(b"Matched using the GMG directory", paused.data)
            self.assertNotIn(b"allowance is used up", paused.data)
            search.return_value = (result.model_copy(update={"ranking": "model"}), MODEL_LABEL)
            model_reply = self.post("/api/desk/people", {"need": "Software engineering", "place": "Anywhere"})
            self.assertEqual(search.call_args.args, ("Software engineering", ""))
            self.assertIn(f"Matched with {MODEL_LABEL}".encode(), model_reply.data)
            self.assertNotIn(b"allowance is used up", model_reply.data)


if __name__ == "__main__":
    unittest.main()
