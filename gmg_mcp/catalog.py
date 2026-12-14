"""Read-only hosted catalog. See docs/mcp-sources.md for coverage and freshness."""

from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from http.client import HTTPException, HTTPSConnection
import json
import re
from threading import Lock

from mcp import types

from .responses import tool_error

LANDING_HOST = "green-river-01309971e.5.azurestaticapps.net"
CALENDAR_URL = "https://www.garjemarathi.com/events?cat=all"
MAX_BYTES = 64 * 1024
REVIEW_DATE = date(2026, 12, 14)

LIST_EVENTS = "gmg_list_events"
GET_EVENT = "gmg_get_event"
FIND_PROGRAMS = "gmg_find_programs"
GET_PROGRAM = "gmg_get_program"


def _tool(name, description, properties, required=()):
    return types.Tool(
        name=name, description=description,
        annotations=types.ToolAnnotations(read_only_hint=True),
        input_schema={
            "type": "object", "properties": properties, "additionalProperties": False,
            "required": list(required),
        },
    )


_STRING = {"type": "string", "minLength": 1, "maxLength": 80}
CATALOG_TOOLS = (
    _tool(LIST_EVENTS, "List up to three upcoming events from GMG's weekly landing page. "
          "Check stale and confirm times on the official page.", {}),
    _tool(GET_EVENT, "Look up an upcoming listing by its numeric event ID.",
          {"id": {"type": "string", "pattern": "^[0-9]{1,12}$"}}, ("id",)),
    _tool(FIND_PROGRAMS, "Find GMG programs by subject or audience, or list all with no arguments. "
          "Use official links to confirm eligibility and enrollment.",
          {"query": _STRING, "audience": _STRING}),
    _tool(GET_PROGRAM, "Get a reviewed GMG program and its official next step by ID.",
          {"id": _STRING}, ("id",)),
)

# This is a reviewed public catalog, separate from the local synthetic app.
_PROGRAMS = (
    {
        "id": "ewc", "title": "Each Woman Champion", "audience": "entrepreneur",
        "description": "Business skills and mentoring for women starting or growing a business.",
        "geography": "Maharashtra, India",
        "eligibility": "The pilot describes local screening for aspiring and existing women entrepreneurs.",
        "source_url": "https://ewc.garjemarathi.com/",
        "handoff_url": "https://ewc.garjemarathi.com/#contact",
        "aliases": "उद्योजिका महिला उद्योग entrepreneurship",
    },
    {
        "id": "vcat", "title": "Venture Catalyst", "audience": "entrepreneur",
        "description": "Early-stage founders can get help with product-market fit, pitches and fundraising.",
        "geography": "unknown", "eligibility": "unknown",
        "source_url": "https://vcat.garjemarathi.com/",
        "handoff_url": "https://vcat.garjemarathi.com/home/startups",
        "aliases": "startup funding founders स्टार्टअप उद्योजक entrepreneurship",
    },
    {
        "id": "innovation", "title": "Innovation Academy", "audience": "learners",
        "description": "GMG's academy focuses on practical skills, careers and innovation.",
        "geography": "unknown", "eligibility": "unknown",
        "source_url": "https://garjemarathi.com/page/faculty%20mission%20and%20purpose-1826",
        "handoff_url": None,
        "aliases": "gmgia student professional working-professional students working-professionals विद्यार्थी व्यावसायिक",
    },
)


def _programs(name, args, now):
    if name == GET_PROGRAM:
        if args.keys() != {"id"}:
            return tool_error("INVALID_ARGUMENTS")
    elif not args.keys() <= {"query", "audience"}:
        return tool_error("INVALID_ARGUMENTS")
    if any(not isinstance(v, str) or not v.strip() or len(v) > 80 for v in args.values()):
        return tool_error("INVALID_ARGUMENTS")
    query = args.get("query", "").strip().casefold()
    audience = args.get("audience", "").strip().casefold()
    records = []
    for item in _PROGRAMS:
        if name == GET_PROGRAM and item["id"] != args["id"].strip():
            continue
        if audience and audience != item["audience"] and audience not in item["aliases"].split():
            continue
        fields = ("id", "title", "audience", "description", "aliases", "geography")
        if query and not any(query in item[k].casefold() for k in fields if item[k] != "unknown"):
            continue
        records.append({**{k: v for k, v in item.items() if k != "aliases"}, "enrollment": "unknown"})
    return _success({
        "review_date": REVIEW_DATE.isoformat(),
        "stale": (now.date() - REVIEW_DATE).days > 90,
        "empty": not records,
        **({"program": records[0] if records else None} if name == GET_PROGRAM else {"programs": records}),
    })


