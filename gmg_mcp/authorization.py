"""Local MCP resource server backed by an injected synthetic bearer lookup."""

from collections.abc import Callable
from dataclasses import dataclass
from time import time

from mcp import types
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.lowlevel import Server
from pydantic import AnyHttpUrl
from starlette.applications import Starlette

RESOURCE = "http://127.0.0.1:8766/mcp"
ISSUER = "https://issuer.example.org/"
READ_SCOPE = "gmg:mcp:read"


@dataclass(frozen=True)
class TokenRecord:
    issuer: str
    audience: str
    expires_at: int | None
    scopes: tuple[str, ...]
    subject: str
    principal_kind: str


class _LookupVerifier:
    def __init__(self, lookup: Callable[[str], TokenRecord | None]) -> None:
        self.lookup = lookup

    async def verify_token(self, token: str) -> AccessToken | None:
        record = self.lookup(token)
        if (
            record is None
            or record.issuer != ISSUER
            or record.audience != RESOURCE
            or record.expires_at is None
            or record.expires_at <= time()
        ):
            return None

        return AccessToken(
            token=token,
            client_id=record.subject,
            scopes=list(record.scopes),
            expires_at=record.expires_at,
            resource=record.audience,
            subject=record.subject,
            claims={"iss": record.issuer, "principal_kind": record.principal_kind},
        )


async def _list_tools(ctx, params):
    return types.ListToolsResult(tools=[])


def create_protected_app(lookup: Callable[[str], TokenRecord | None]) -> Starlette:
    """Create the local ASGI app. The lookup returns None for unknown or revoked bearers."""
    server = Server("gmg-mcp-protected", version="1.0.0", on_list_tools=_list_tools)
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(ISSUER),
            resource_server_url=AnyHttpUrl(RESOURCE),
            required_scopes=[READ_SCOPE],
            validate_token_resource=False,  # The lookup verifier checks the exact audience.
        ),
        token_verifier=_LookupVerifier(lookup),
    )
