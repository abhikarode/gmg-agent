"""LinkedIn OIDC, the keyed GMG roster, and a one-time Desk session handoff."""

import base64
import hashlib
import json
import os
import re
from binascii import Error as Base64Error
from datetime import timedelta
from functools import lru_cache
from hmac import compare_digest
from pathlib import Path
from secrets import token_hex, token_urlsafe
from time import time
from urllib.parse import urlsplit

import azure.functions as func
from authlib.integrations.base_client import OAuthError
from authlib.integrations.base_client.errors import MismatchingStateError
from authlib.integrations.flask_client import OAuth
from authlib.integrations.requests_client import OAuth2Session
from azure.core import MatchConditions
from azure.core.exceptions import AzureError, ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient
from cryptography.fernet import InvalidToken
from flask import Flask, Response, abort, g, jsonify, make_response, redirect, render_template, request, session, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from joserfc.errors import JoseError
from requests.exceptions import RequestException

import agent_grants
from azure_storage import runtime_identity, storage_endpoint
from directory_snapshot import pin_generation
from member_desk import (
    DESK_COOKIE, DESK_SESSION_AGE, PREVIOUS_DESK_COOKIE, desk_cipher, desk_cookie_token, desk_identity, find_members,
    result_page,
)
from membership import expertise_key, lookup_member_key, normalize_email, roster_lookup_key
from whatsapp_pilot import MAX_WEBHOOK_BYTES, Pilot, configured_pilot, handle_inbound, valid_signature

web = Flask(__name__)


@web.before_request
def begin_directory_request():
    g.directory_generation = pin_generation()
    g.directory_generation.__enter__()


@web.teardown_request
def end_directory_request(_error):
    scope = g.pop("directory_generation", None)
    if scope is not None:
        scope.__exit__(None, None, None)


web.config.update(
    SECRET_KEY=os.environ["GMG_FLEX_SESSION_SECRET"],
    SESSION_COOKIE_NAME="__Host-gmg-flex-oauth",
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_REFRESH_EACH_REQUEST=False,
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=12),
    MAX_CONTENT_LENGTH=1024,
)
origin = os.environ["GMG_FLEX_ORIGIN"].rstrip("/")
classic_enabled = os.getenv("GMG_FLEX_CLASSIC_ENABLED") == "1"
desk_origin = os.getenv("GMG_DESK_ORIGIN", "").rstrip("/")
if not re.fullmatch(r"https://[a-z0-9-]+\.azurewebsites\.net", origin):
    raise ValueError("Configure the Azure sign-in origin.")
if classic_enabled and not re.fullmatch(r"https://[a-z0-9.-]+\.azurecontainerapps\.io", desk_origin):
    raise ValueError("Configure the Azure sign-in and Desk origins.")
broker_secret = os.environ["GMG_FLEX_BROKER_SECRET"].encode()
roster_secret = os.environ["GMG_FLEX_ROSTER_SECRET"]
scope = "openid profile email"
relay_code = re.compile(r"[A-Za-z0-9_-]{43}")
roster_key = re.compile(r"[a-f0-9]{64}")
desk_start = "/api/start?desk=flex"
desk_route = "/api/desk"
linkedin_desk_route = f"{desk_route}?from=linkedin&session=v2"
desk_complete_route = "/api/desk/complete"
relay_lifetime = 120
desk_trace_lifetime = 600
desk_trace_reference = re.compile(r"[0-9a-f]{24}")
desk_trace_signer = URLSafeTimedSerializer(web.config["SECRET_KEY"], salt="gmg-desk-trace-v1",
                                          signer_kwargs={"digest_method": hashlib.sha256})
landing_origin = "https://green-river-01309971e.5.azurestaticapps.net"
cipher = desk_cipher(web.config["SECRET_KEY"])
desk_css = (Path(__file__).parent / "desk.css").read_text(encoding="utf-8")
desk_style_hash = base64.b64encode(hashlib.sha256(desk_css.encode()).digest()).decode()
tools_script = (Path(__file__).parent / "desk-tools.js").read_text(encoding="utf-8")
tools_script_hash = base64.b64encode(hashlib.sha256(tools_script.encode()).digest()).decode()
tool_labels = {"ask": "Ask GMG", "opportunities": "Opportunities", "expertise": "My expertise"}
people_route = "/api/desk/people"
people_title = "Find people by expertise"
linkedin_image_hosts = ("media.licdn.com", "media.licdn-ei.com")
projects_route = "/api/desk/projects"
project_notices = {
    "create": "Project published. Members can now volunteer.",
    "apply": "Application sent. You can track its status here.",
    "withdraw": "Application withdrawn.",
    "accept": "Volunteer confirmed for the role.",
    "decline": "Application declined.",
    "activate": "Project started. The team is confirmed.",
    "complete": "Delivery recorded. Members can now see the outcome.",
    "publish_plan": "Work plan published for Projects admins.",
    "update_task_status": "Task status updated.",
}

