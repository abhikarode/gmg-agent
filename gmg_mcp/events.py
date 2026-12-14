"""Opt-in local MCP event discovery backed by injected synthetic snapshots."""

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
import json
from typing import NotRequired, TypedDict
from zoneinfo import ZoneInfo

from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette

from . import programs as catalog
from .server import tool_error

LIST_EVENTS = "gmg_list_events"
GET_EVENT = "gmg_get_event"
TOOLS = [
    types.Tool(
        name=LIST_EVENTS,
        description="List upcoming events from the synthetic snapshot.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    types.Tool(
        name=GET_EVENT,
        description="Find an event by its stable ID.",
        input_schema={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    ),
]


class EventRecord(TypedDict):
    id: str
    version: int
    title: str
    start: str
    timezone: str
    location: str
    source_url: str
    registration_url: str
    cancelled: NotRequired[bool]


def _normalize(records: Iterable[EventRecord], now: datetime) -> dict[str, dict[str, str]]:
    latest: dict[str, EventRecord] = {}
    for record in records:
        event_id = record["id"]
        if event_id not in latest or record["version"] > latest[event_id]["version"]:
            latest[event_id] = record

    events = {}
    for event_id, record in latest.items():
        if record.get("cancelled", False):
            continue
        start = datetime.fromisoformat(record["start"])
        if start.tzinfo is None:
            raise ValueError("Event start must include a UTC offset")
        public = {
            "id": event_id,
            "title": record["title"],
            "start": start.astimezone(ZoneInfo(record["timezone"])).isoformat(),
            "timezone": record["timezone"],
            "location": record["location"],
            "source_url": record["source_url"],
            "registration_url": record["registration_url"],
            "snapshot_at": now.isoformat(),
        }
        if not all(isinstance(value, str) for value in public.values()):
            raise ValueError("Public event fields must be strings")
        events[event_id] = public
    return events


def create_events_app(
    source: Callable[[], Iterable[EventRecord]],
    clock: Callable[[], datetime],
    *,
    programs: Iterable[catalog.Program] | None = None,
) -> Starlette:
    """Refresh on each tool call using a synchronous local source and an aware UTC clock.

    Higher integer versions win within each snapshot. A failed refresh retains the
    previous normalized snapshot, including its original load timestamp.
    """
    snapshot = None
    records = tuple(programs) if programs is not None else None
    tools = TOOLS if records is None else [*TOOLS, *catalog.TOOLS]

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params):
        nonlocal snapshot
        arguments = params.arguments or {}
        if records is not None and params.name in (catalog.FIND, catalog.GET):
            return catalog.program_result(records, params.name, arguments)
        if params.name == LIST_EVENTS:
            if arguments:
                return tool_error("INVALID_ARGUMENTS")
        elif params.name == GET_EVENT:
            if arguments.keys() != {"id"} or not isinstance(arguments["id"], str):
                return tool_error("INVALID_ARGUMENTS")
        else:
            raise MCPError(types.INVALID_PARAMS, "Unknown tool")

        now = clock().astimezone(timezone.utc)
        stale = False
        try:
            snapshot = _normalize(source(), now)
        except Exception:
            if snapshot is None:
                return tool_error("EVENT_SOURCE_UNAVAILABLE")
            stale = True

        if params.name == GET_EVENT:
            payload = {"event": snapshot.get(arguments["id"]), "stale": stale}
        else:
            upcoming = []
            for event in snapshot.values():
                start = datetime.fromisoformat(event["start"])
                if start >= now:
                    upcoming.append((start, event["id"], event))
            payload = {"events": [event for _, _, event in sorted(upcoming)], "stale": stale}

        return types.CallToolResult(
            is_error=False,
            structured_content=payload,
            content=[types.TextContent(text=json.dumps(payload, ensure_ascii=False))],
        )

    server = Server("gmg-mcp-events", version="1.0.0", on_list_tools=list_tools, on_call_tool=call_tool)
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
    )
