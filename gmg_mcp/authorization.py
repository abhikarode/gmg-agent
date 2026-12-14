"""Local MCP resource server backed by an injected synthetic bearer lookup."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from time import time

from mcp import types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from pydantic import AnyHttpUrl
from starlette.applications import Starlette

from .usage import PARTNER_TOOL_NAME, USAGE_TOOL_NAME, PartnerUsage

RESOURCE = "http://127.0.0.1:8766/mcp"
ISSUER = "https://issuer.example.org/"
READ_SCOPE = "gmg:mcp:read"
_PARTNER_SCOPES = frozenset({READ_SCOPE, "gmg:partner:read"})
_MEMBER_SCOPES = frozenset({READ_SCOPE, "gmg:member:read"})
_MEMBER_TOOL = types.Tool(
    name="gmg_member_fixture",
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
)
_PARTNER_TOOL = types.Tool(name=PARTNER_TOOL_NAME, input_schema=_MEMBER_TOOL.input_schema)
_USAGE_TOOL = types.Tool(name=USAGE_TOOL_NAME, input_schema=_MEMBER_TOOL.input_schema)
_PARTNER_FIXTURE = {"fixture_id": "partner-demo"}
_MEMBER_FIXTURE = {"schema_version": 1, "fixture_id": "member-demo", "visibility": "members"}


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


def create_protected_app(
    lookup: Callable[[str], TokenRecord | None],
    *,
    directory=None,
    roster: Mapping[str, bool] | None = None,
    usage: PartnerUsage | None = None,
    introductions=None,
) -> Starlette:
    """Create the local ASGI app with synthetic member and partner access."""
    def has_member_access() -> bool:
        token = get_access_token()
        return (
            roster is not None
            and token is not None
            and token.subject is not None
            and (token.claims or {}).get("principal_kind") == "member"
            and _MEMBER_SCOPES.issubset(token.scopes)
            and roster.get(token.subject) is True
        )

    def partner_subject() -> str | None:
        token = get_access_token()
        if (
            token is not None
            and token.subject is not None
            and (token.claims or {}).get("principal_kind") == "partner"
            and _PARTNER_SCOPES.issubset(token.scopes)
        ):
            return token.subject
        return None

    async def list_tools(ctx, params):
        tools = []
        if has_member_access():
            tools.append(_MEMBER_TOOL)
            if introductions is not None:
                tools.extend(introductions.tools)
        if usage is not None and (subject := partner_subject()) is not None:
            visible = usage.visible_tools(subject)
            tools.extend(tool for tool in (_PARTNER_TOOL, _USAGE_TOOL) if tool.name in visible)
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params):
        if params.name == PARTNER_TOOL_NAME or (
            params.name == USAGE_TOOL_NAME and usage is not None and usage.entitlements is not None
        ):
            result = "ACCESS_DENIED"
            if usage is not None and (subject := partner_subject()) is not None:
                if params.name == USAGE_TOOL_NAME:
                    result = usage.read_usage(subject, has_arguments=bool(params.arguments))
                elif (tenant := usage.tenant_for(subject)) is not None:
                    result = usage.record_call(tenant, subject=subject, has_arguments=bool(params.arguments))
                    if result == "SUCCESS":
                        result = _PARTNER_FIXTURE
            if isinstance(result, str):
                return types.CallToolResult(is_error=True, content=[types.TextContent(text=result)])
            return types.CallToolResult(
                is_error=False, structured_content=result,
                content=[types.TextContent(text=json.dumps(result))],
            )
        if introductions is not None and params.name in introductions.names:
            if not has_member_access():
                return types.CallToolResult(is_error=True, content=[types.TextContent(text="ACCESS_DENIED")])
            return introductions.call(get_access_token().subject, params.name, params.arguments or {})
        if params.name != _MEMBER_TOOL.name:
            raise MCPError(types.INVALID_PARAMS, "Unknown tool")
        if not has_member_access():
            return types.CallToolResult(is_error=True, content=[types.TextContent(text="ACCESS_DENIED")])
        if params.arguments:
            return types.CallToolResult(is_error=True, content=[types.TextContent(text="INVALID_ARGUMENTS")])
        return types.CallToolResult(
            is_error=False,
            structured_content=_MEMBER_FIXTURE,
            content=[types.TextContent(text=json.dumps(_MEMBER_FIXTURE))],
        )

    from .member_tools import with_member_tools

    list_tools, call_tool = with_member_tools(list_tools, call_tool, has_member_access, directory)
    server = Server(
        "gmg-mcp-protected", version="1.0.0", on_list_tools=list_tools, on_call_tool=call_tool,
    )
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