oauth = OAuth(web)
linkedin_timeout = (2, 4)
oauth.register(
    "linkedin", client_id=os.environ["LINKEDIN_CLIENT_ID"], client_secret=os.environ["LINKEDIN_CLIENT_SECRET"],
    authorize_url="https://www.linkedin.com/oauth/v2/authorization",
    access_token_url="https://www.linkedin.com/oauth/v2/accessToken",
    issuer="https://www.linkedin.com/oauth",
    jwks_uri="https://www.linkedin.com/oauth/openid/jwks",
    userinfo_endpoint="https://api.linkedin.com/v2/userinfo",
    id_token_signing_alg_values_supported=["RS256"],
    client_kwargs={"scope": scope, "token_endpoint_auth_method": "client_secret_post", "default_timeout": linkedin_timeout},
)


@lru_cache(maxsize=1)
def relay_storage():
    client = BlobServiceClient(storage_endpoint(os.environ["GMG_FLEX_RELAY_STORAGE"], "blob"),
                               credential=runtime_identity(), api_version="2023-11-03",
                               connection_timeout=4, read_timeout=8, retry_total=0)
    return client.get_container_client("gmg-auth-relay")


def relay_blob(code):
    return relay_storage().get_blob_client("relay/" + hashlib.sha256(code.encode()).hexdigest())


def desk_relay_blob(code):
    return relay_storage().get_blob_client("relay/desk/" + hashlib.sha256(code.encode()).hexdigest())


def desk_trace_open():
    until = os.getenv("GMG_FLEX_DESK_TRACE_UNTIL", "")
    return len(until) == 10 and until.isascii() and until.isdecimal() and time() < int(until)


def write_desk_trace(reference, phase, outcome):
    # The private relay container already expires objects under relay/.
    # The record contains only a fixed outcome and a server timestamp.
    try:
        blob = relay_storage().get_blob_client(f"relay/desk-trace/{reference}/{phase}.json")
        blob.upload_blob(json.dumps({"outcome": outcome, "at": int(time())}).encode(),
                         overwrite=False, timeout=2, connection_timeout=2, read_timeout=2)
        return True
    except (AzureError, OSError):
        return False


def trace_desk_validation(cookie, identity):
    marker = request.args.get("trace", "")
    if not marker or len(marker) > 160 or not desk_trace_open():
        return None
    try:
        reference = desk_trace_signer.loads(marker, max_age=desk_trace_lifetime)
    except BadData:
        return None
    if not isinstance(reference, str) or not desk_trace_reference.fullmatch(reference):
        return None
    if identity:
        outcome = "accepted"
    elif len(request.cookies.getlist(DESK_COOKIE)) > 1:
        outcome = "multiple_cookies"
    elif not cookie:
        outcome = "missing"
    elif len(cookie) > 4096:
        outcome = "oversized"
    else:
        token = desk_cookie_token(cookie)
        try:
            raw = base64.b64decode(token, altchars=b"-_", validate=True) if token else b""
        except (Base64Error, ValueError):
            raw = b""
        if len(raw) < 73 or raw[0] != 0x80:
            outcome = "invalid_format"
        else:
            try:
                issued_at = cipher.extract_timestamp(token)
            except InvalidToken:
                outcome = "invalid_signature"
            else:
                now = int(time())
                if issued_at + DESK_SESSION_AGE < now:
                    outcome = "expired"
                elif issued_at > now:
                    outcome = "future_timestamp"
                else:
                    outcome = "invalid_payload"
    write_desk_trace(reference, "validation", outcome)
    return reference


def oauth_cookie_binding():
    cookie = request.cookies.get(web.config["SESSION_COOKIE_NAME"])
    return hashlib.sha256(cookie.encode()).hexdigest() if cookie and session.get("starting") else None


@web.after_request
def security_headers(response):
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Content-Security-Policy", "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
    return response


def sign_in_error(status, use_desk, *, expired=False):
    destination = desk_start if use_desk else "/api/start"
    detail = "LinkedIn couldn’t finish signing you in. Try again in this browser tab."
    if expired:
        detail = "This sign-in attempt is no longer active. Start a new one to open the Community Desk."
    elif status == 503:
        detail = "The sign-in service is temporarily unavailable. Try again in a moment."
    response = desk_page(status=status, sign_in_error=detail, retry=destination)
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@web.get("/api/ready")
def ready():
    return "Ready"


def require_whatsapp_pilot() -> Pilot:
    try:
        pilot = configured_pilot()
    except ValueError:
        abort(503)
    if pilot is None:
        abort(404)
    return pilot


@web.get("/api/whatsapp")
def verify_whatsapp():
    pilot = require_whatsapp_pilot()
    mode = request.args.get("hub.mode", "")
    token = request.args.get("hub.verify_token", "")
    challenge = request.args.get("hub.challenge", "")
    if (mode != "subscribe" or len(token) > 256
            or not compare_digest(token.encode(), pilot.verify_token.encode())
            or not re.fullmatch(r"[0-9]{1,128}", challenge)):
        return Response(status=403)
    return Response(challenge, mimetype="text/plain")