# Match only the generated landing/public-events.mjs projection. In particular,
# the separately curated program promotion and news cards are not events.
_EVENT_ROW = re.compile(
    r'<li data-until="(?P<until>[0-9T:.\-]+Z)">\s*'
    r'<time datetime="(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})">[^<]*</time>\s*'
    r'<a class="text-link" href="https://www\.garjemarathi\.com/events/(?P<id>[0-9]{1,12})"'
    r'(?: lang="mr")?>(?P<title>[^<]+)</a>\s*</li>\s*'
)


def _parse_events(html):
    _, heading, rest = html.partition("<h3>Upcoming on the GMG calendar</h3>")
    section, footer, _ = rest.partition(f'<a class="updates text-link" href="{CALENDAR_URL}">')
    if not heading or not footer:
        raise ValueError("Unrecognized calendar section")
    section = section.strip()
    if section == "<p>No upcoming events are currently listed on the calendar.</p>":
        return []
    listing = re.fullmatch(r'<ul class="news-list">\s*(.*?)</ul>', section, flags=re.S)
    if not listing:
        raise ValueError("Unrecognized calendar list")
    content = listing[1]
    rows = {}
    position = 0
    while position < len(content):
        match = _EVENT_ROW.match(content, position)
        if not match:
            raise ValueError("Unrecognized event")
        position = match.end()
        event_id = match["id"]
        title = " ".join(unescape(match["title"]).split())
        if not title or len(title) > 300 or not title.isprintable():
            raise ValueError("Invalid event title")
        until = datetime.fromisoformat(match["until"])
        if until.tzinfo is None:
            raise ValueError("Missing offset")
        rows[event_id] = (until, {
            "id": event_id, "title": title, "date": date.fromisoformat(match["date"]).isoformat(),
            "listing_until_utc": until.isoformat(), "timezone": None, "location": None,
            "registration_url": None, "source_url": f"https://www.garjemarathi.com/events/{event_id}",
        })
    if not rows:
        raise ValueError("Missing event rows")
    return sorted(rows.values(), key=lambda pair: (pair[0], pair[1]["id"]))


def _fetch():
    # No redirects, cookies or user-controlled request components.
    connection = HTTPSConnection(LANDING_HOST, timeout=4)
    try:
        connection.request("GET", "/", headers={"Accept": "text/html"})
        with connection.getresponse() as response:
            if response.status != 200 or response.headers.get_content_type() != "text/html":
                raise ValueError("Unexpected landing response")
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise ValueError("Oversized landing response")
            modified = response.headers.get("Last-Modified")
            timestamp = parsedate_to_datetime(modified) if modified else None
            return body.decode("utf-8"), timestamp
    finally:
        connection.close()


class _Calendar:
    def __init__(self):
        self._lock = Lock()
        self._expires = None
        self._snapshot = None
        self._failed = False

    def read(self, now):
        with self._lock:
            if self._expires is None or now >= self._expires:
                try:
                    html, modified = _fetch()
                    rows = _parse_events(html)
                    if modified and (modified.tzinfo is None or modified > now):
                        modified = None
                    self._snapshot = rows, modified, now
                    self._expires = now + timedelta(minutes=15)
                    self._failed = False
                except (OSError, HTTPException, ValueError, TypeError, OverflowError):
                    self._expires = now + timedelta(minutes=1)
                    self._failed = True
            if self._snapshot is None:
                return None
            rows, modified, fetched = self._snapshot
            if now - fetched > timedelta(days=1):
                return None
            return {
                "source_url": CALENDAR_URL,
                "snapshot_at": modified.isoformat() if modified else None,
                "fetched_at": fetched.isoformat(),
                "stale": self._failed or modified is None or now - modified > timedelta(days=8),
                "events": [row for until, row in rows if until > now][:3],
            }


_CALENDAR = _Calendar()


def _success(payload):
    return types.CallToolResult(
        is_error=False, structured_content=payload,
        content=[types.TextContent(text=json.dumps(payload, ensure_ascii=False))],
    )


def catalog_result(name: str, arguments: dict) -> types.CallToolResult:
    """Look up approved public catalog data after the caller has authorized access."""
    now = datetime.now(timezone.utc)
    if not isinstance(arguments, dict):
        return tool_error("INVALID_ARGUMENTS")
    if name in (FIND_PROGRAMS, GET_PROGRAM):
        return _programs(name, arguments, now)
    if name == GET_EVENT:
        if (arguments.keys() != {"id"} or not isinstance(arguments["id"], str)
                or not re.fullmatch("[0-9]{1,12}", arguments["id"])):
            return tool_error("INVALID_ARGUMENTS")
    elif name != LIST_EVENTS or arguments:
        return tool_error("INVALID_ARGUMENTS")
    payload = _CALENDAR.read(now)
    if payload is None:
        return tool_error("EVENT_SOURCE_UNAVAILABLE")
    if name == GET_EVENT:
        payload["event"] = next((item for item in payload.pop("events") if item["id"] == arguments["id"]), None)
        payload["empty"] = payload["event"] is None
    else:
        payload["empty"] = not payload["events"]
    return _success(payload)
