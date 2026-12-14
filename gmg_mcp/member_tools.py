"""Read-only MCP projections for an authorized member and an injected directory."""

from collections.abc import Callable, Iterable
from functools import cached_property
import json
from urllib.parse import unquote

from mcp import types

from member_enrichment import linkedin_path, normalize, public_work_text
from people_match import PLACE_ALIASES, PeopleIndex
from .responses import tool_error

FIND_MEMBER = "gmg_find_member"
FIND_EXPERTISE = "gmg_find_expertise"
LIMIT = 5
MEMBER_TOOLS = (
    types.Tool(
        name=FIND_MEMBER,
        description="Find up to five visible members by full name. Partial names do not match.",
        annotations=types.ToolAnnotations(read_only_hint=True),
        input_schema={
            "type": "object", "additionalProperties": False, "required": ["name"],
            "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 120}},
        },
    ),
    types.Tool(
        name=FIND_EXPERTISE,
        annotations=types.ToolAnnotations(read_only_hint=True),
        description=(
            "Find up to five members matching professional skills in English or Marathi. "
            "For example, artificial intelligence or हिशेब. Optionally restrict by city or Bay Area."
        ),
        input_schema={
            "type": "object", "additionalProperties": False, "required": ["need"],
            "properties": {
                "need": {"type": "string", "minLength": 1, "maxLength": 500},
                "location": {"type": "string", "maxLength": 90},
            },
        },
    ),
)


def _card(row: dict) -> dict[str, str]:
    work = row.get("work_experiences")
    primary = work[0] if isinstance(work, list) and work and isinstance(work[0], dict) else {}
    location = (public_work_text(row.get(key)) for key in ("current-city", "current-state", "current-country"))
    card = {
        "name": public_work_text(row.get("name")),
        "organization": public_work_text(primary.get("company")),
        "role": public_work_text(primary.get("designation")),
        "location": ", ".join(filter(None, location)),
    }
    path = linkedin_path(row.get("profile_url_linkedin"))
    # Reject encoded separators and dot segments before constructing a canonical URL.
    if path and len(path) <= 300 and all(
        segment and segment not in {".", ".."} and segment.isprintable()
        and not any(char in segment for char in "/\\?#%@")
        for segment in map(unquote, path.split("/"))
    ):
        card["linkedin"] = f"https://www.linkedin.com/{path}"
    return card


class MemberDirectory:
    """One visible snapshot. Callers may reuse it only while that snapshot is current."""

    def __init__(self, rows: Iterable[dict]):
        self._rows = [
            row for row in rows
            if isinstance(row, dict) and row.get("visible_to_members") is True
            and public_work_text(row.get("name"))
        ]

    def find_member(self, name: str) -> list[dict[str, str]]:
        query = normalize(name)
        matches = [_card(row) for row in self._rows if normalize(row["name"]) == query]
        fields = ("name", "organization", "role", "location", "linkedin")
        matches.sort(key=lambda card: tuple(card.get(field, "") for field in fields))
        return matches[:LIMIT]

    @cached_property
    def _index(self) -> PeopleIndex:
        # PeopleIndex returns display names, not source row IDs. Use an internal
        # ordinal to project the exact row that matched, even for namesakes.
        fields = (
            "current-city", "current-state", "current-country", "Specialization",
            "work_experiences", "_gmg_member_expertise", "_gmg_linkedin_work",
            "_gmg_linkedin_profile_summary", "_gmg_professional_evidence",
        )
        entries = []
        for i, row in enumerate(self._rows):
            entry = {key: row[key] for key in fields if key in row}
            entry["name"] = str(i)
            entries.append(entry)
        return PeopleIndex(entries)

    def find_expertise(self, need: str, location: str) -> list[dict[str, str]]:
        place = normalize(location)
        place = next((city for city, aliases in PLACE_ALIASES.items() if place in aliases), place)
        result = self._index.suggest(need, place, "directory")
        return [_card(self._rows[int(match.name)]) for match in result.members[:LIMIT]]


DirectoryReader = Callable[[], Iterable[dict] | MemberDirectory]


def member_result(name: str, arguments: dict, directory: DirectoryReader) -> types.CallToolResult:
    """Run a lookup only after the caller has verified current membership."""
    if not isinstance(arguments, dict):
        return tool_error("INVALID_ARGUMENTS")
    if name == FIND_MEMBER and arguments.keys() == {"name"}:
        query = arguments["name"]
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 120:
            return tool_error("INVALID_ARGUMENTS")
    elif name == FIND_EXPERTISE and arguments.keys() <= {"need", "location"}:
        query, location = arguments.get("need"), arguments.get("location", "")
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            return tool_error("INVALID_ARGUMENTS")
        if not isinstance(location, str) or len(location) > 90:
            return tool_error("INVALID_ARGUMENTS")
    else:
        return tool_error("INVALID_ARGUMENTS")
    try:
        data = directory()
        snapshot = data if isinstance(data, MemberDirectory) else MemberDirectory(data)
        members = (snapshot.find_member(query) if name == FIND_MEMBER
                   else snapshot.find_expertise(query, location))
    except Exception:
        # A reader or malformed record may include private data in its exception.
        return tool_error("DIRECTORY_UNAVAILABLE")
    payload = {"ranking": "directory", "members": members}
    return types.CallToolResult(
        is_error=False,
        structured_content=payload,
        content=[types.TextContent(text=json.dumps(payload, ensure_ascii=False))],
    )


def with_member_tools(list_tools, call_tool, has_member_access, directory: DirectoryReader | None):
    """Compose the directory with the existing fixture and partner handlers."""
    async def discover(ctx, params):
        result = await list_tools(ctx, params)
        if directory is not None and has_member_access():
            result.tools.extend(MEMBER_TOOLS)
        return result

    async def invoke(ctx, params):
        if params.name not in {tool.name for tool in MEMBER_TOOLS}:
            return await call_tool(ctx, params)
        if directory is None or not has_member_access():
            return tool_error("ACCESS_DENIED")
        return member_result(params.name, params.arguments or {}, directory)

    return discover, invoke
