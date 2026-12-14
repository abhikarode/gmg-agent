"""MCP authorization code provider. Client registration never confers roster access."""

import asyncio
from datetime import datetime, timezone
from contextvars import ContextVar
import secrets
from time import time
from urllib.parse import urlencode

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizeError, RefreshToken, RegistrationError, TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import PlainTextResponse, RedirectResponse

from agent_grants import RANDOM, SCOPE, digest, safe_return

browser_binding = ContextVar("gmg_binding", default=None)
COOKIE = "__Host-gmg-agent"
ACCESS_TTL = 3600
GRANT_TTL = 7 * 86400


def reserve(store, bucket, limit, period=None):
    """Reserve once per operation. False means exhausted, None means write contention."""
    period = period or datetime.now(timezone.utc).date().isoformat()
    name = "limits/" + period + "/" + bucket
    for _ in range(5):
        data, etag = store.get(name)
        count = data["count"] if data else 0
        if count >= limit:
            return False
        if store.put(name, {"count": count + 1}, etag):
            return True
    return None


class Provider:
    def __init__(self, origin, desk, consent, tokens, membership):
        self.origin = origin
        self.resource = origin + "/mcp"
        self.desk = desk
        self.consent = consent
        self.tokens = tokens
        self.membership = membership

    async def register_client(self, client_info):
        urls = client_info.redirect_uris
        if not urls or len(urls) > 5 or not all(safe_return(str(uri)) for uri in urls):
            raise RegistrationError("invalid_redirect_uri", "Use HTTPS or a local loopback callback.")
        if client_info.scope != SCOPE or len(client_info.client_name or "") > 90:
            raise RegistrationError("invalid_client_metadata", "Use the read-only member scope.")
        if not await asyncio.to_thread(reserve, self.tokens, "registration", 200):
            raise RegistrationError("invalid_client_metadata", "Daily registration limit reached.")
        data = client_info.model_dump(mode="json")
        if not await asyncio.to_thread(self.tokens.put, "clients/" + digest(client_info.client_id), data):
            raise RegistrationError("invalid_client_metadata")

    async def get_client(self, client_id):
        if not client_id or len(client_id) > 128:
            return None
        row, _ = await asyncio.to_thread(self.tokens.get, "clients/" + digest(client_id))
        if row and row["client_id_issued_at"] + 30 * 86400 > time():
            return OAuthClientInformationFull.model_validate(row)
        return None

    async def authorize(self, client, params):
        if params.resource not in (None, self.resource):
            raise AuthorizeError("invalid_target")
        if params.scopes not in (None, [SCOPE]) or client.scope != SCOPE:
            raise AuthorizeError("invalid_scope")
        if not RANDOM.fullmatch(params.code_challenge) or len(params.state or "") > 1024:
            raise AuthorizeError("invalid_request")
        if not await asyncio.to_thread(reserve, self.tokens, "authorization", 500):
            raise AuthorizeError("temporarily_unavailable")
        ticket, binding = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        row = {"client": client.client_id, "name": client.client_name or "Unnamed application",
               "return": str(params.redirect_uri), "explicit": params.redirect_uri_provided_explicitly,
               "challenge": params.code_challenge, "state": params.state, "aud": self.resource,
               "expires": int(time()) + 600, "binding": digest(binding)}
        if not await asyncio.to_thread(self.consent.put, "requests/" + digest(ticket), row):
            raise AuthorizeError("temporarily_unavailable")
        # The ASGI response middleware consumes the binding before sending this
        # redirect, so only the initiating browser can finish the Desk handoff.
        browser_binding.set(binding)
        return self.desk + "/api/desk/agents?ticket=" + ticket

    def finish(self, request):
        ticket = request.query_params.get("ticket", "")
        binding = request.cookies.get(COOKIE, "")
        fail = PlainTextResponse("This request expired. Reconnect from your agent in this browser.", 400)
        if not RANDOM.fullmatch(ticket) or not RANDOM.fullmatch(binding):
            return fail
        name = "requests/" + digest(ticket)
        row, etag = self.consent.get(name)
        if (not row or row["expires"] <= time() or row["aud"] != self.resource or
                row.get("decision") not in {"allow", "deny"} or not safe_return(row["return"]) or
                not secrets.compare_digest(row["binding"], digest(binding)) or
                not self.consent.consume(name, etag)):
            return fail
        params = {"iss": self.origin}
        if row["state"] is not None:
            params["state"] = row["state"]
        if row["decision"] == "allow" and self._active(row):
            params["code"] = self._save("codes", {**row, "until": int(time()) + GRANT_TTL}, 90)
        else:
            params["error"] = "access_denied"
        separator = "&" if "?" in row["return"] else "?"
        response = RedirectResponse(row["return"] + separator + urlencode(params), 303)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="lax")
        return response

    def _active(self, row):
        current, _ = self.consent.get("members/" + row["owner"])
        return (row["aud"] == self.resource and current and current["generation"] == row["generation"]
                and self.membership(row["key"], row["owner"]))

    def _save(self, kind, row, ttl):
        key = secrets.token_urlsafe(32)
        if not self.tokens.put(kind + "/" + digest(key), {**row, "expires": int(time()) + ttl}):
            raise ValueError("Cannot issue grant")
        return key

    def _get(self, kind, key, client=None, consume=False):
        if not RANDOM.fullmatch(key):
            return None
        path = kind + "/" + digest(key)
        row, etag = self.tokens.get(path)
        if (not row or row["expires"] <= time() or row["until"] <= time() or row["aud"] != self.resource
                or (client and row["client"] != client.client_id)):
            return None
        if consume and not self.tokens.consume(path, etag):
            return None
        return row

    async def load_authorization_code(self, client, authorization_code):
        row = await asyncio.to_thread(self._get, "codes", authorization_code, client)
        if row:
            return AuthorizationCode(code=authorization_code, client_id=row["client"], scopes=[SCOPE],
                                     expires_at=row["expires"], code_challenge=row["challenge"],
                                     redirect_uri=row["return"], redirect_uri_provided_explicitly=row["explicit"],
                                     resource=self.resource, subject=row["owner"])

    def _issue(self, kind, key, client):
        row = self._get(kind, key, client, True)
        if not row or not self._active(row):
            raise TokenError("invalid_grant")
        grant = {k: row[k] for k in ("client", "key", "owner", "aud", "generation", "until")}
        ttl = min(ACCESS_TTL, row["until"] - int(time()))
        access = self._save("access", grant, ttl)
        refresh = None
        if "refresh_token" in client.grant_types:
            refresh = self._save("refresh", grant, row["until"] - int(time()))
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ttl,
                          refresh_token=refresh, scope=SCOPE)

    async def exchange_authorization_code(self, client, authorization_code):
        return await asyncio.to_thread(self._issue, "codes", authorization_code.code, client)

    async def load_refresh_token(self, client, refresh_token):
        row = await asyncio.to_thread(self._get, "refresh", refresh_token, client)
        if row:
            return RefreshToken(token=refresh_token, client_id=row["client"], scopes=[SCOPE],
                                expires_at=row["expires"], resource=self.resource, subject=row["owner"])

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        if scopes != [SCOPE]:
            raise TokenError("invalid_scope")
        return await asyncio.to_thread(self._issue, "refresh", refresh_token.token, client)

    async def load_access_token(self, token):
        row = await asyncio.to_thread(self._get, "access", token)
        if row and await asyncio.to_thread(self._active, row):
            return AccessToken(token=token, client_id=row["client"], scopes=[SCOPE],
                               expires_at=row["expires"], resource=self.resource,
                               subject=row["owner"], claims={"iss": self.origin})

    verify_token = load_access_token

    async def revoke_token(self, token):
        kind = "refresh" if isinstance(token, RefreshToken) else "access"
        await asyncio.to_thread(self._get, kind, token.token, None, True)
