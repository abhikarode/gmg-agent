"""Shared MCP error and health responses."""

from mcp import types
from starlette.responses import JSONResponse


def tool_error(message):
    return types.CallToolResult(is_error=True, content=[types.TextContent(text=message)])


async def healthz(request):
    return JSONResponse({"status": "ok"})