@web.post("/api/whatsapp")
def whatsapp_webhook():
    pilot = require_whatsapp_pilot()
    request.max_content_length = MAX_WEBHOOK_BYTES
    raw_body = request.get_data(cache=False)
    if not valid_signature(pilot, raw_body, request.headers.get("X-Hub-Signature-256", "")):
        return Response(status=401)
    try:
        payload = json.loads(raw_body)
    except (ValueError, RecursionError):
        return Response(status=400)
    try:
        if os.getenv("GMG_WHATSAPP_LINKED_ANSWERS_ENABLED") == "1":
            from whatsapp_desk import link_store, reply

            link_store()
            handle_inbound(payload, pilot, lambda sender, body: reply(
                sender, body, pilot.desk_url, origin, whatsapp_member,
            ))
        else:
            handle_inbound(payload, pilot)
    except (AzureError, KeyError, OSError, TypeError, ValueError) as error:
        web.logger.warning("WhatsApp reply ledger unavailable: %s", type(error).__name__)
        return Response(status=503)
    return Response(status=200)


@web.get("/api/handoff-v1.js")
def handoff_script():
    return (
        "setTimeout(() => { document.getElementById('opening').hidden = false }, 800);\n"
        "document.getElementById('desk').submit();\n",
        200,
        {"Content-Type": "text/javascript; charset=utf-8", "Cache-Control": "public, max-age=86400, immutable"},
    )


@web.get("/api/start")
def start():
    ticket = (request.args.get("whatsapp")
              if os.getenv("GMG_WHATSAPP_LINKED_ANSWERS_ENABLED") == "1" else None)
    use_desk = ticket is not None or not classic_enabled or request.args.get("desk") == "flex"
    session.clear()
    session.permanent = True
    session["starting"] = True
    session["desk"] = use_desk
    if use_desk and agent_enabled() and "agent" in request.args:
        agent = request.args["agent"]
        if agent == "manage" or agent_grants.RANDOM.fullmatch(agent):
            session["agent"] = agent
    if use_desk and request.args.get("trace") == "1" and desk_trace_open():
        session["desk_trace"] = True
    try:
        if ticket is not None:
            from whatsapp_desk import link_store, linked_answers_enabled

            if not linked_answers_enabled() or not link_store().valid_ticket(ticket):
                session.clear()
                return Response("This WhatsApp link has expired. Start again in the GMG WhatsApp chat.", status=410)
            session["whatsapp"] = ticket
        linkedin = oauth.linkedin
        callback_uri = f"{origin}/api/callback/linkedin"
        with OAuth2Session(linkedin.client_id, scope=scope, redirect_uri=callback_uri) as client:
            authorization, state = client.create_authorization_url(linkedin.authorize_url)
        linkedin.save_authorize_data(redirect_uri=callback_uri, state=state)
        return redirect(authorization)
    except (AzureError, OAuthError, RequestException, KeyError, OSError, ValueError):
        session.clear()
        return sign_in_error(503, use_desk)


def linkedin_userinfo(claims, token, **options):
    if token.get("access_token"):
        try:
            details = oauth.linkedin.userinfo(token=token, **options)
            if details.get("sub") == claims["sub"]:
                return details
        except (OAuthError, ValueError):
            pass
    return {}


def verified_profile(claims, token):
    if claims.get("email_verified") is True:
        if email := normalize_email(claims.get("email")):
            return email, None
    details = linkedin_userinfo(claims, token)
    email = normalize_email(details.get("email")) if details.get("email_verified") is True else None
    return email or None, details


