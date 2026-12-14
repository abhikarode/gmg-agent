"""Read-only MCP projections for an authorized member and an injected directory."""

from collections.abc import Callable, Iterable
from functools import cached_property
import json
import re
from urllib.parse import unquote

from mcp import types

from member_enrichment import directory_work, linkedin_path, normalize, public_work_text
from people_match import PLACE_ALIASES, PeopleIndex
from .responses import tool_error

FIND_MEMBER = "gmg_find_member"
FIND_EXPERTISE = "gmg_find_expertise"
PAGE_SIZE = 10
PAGE_SUFFIX = re.compile(r"\s*\[page ([0-9]{1,6})\]\s*\Z", re.IGNORECASE)
PAGE = {"type": "integer", "minimum": 1, "maximum": 100000, "default": 1,
        "description": "Page number. Use next_page with unchanged search terms only when the user asks for more."}
MEMBER_TOOLS = (
    types.Tool(
        name=FIND_MEMBER,
        description="Search visible GMG website profiles and LinkedIn contacts by exact full name. "
                    "Ten results per page. Report total and distinguish contacts from website profiles.",
        annotations=types.ToolAnnotations(read_only_hint=True),
        input_schema={
            "type": "object", "additionalProperties": False, "required": ["name"],
            "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 120}, "page": PAGE},
        },
    ),
    types.Tool(
        name=FIND_EXPERTISE,
        annotations=types.ToolAnnotations(read_only_hint=True),
        description=(
            "Search GMG website profiles and LinkedIn contacts for professional skills in English or Marathi. "
            "Use the skill as need and pass a city or Bay Area as location. Ten results per page. "
            "Report total, distinguish related matches and offer next_page. Location requires a recorded city. "
            "These matches are evidence in the directory, never a count of all experts."
        ),
        input_schema={
            "type": "object", "additionalProperties": False, "required": ["need"],
            "properties": {
                "need": {"type": "string", "minLength": 1, "maxLength": 500},
                "location": {"type": "string", "maxLength": 90},
                "page": PAGE,
            },
        },
    ),
)


def _card(row: dict) -> dict[str, str]:
    primary = directory_work(row)
    location = (public_work_text(row.get(key)) for key in ("current-city", "current-state", "current-country"))
    card = {
        "name": public_work_text(row.get("name")),
        "source": "LinkedIn contact" if row.get("_gmg_connection_source") else "GMG website",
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
        return matches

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

    def find_expertise(self, need: str, location: str, start: int) -> tuple[list[dict], int, str]:
        place = normalize(location)
        place = next((city for city, aliases in PLACE_ALIASES.items() if place in aliases), place)
        if place in {"anywhere", "कुठेही"}:
            place = ""
        place, matches = self._index.directory_candidates(need, place)
        cards = []
        for match in matches[start:start + PAGE_SIZE]:
            row = self._rows[int(match.member["name"])]
            card = _card(row)
            if match.match_type:
                card["match_type"] = match.match_type
            # A job or declared skill can support a match even if today's title
            # is empty. Do not forward private provenance or unfiltered text.
            evidence = public_work_text(match.evidence[0].text)
            if evidence:
                card["matched_on"] = evidence
            cards.append(card)
        return cards, len(matches), place


DirectoryReader = Callable[[], Iterable[dict] | MemberDirectory]


def member_result(name: str, arguments: dict, directory: DirectoryReader) -> types.CallToolResult:
    """Run a lookup only after the caller has verified current membership."""
    if not isinstance(arguments, dict):
        return tool_error("INVALID_ARGUMENTS")
    page = arguments.get("page", 1)
    if type(page) is not int or not 1 <= page <= PAGE["maximum"]:
        return tool_error("INVALID_ARGUMENTS")
    # Connected clients may cache the original tool schema and silently drop
    # new arguments. Parse only our reserved terminal page marker. Never echo
    # the search text or carry authorization in a continuation.
    field = "name" if name == FIND_MEMBER else "need"
    raw = arguments.get(field)
    if isinstance(raw, str) and (suffix := PAGE_SUFFIX.search(raw)):
        number = int(suffix[1])
        if not 1 <= number <= PAGE["maximum"] or ("page" in arguments and page != number):
            return tool_error("INVALID_ARGUMENTS")
        page = number
        arguments = {**arguments, field: raw[:suffix.start()]}
    if name == FIND_MEMBER and arguments.keys() - {"page"} == {"name"}:
        query = arguments["name"]
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 120:
            return tool_error("INVALID_ARGUMENTS")
    elif name == FIND_EXPERTISE and arguments.keys() <= {"need", "location", "page"}:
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
        start = (page - 1) * PAGE_SIZE
        place = ""
        if name == FIND_MEMBER:
            matches = snapshot.find_member(query)
            members, total = matches[start:start + PAGE_SIZE], len(matches)
        else:
            members, total, place = snapshot.find_expertise(query, location, start)
    except Exception:
        # A reader or malformed record may include private data in its exception.
        return tool_error("DIRECTORY_UNAVAILABLE")
    if page > 1 and start >= total:
        return tool_error("PAGE_OUT_OF_RANGE")
    payload = {"ranking": "directory", "members": members, "total": total, "page": page,
               "page_size": PAGE_SIZE, "next_page": page + 1 if start + PAGE_SIZE < total else None}
    if payload["next_page"]:
        payload["pagination"] = (f"If the page argument is unavailable, append ' [page {page + 1}]' "
                                 f"to the original {field} and keep the same filters.")
    if place:
        payload["coverage"] = "Only profiles with a matching recorded location are included. Contacts without locations are excluded."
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
