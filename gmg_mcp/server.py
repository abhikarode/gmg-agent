"""Serve versioned synthetic fixtures over local MCP Streamable HTTP."""

import json

from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from starlette.responses import JSONResponse
from starlette.routing import Route

TOOL_NAME = "gmg_fixture_lookup"
RESULT_LIMIT_BYTES = 1024

COMMUNITY_DEMO = {
    "schema_version": 1,
    "id": "community-demo",
    "title": "Fixture workshop",
    "summary": "Synthetic GMG workshop record.",
    "source_url": "https://example.org/gmg-mcp/fixtures/community-demo",
    "as_of": "2026-01-15T00:00:00Z",
}
OVERSIZED_DEMO = {
    **COMMUNITY_DEMO,
    "id": "oversized-demo",
    "summary": "x" * 1500,
    "source_url": "https://example.org/gmg-mcp/fixtures/oversized-demo",
}
FIXTURES = {fixture["id"]: fixture for fixture in (COMMUNITY_DEMO, OVERSIZED_DEMO)}

TOOL = types.Tool(
    name=TOOL_NAME,
    input_schema={
        "type": "object",
        "properties": {"fixture_id": {"type": "string", "enum": list(FIXTURES)}},
        "required": ["fixture_id"],
        "additionalProperties": False,
    },
    output_schema={
        "type": "object",
        "properties": {
            "schema_version": {"type": "integer", "const": 1},
            "id": {"type": "string"},
            "title": {"type": "string"},
            "summary": {"type": "string"},
            "source_url": {"type": "string"},
            "as_of": {"type": "string"},
        },
        "required": list(COMMUNITY_DEMO),
        "additionalProperties": False,
    },
)


async def list_tools(ctx, params):
    return types.ListToolsResult(tools=[TOOL])


def tool_error(message):
    return types.CallToolResult(is_error=True, content=[types.TextContent(text=message)])


async def call_tool(ctx, params):
    if params.name != TOOL_NAME:
        raise MCPError(types.INVALID_PARAMS, "Unknown tool")

    arguments = params.arguments or {}
    fixture_id = arguments.get("fixture_id")
    if arguments.keys() != {"fixture_id"} or not isinstance(fixture_id, str) or fixture_id not in FIXTURES:
        return tool_error("INVALID_ARGUMENTS")

    fixture = FIXTURES[fixture_id]
    payload = json.dumps(fixture, ensure_ascii=False, separators=(",", ":"))
    if len(payload.encode("utf-8")) > RESULT_LIMIT_BYTES:
        return tool_error("RESULT_TOO_LARGE")

    return types.CallToolResult(
        is_error=False,
        structured_content=fixture,
        content=[types.TextContent(text=payload)],
    )


async def healthz(request):
    return JSONResponse({"status": "ok"})


server = Server("gmg-mcp", version="1.0.0", on_list_tools=list_tools, on_call_tool=call_tool)
app = server.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    custom_starlette_routes=[Route("/healthz", healthz, methods=["GET"])],
)