def linkedin_avatar(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 768 or not value.isascii():
        return None
    if not value.isprintable() or " " in value or "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme == "https" and parsed.netloc in linkedin_image_hosts and parsed.path.startswith("/dms/") and not parsed.fragment:
        return value
    return None


def desk_profile(identity, claims, token, details):
    picture = linkedin_avatar(claims.get("picture"))
    if not picture and details is None:
        try:
            details = linkedin_userinfo(claims, token, timeout=(1, 1.5))
        except RequestException:
            details = {}
    if details and not identity["name"] and isinstance(details.get("name"), str):
        identity["name"] = details["name"][:200]
    if picture := picture or linkedin_avatar((details or {}).get("picture")):
        identity["picture"] = picture
        if len(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()) > 2600:
            identity.pop("picture")


@web.get("/api/callback/linkedin")
def callback():
    if not session.get("starting"):
        return sign_in_error(401, True, expired=True)
    use_desk = not classic_enabled or session.get("desk") is True
    keep_oauth_cookie = False
    try:
        token = oauth.linkedin.authorize_access_token()
        claims = oauth.linkedin.parse_id_token(token, nonce=None, leeway=60)
        sub = claims.get("sub") if claims else None
        if not isinstance(sub, str) or not 1 <= len(sub) <= 200 or claims.get("nonce") is not None:
            return sign_in_error(401, use_desk)
        name = claims.get("name")
        email, details = verified_profile(claims, token)
        identity = {
            "sub": sub, "name": name[:200] if isinstance(name, str) else None,
            "rosterKey": roster_lookup_key(email, roster_secret),
        }
        if ticket := session.get("whatsapp"):
            return complete_whatsapp_link(ticket, identity)
        if use_desk:
            if not member_key(identity):
                response = desk_page(status=403, denied=True, linkedin_denial=True, login_email=email)
                clear_desk_cookie(response)
                return response
            binding = oauth_cookie_binding()
            if not binding:
                return sign_in_error(401, True, expired=True)
            desk_profile(identity, claims, token, details)
            code = token_urlsafe(32)
            ticket = {"identity": identity, "binding": binding, "expires": int(time()) + relay_lifetime}
            if session.get("agent"):
                ticket["agent"] = session["agent"]
            if session.get("desk_trace") is True:
                ticket["trace"] = True
            desk_relay_blob(code).upload_blob(json.dumps(ticket, ensure_ascii=False).encode(), overwrite=False)
            response = handoff_form(desk_complete_route, "'self'", code)
            keep_oauth_cookie = True
            return response
        return handoff_page(identity)
    except MismatchingStateError:
        return sign_in_error(401, use_desk, expired=True)
    except (OAuthError, JoseError, ValueError):
        return sign_in_error(401, use_desk)
    except (AzureError, RequestException, OSError, TypeError):
        return sign_in_error(503, use_desk)
    finally:
        session.clear()
        if keep_oauth_cookie:
            # The same browser needs its OAuth cookie to redeem the one-time
            # ticket. LinkedIn has already consumed the authorization code.
            session.modified = False


def complete_whatsapp_link(ticket: str, identity: dict):
    from whatsapp_desk import link_store, linked_answers_enabled

    if not linked_answers_enabled():
        return Response(status=404)
    if not member_key(identity):
        return Response("Linking requires an active GMG membership and a verified LinkedIn email.", status=403)
    code = link_store().authorize(ticket, identity["rosterKey"])
    if code is None:
        return Response("This WhatsApp link has expired. Start again in the GMG WhatsApp chat.", status=410)
    return Response(f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Link GMG WhatsApp</title><main><h1>Finish linking in WhatsApp</h1>
<p>Send this line in the same GMG WhatsApp chat within ten minutes.</p>
<p><strong>link {code}</strong></p><p>You can close this page after sending the code.</p></main></html>""",
                    mimetype="text/html")


def handoff_page(identity):
    code = token_urlsafe(32)
    relay_blob(code).upload_blob(json.dumps({**identity, "expires": int(time()) + relay_lifetime}, ensure_ascii=False).encode(), overwrite=False)
    return handoff_form(f"{desk_origin}/api/gmg/flex-session", desk_origin, code)


def handoff_form(action, form_source, code):
    response = make_response(f'''<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>Opening the GMG Community Desk</title>
    <main><p id="opening" role="status" hidden>Opening the Community Desk…</p>
    <form id="desk" method="post" action="{action}">
    <input type="hidden" name="code" value="{code}"><noscript><button>Open the Community Desk</button></noscript></form></main>
    <script src="/api/handoff-v1.js" defer></script></html>''')
    response.headers["Content-Security-Policy"] = f"default-src 'none'; base-uri 'none'; frame-ancestors 'none'; script-src 'self'; form-action {form_source}"
    response.headers["Referrer-Policy"] = "origin"
    return response


def desk_session_delivery(identity, *, trace=False, agent=None):
    # Deliver the cookie on a document response before navigating. A stale
    # browser cookie otherwise survives when a redirect's Set-Cookie is dropped.
    script = "window.location.replace(document.getElementById('continue-desk').href);"
    script_hash = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    # Keep the wire value URL-safe even when the HTTP host reserializes it.
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
    cookie = cipher.encrypt(encoded).decode().rstrip("=")
    desk_url = linkedin_desk_route
    if agent and agent_enabled() and (agent == "manage" or agent_grants.RANDOM.fullmatch(agent)):
        desk_url = "/api/desk/agents" + ("?ticket=" + agent if agent != "manage" else "")
    if not agent and trace and desk_trace_open():
        reference = token_hex(12)
        if write_desk_trace(reference, "issuance", "issued"):
            desk_url += f"&trace={desk_trace_signer.dumps(reference)}"
    response = make_response(f'''<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>Opening the GMG Community Desk</title>
    <main><p role="status">Opening the Community Desk…</p>
    <a id="continue-desk" href="{desk_url}">Open the Community Desk</a></main>
    <script>{script}</script></html>''')
    response.headers["Content-Security-Policy"] = (
        f"default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; script-src 'sha256-{script_hash}'"
    )
    response.set_cookie(DESK_COOKIE, cookie,
                        max_age=DESK_SESSION_AGE, secure=True, httponly=True, samesite="Lax", path="/")
    return response


@web.post(desk_complete_route)
def desk_complete():
    if request.headers.get("Origin") != origin:
        return "Forbidden", 403
    code = request.form.get("code", "")
    binding = oauth_cookie_binding()
    if not binding or not relay_code.fullmatch(code):
        return sign_in_error(401, True, expired=True)
    try:
        blob = desk_relay_blob(code)
        data = blob.download_blob(offset=0, length=4097)
        payload = data.readall()
        if len(payload) > 4096:
            return sign_in_error(401, True, expired=True)
        ticket = json.loads(payload)
        if ticket["expires"] <= time() or not compare_digest(ticket["binding"], binding):
            return sign_in_error(401, True, expired=True)
        identity = ticket["identity"]
        blob.delete_blob(etag=data.properties.etag, match_condition=MatchConditions.IfNotModified)
        if not member_key(identity):
            return desk_page(status=403, denied=True)
        return desk_session_delivery(identity, trace=ticket.get("trace") is True, agent=ticket.get("agent"))
    except (ResourceNotFoundError, ResourceModifiedError, KeyError, TypeError, ValueError):
        return sign_in_error(401, True, expired=True)
    except (AzureError, OSError):
        return sign_in_error(503, True)


def member_key(identity):
    key = identity.get("rosterKey") if identity else None
    return lookup_member_key(key, roster_secret) if isinstance(key, str) and roster_key.fullmatch(key) else None


def whatsapp_member(key: str):
    return member_key({"rosterKey": key})


def projects_allowed(member: str | None) -> bool:
    if not member or os.getenv("GMG_FLEX_PROJECTS_ENABLED") != "1":
        return False
    member_ids = os.getenv("GMG_FLEX_PROJECTS_MEMBER_IDS", "").split(",")
    return member in {member_id.strip() for member_id in member_ids if member_id.strip()}


def desk_page(status=200, *, identity=None, member=None, **content):
    if content.get("authorized") and identity:
        name = identity.get("name")
        if isinstance(name, str):
            content["account_name"] = " ".join(name.split())[:200]
        name_parts = content.get("account_name", "").split()
        if name_parts:
            last_initial = name_parts[-1][0] if len(name_parts) > 1 else ""
            content["account_initials"] = (name_parts[0][0] + last_initial).upper()
        content["account_photo"] = linkedin_avatar(identity.get("picture"))
        if content["account_photo"]:
            content["tools_script"] = tools_script
    tools_enabled = os.environ.get("GMG_FLEX_TOOLS_ENABLED") == "1"
    people_enabled = os.getenv("GMG_FLEX_PEOPLE_ENABLED") == "1"
    opportunities_visible = os.getenv("GMG_FLEX_OPPORTUNITIES_VISIBLE") == "1"
    projects_visible = projects_allowed(member)
    tool = content.get("tool")
    standard_tools = (tools_enabled or request.args.get("tools") == "preview"
                      or (tool and tool != "projects" and request.path != desk_route))
    if content.get("authorized") and (standard_tools or projects_visible or people_enabled):
        labels = dict(tool_labels) if standard_tools else {}
        if not opportunities_visible:
            labels.pop("opportunities", None)
        preview = "preview" if standard_tools and not tools_enabled else None
        home_route = url_for("desk", tools=preview)
        if people_enabled or request.args.get("people") == "preview" or tool == "people":
            labels = {"people": "By expertise", **labels}
            content["people_route"] = people_route
            content["people_tab_route"] = home_route if people_enabled else people_route
        if projects_visible:
            labels["projects"] = "Projects & Requests"
        if agent_enabled():
            labels["agents"] = "Connected apps"
        content.update(tool_labels=labels, tools_script=tools_script, home_route=home_route,
                       search_route=url_for("desk", view="name" if people_enabled else None, tools=preview))
    response = make_response(render_template("desk.html", style=desk_css, landing=landing_origin,
                                             start=desk_start, classic_enabled=classic_enabled,
                                             opportunities_visible=opportunities_visible, **content), status)
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; "
        f"style-src 'sha256-{desk_style_hash}'; img-src {landing_origin} "
        + " ".join(f"https://{host}" for host in linkedin_image_hosts)
        + f"; script-src 'sha256-{tools_script_hash}'"
    )
    response.headers["Referrer-Policy"] = "origin"
    return response


def clear_desk_cookie(response):
    for cookie in (DESK_COOKIE, PREVIOUS_DESK_COOKIE):
        response.delete_cookie(cookie, secure=True, httponly=True, samesite="Lax", path="/")


def current_desk_cookie():
    return request.cookies.get(DESK_COOKIE) or request.cookies.get(PREVIOUS_DESK_COOKIE)


@web.route(desk_route, methods=["GET", "POST"])
def desk():
    if request.method == "POST" and request.headers.get("Origin") != origin:
        return "Forbidden", 403
    after_linkedin = request.method == "GET" and request.args.get("from") == "linkedin"
    completing_login = after_linkedin and request.args.get("session") == "v2"
    desk_cookie = request.cookies.get(DESK_COOKIE) if completing_login else current_desk_cookie()
    identity = desk_identity(cipher, desk_cookie)
    trace_reference = trace_desk_validation(desk_cookie, identity) if completing_login else None
    if not identity:
        if after_linkedin:
            return desk_page(status=401, sign_in_error="GMG couldn’t open your session after sign-in. Try again in this browser tab.",
                             sign_in_code="GMG-S2" if desk_cookie else "GMG-S1", retry=desk_start,
                             sign_in_reference=trace_reference)
        return desk_page(status=401, sign_in=True)
    try:
        member = member_key(identity)
        if not member:
            return desk_page(status=403, denied=True)
        if completing_login and session:
            session.clear()
        if (request.method == "GET" and os.getenv("GMG_FLEX_PEOPLE_ENABLED") == "1"
                and request.args.get("view") != "name"):
            return desk_page(authorized=True, identity=identity, member=member, tool="people", tool_title=people_title)
        query = request.form.get("name", "").strip()
        if len(query) > 100:
            return desk_page(status=400, authorized=True, identity=identity, member=member, invalid_query=True)
        return desk_page(authorized=True, identity=identity, member=member, query=query,
                         results=result_page(find_members(query), request.form.get("page", "")))
    except (AzureError, OSError, TypeError, ValueError):
        return desk_page(status=503, authorized=True, identity=identity, unavailable=True)


def agent_enabled():
    return bool(os.environ.get("GMG_MCP_STORAGE") and
                re.fullmatch(r"https://[a-z0-9-]+[.]azurewebsites[.]net", os.getenv("GMG_MCP_ORIGIN", "")))


@web.route("/api/desk/agents", methods=["GET", "POST"])
def agent_access():
    if not agent_enabled():
        abort(404)
    target = os.environ["GMG_MCP_ORIGIN"]
    identity = desk_identity(cipher, current_desk_cookie())
    ticket = request.args.get("ticket", "manage")
    if ticket != "manage" and not agent_grants.RANDOM.fullmatch(ticket):
        abort(400)
    if request.method == "POST" and (not identity or request.headers.get("Origin") != origin):
        abort(403)
    if not identity:
        return redirect(desk_start + "&agent=" + ticket, 303)
    try:
        member = member_key(identity)
        if not member:
            return desk_page(status=403, denied=True)
        data = dict(authorized=True, identity=identity, member=member, tool="agents",
                    agent_endpoint=target + "/mcp")
        owner = agent_grants.digest(member)
        signer = URLSafeTimedSerializer(web.secret_key, salt="agent-grant-v1",
                                        signer_kwargs={"digest_method": hashlib.sha256})
        store = agent_grants.records(os.environ["GMG_MCP_STORAGE"])
        if request.method == "POST":
            try:
                proof = signer.loads(request.form.get("proof", ""), max_age=600)
            except BadData:
                abort(403)
            if proof["session"] != agent_grants.digest(current_desk_cookie()):
                abort(403)
            choice = request.form.get("choice")
            ticket = proof["ticket"]
            if choice == "revoke" and ticket == "manage":
                agent_grants.generation(store, owner, revoke=True)
                return redirect("/api/desk/agents?revoked=1", 303)
            if choice not in ("allow", "deny") or ticket == "manage":
                abort(400)
            if agent_grants.decide(store, ticket, target, identity, member, choice == "allow"):
                # The client callback is validated by the MCP service. The Desk can
                # only return the browser to our fixed first-party service.
                destination = target + "/finish?ticket=" + ticket
                script = "location.replace(document.querySelector('a').href);"
                signature = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
                reply = make_response(f'<html lang="en"><meta charset="utf-8"><title>Returning to your agent</title>'
                                      f'<a href="{destination}">Return to your agent</a><script>{script}</script></html>')
                reply.headers["Content-Security-Policy"] = (
                    f"default-src 'none'; frame-ancestors 'none'; base-uri 'none'; script-src 'sha256-{signature}'")
                return reply
            return desk_page(410, **data, agent_error="This request expired. Start again in your assistant.")
        if ticket != "manage":
            row, _ = agent_grants.pending_request(store, ticket, target)
            if not row:
                return desk_page(410, **data, agent_error="This request expired. Start again in your assistant.")
            data.update(agent_request=row, agent_host=urlsplit(row["return"]).netloc)
        proof = signer.dumps({"session": agent_grants.digest(current_desk_cookie()), "ticket": ticket})
        response = desk_page(**data, agent_proof=proof, revoked=request.args.get("revoked") == "1")
        # Keep Origin on form submissions without disclosing the ticket URL.
        response.headers["Referrer-Policy"] = "origin"
        return response
    except (AzureError, OSError, KeyError, TypeError, ValueError):
        return desk_page(503, agent_error="Please reconnect from your assistant in a few minutes.", tool="agents")


@web.post("/api/desk/full")
def full_desk():
    if request.headers.get("Origin") != origin:
        return "Forbidden", 403
    identity = desk_identity(cipher, current_desk_cookie())
    try:
        if not member_key(identity):
            return desk_page(status=403, denied=True)
        if not classic_enabled:
            return redirect(desk_route, 303)
        response = handoff_page(identity)
        clear_desk_cookie(response)
        return response
    except (AzureError, OSError, TypeError, ValueError):
        return desk_page(status=503, authorized=True, identity=identity, unavailable=True)


@web.route("/api/desk/<any(ask,opportunities,expertise,people):tool>", methods=["GET", "POST"])
def desk_tool(tool):
    if request.method == "POST" and request.headers.get("Origin") != origin:
        return "Forbidden", 403
    identity = desk_identity(cipher, current_desk_cookie())
    if not identity:
        return desk_page(status=401, sign_in=True)
    title = people_title if tool == "people" else tool_labels[tool]
    details = {"tool": tool, "tool_title": title}
    try:
        member = member_key(identity)
        if not member:
            return desk_page(status=403, denied=True)
        from hosted_inference import MODEL_LABEL

        details.update(authorized=True, identity=identity, member=member)
        posting = request.method == "POST"
        request.max_content_length = 24_000
        if tool == "people":
            if posting:
                need = request.form.get("need", "").strip()
                place = request.form.get("place", "").strip()
                if (need.casefold() not in {"ai", "scm"} and not 8 <= len(need) <= 600) or len(place) > 90:
                    return desk_page(status=400, **details, tool_error="Enter AI, SCM or a description of 8 to 600 characters and a location of up to 90 characters.")
                if (request.form.get("place_preset") == "__custom__"
                        and place.casefold() in ("", "anywhere", "कुठेही", "__custom__")):
                    return desk_page(status=400, **details, tool_query=need, people_place=place,
                                     people_custom=True, tool_error="Other location requires a specific place.")
                if place.casefold() in ("anywhere", "कुठेही"):
                    place = ""
                from desk_tools import directory_topic_page, find_people

                details.update(tool_query=need, people_place=place)
                if topic := directory_topic_page(need, place, request.form.get("page", "")):
                    matches, page = topic
                    return desk_page(**details, people_matches=matches, people_page=page)
                matches, engine = find_people(need, place)
                details["people_matches"] = matches
                if matches.ranking == "model" and engine == MODEL_LABEL:
                    details["tool_model"] = engine
                if engine == "pilot allowance reached":
                    details["tool_notice"] = ("The pilot’s AI allowance is used up. This search uses "
                                              "member profiles and saved expertise from the GMG directory.")
                elif engine == "inference paused":
                    details["tool_notice"] = ("AI matching is paused. These results use GMG member profiles "
                                              "and saved expertise.")
        elif tool == "ask":
            if posting:
                question = request.form.get("question", "").strip()
                if not 1 <= len(question) <= 2000:
                    return desk_page(status=400, **details, tool_error="Enter a question of up to 2,000 characters.")
                from desk_tools import ask_gmg, directory_results

                details["tool_query"] = question
                if result := directory_results(question):
                    field, value, cards = result
                    return desk_page(**details, match_field=field, match_value=value,
                                     results=result_page(cards, request.form.get("page", "")))
                answer, engine = ask_gmg(question)
                if engine == MODEL_LABEL:
                    details["tool_model"] = engine
                elif os.environ.get("GMG_FLEX_TOOLS_ENABLED") != "1" and engine != "directory":
                    details["tool_engine"] = engine
                if engine == "pilot allowance reached":
                    details["tool_notice"] = "The pilot’s AI allowance has been reached."
                elif engine == "inference paused":
                    details["tool_notice"] = "AI answers are paused."
                if not answer:
                    if engine == "inference paused":
                        return desk_page(**details)
                    return desk_page(status=503, **details, tool_error="Ask GMG is temporarily unavailable. Try again shortly.")
                details["tool_result"] = answer
        elif tool == "opportunities":
            query = request.form.get("query", "").strip() if posting else ""
            if len(query) > 120:
                return desk_page(status=400, **details, tool_error="Enter up to 120 characters.")
            from desk_tools import opportunities

            details["tool_query"] = query
            details["tool_result"] = opportunities(query)
        else:
            from desk_tools import expertise_form

            expertise = expertise_form(member, request.form.getlist("topics") if posting else None)
            return desk_page(status=422 if expertise.get("error") else 200, **details, expertise=expertise)
        return desk_page(**details)
    except (AzureError, OSError, TypeError, ValueError, KeyError) as error:
        web.logger.warning("GMG Flex %s unavailable (%s)", tool, type(error).__name__)
        if not details.get("authorized"):
            return desk_page(status=503, unavailable=True)
        return desk_page(status=503, **details, tool_error=f"{title} is temporarily unavailable. Try again shortly.")


@web.route(projects_route, defaults={"project_id": None}, methods=["GET", "POST"])
@web.route(projects_route + "/<project_id>", methods=["GET", "POST"])
def desk_projects(project_id):
    if os.getenv("GMG_FLEX_PROJECTS_ENABLED") != "1":
        abort(404)
    if request.method == "POST" and request.headers.get("Origin") != origin:
        abort(403)
    identity = desk_identity(cipher, current_desk_cookie())
    if not identity:
        return desk_page(status=401, sign_in=True)

    from projects import (MAX_ROLES, PROJECT_TASK_STATUSES, ProjectConflict, ProjectError, ProjectForbidden, ProjectNotFound,
                          create_project, get_project, list_projects, update_project)

    try:
        member = member_key(identity)
    except (AzureError, OSError, TypeError, ValueError, KeyError) as error:
        web.logger.warning("GMG Flex Projects membership unavailable (%s)", type(error).__name__)
        return desk_page(status=503, unavailable=True)
    if not member:
        return desk_page(status=403, denied=True)
    if not projects_allowed(member):
        abort(404)
    stewards = os.getenv("GMG_FLEX_PROJECTS_STEWARDS", "").split(",")
    steward = member in {value.strip() for value in stewards if value.strip()}
    details = {"authorized": True, "tool": "projects", "project_steward": steward, "identity": identity, "member": member,
               "max_project_roles": MAX_ROLES, "task_statuses": PROJECT_TASK_STATUSES}
    try:
        if project_id is not None:
            details["project"] = get_project(project_id, member, steward)
            if details["project"] is None:
                return desk_page(status=404, **details, tool_error="This project is unavailable.")
        elif request.method == "GET" or steward:
            details["projects"] = list_projects(member, steward)

        if request.method == "GET":
            return desk_page(**details, tool_notice=project_notices.get(request.args.get("updated")))

        request.max_content_length = 24_000
        form = request.form
        action = form.get("action", "")
        if project_id is None:
            if action != "create":
                abort(400)
            if not steward:
                abort(403)
            roles = []
            for index in range(1, MAX_ROLES + 1):
                title = form.get(f"role_title_{index}", "").strip()
                if title:
                    try:
                        capacity = int(form.get(f"role_capacity_{index}", ""))
                    except ValueError:
                        raise ProjectError("Enter a whole number of volunteers for each role.") from None
                    roles.append((title, capacity))
            project_id = create_project(member, steward, form.get("title", ""), form.get("brief", ""),
                                        form.get("deliverable", ""), form.get("deadline", ""), roles)
        else:
            if action not in project_notices or action == "create":
                abort(400)
            name = identity.get("name")
            update_project(project_id, member, name if isinstance(name, str) and name.strip() else "GMG member",
                           steward, action, form)
        anchor = "work-plan" if action in ("publish_plan", "update_task_status") else None
        return redirect(url_for("desk_projects", project_id=project_id, updated=action, _anchor=anchor), 303)
    except ProjectForbidden as error:
        return desk_page(status=403, **details, tool_error=str(error))
    except ProjectNotFound:
        details.pop("project", None)
        return desk_page(status=404, **details, tool_error="This project is unavailable.")
    except ProjectConflict as error:
        return desk_page(status=409, **details, tool_error=str(error), project_form=request.form)
    except ProjectError as error:
        return desk_page(status=422, **details, tool_error=str(error), project_form=request.form)
    except (AzureError, OSError, TypeError, ValueError, KeyError) as error:
        web.logger.warning("GMG Flex Projects unavailable (%s)", type(error).__name__)
        return desk_page(status=503, **details, tool_error="Projects & Requests is temporarily unavailable. Try again shortly.")


@web.post("/api/desk/logout")
def desk_logout():
    if request.headers.get("Origin") != origin:
        return "Forbidden", 403
    session.clear()
    response = redirect(url_for("desk_signed_out"), 303)
    clear_desk_cookie(response)
    return response


@web.get("/api/desk/signed-out")
def desk_signed_out():
    if desk_identity(cipher, current_desk_cookie()):
        return redirect(desk_route, 303)
    return desk_page(signed_out=True)


def broker_request():
    supplied = request.headers.get("Authorization", "").encode()
    return compare_digest(supplied, b"Bearer " + broker_secret)


@web.post("/api/exchange")
def exchange():
    if not broker_request():
        return "Unauthorized", 401
    body = request.get_json(silent=True)
    code = body.get("code") if isinstance(body, dict) else None
    if not isinstance(code, str) or not relay_code.fullmatch(code):
        return "Unauthorized", 401
    try:
        blob = relay_blob(code)
        data = blob.download_blob(offset=0, length=4097)
        value = data.readall()
        blob.delete_blob(etag=data.properties.etag, match_condition=MatchConditions.IfNotModified)
        if len(value) > 4096:
            return "Unauthorized", 401
        identity = json.loads(value)
        if identity.pop("expires") <= time():
            return "Unauthorized", 401
        return jsonify(identity)
    except (ResourceNotFoundError, ResourceModifiedError, KeyError, TypeError, ValueError):
        return "Unauthorized", 401
    except AzureError:
        return "Unavailable", 503


@web.post("/api/membership")
def membership():
    if not broker_request():
        return "Unauthorized", 401
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return "Invalid membership request", 400
    key = body.get("rosterKey") or roster_lookup_key(body.get("email"), roster_secret)
    if not isinstance(key, str) or not roster_key.fullmatch(key):
        return "Invalid membership request", 400
    try:
        member_id = lookup_member_key(key, roster_secret)
        return jsonify(key=expertise_key(member_id) if member_id else None)
    except (AzureError, OSError, TypeError, ValueError):
        return "Membership unavailable", 503


app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)


@app.function_name("http_app_func")
@app.http_type(http_type="wsgi")
@app.route(route="/{*route}", methods=list(func.HttpMethod))
def http_app_func(req: func.HttpRequest, context: func.Context) -> func.HttpResponse:
    unavailable = False

    def forward(environ, start_response):
        def forward_status(status, headers):
            nonlocal unavailable
            # Azure's WSGI adapter throws on 5xx. Preserve explicit retry responses.
            unavailable = status.startswith("503 ")
            return start_response("200 OK" if unavailable else status, headers)

        return web.wsgi_app(environ, forward_status)

    result = func.WsgiMiddleware(forward).handle(req, context)
    if unavailable:
        return func.HttpResponse(result.get_body(), status_code=503, headers=result.headers,
                                 mimetype=result.mimetype, charset=result.charset)
    return result
