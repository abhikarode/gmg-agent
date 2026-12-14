"""Synthetic, read-only program discovery. Reference URLs are never fetched."""

from collections.abc import Iterable
from dataclasses import dataclass
import json
from typing import Literal

from mcp import types

from .server import tool_error

FIND = "gmg_find_programs"
GET = "gmg_get_program"
_STRING = {"type": "string", "minLength": 1, "maxLength": 80}
TOOLS = [
    types.Tool(
        name=FIND,
        description="Find synthetic programs by exact audience, title or alias. No enrollment.",
        input_schema={
            "type": "object", "properties": {"audience": _STRING, "query": _STRING},
            "oneOf": [{"required": ["audience"]}, {"required": ["query"]}],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name=GET,
        description="Get a synthetic program by ID. A handoff is only a link.",
        input_schema={
            "type": "object", "properties": {"id": _STRING},
            "required": ["id"], "additionalProperties": False,
        },
    ),
]
INNOVATION_SOURCE = "https://garjemarathi.com/page/Faculty%20mission%20and%20purpose-1826"
INNOVATION_LINK = "https://example.org/register/innovation"


@dataclass(frozen=True)
class Program:
    id: str
    title: str
    audience: str
    description: str
    geography: str
    source_url: str
    enrollment: Literal["open", "closed", "unknown"]
    aliases: tuple[str, ...] = ()
    eligibility: str = "unknown"
    handoff_url: str | None = None

    def public(self) -> dict:
        record = {
            "fixture": True, "id": self.id, "title": self.title, "audience": self.audience,
            "description": self.description, "geography": self.geography, "eligibility": self.eligibility,
            "source_url": self.source_url, "review_date": "2030-01-01", "enrollment": self.enrollment,
        }
        if self.enrollment == "open" and self.handoff_url == INNOVATION_LINK:
            record["handoff_url"] = self.handoff_url
        return record


PROGRAM_FIXTURES = (
    Program("innovation", "Innovation Academy", "student", "Sample student innovation program.",
            "Online", INNOVATION_SOURCE, "open", handoff_url=INNOVATION_LINK),
    Program("innovation-workshop", "Innovation Academy Workshop", "working-professional",
            "Sample professional workshop.", "Bay Area", INNOVATION_SOURCE, "closed"),
    Program("ewc", "Each Woman Champion", "entrepreneur", "Sample entrepreneurship pathway.",
            "Maharashtra", "https://ewc.garjemarathi.com/", "unknown", aliases=("उद्योजिका",)),
)


def _normalized(text: str) -> str:
    return " ".join(text.casefold().split())


def program_result(records: Iterable[Program], name: str, arguments: dict) -> types.CallToolResult:
    if len(arguments) != 1:
        return tool_error("INVALID_ARGUMENTS")
    key, value = next(iter(arguments.items()))
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80:
        return tool_error("INVALID_ARGUMENTS")

    if name == GET and key == "id":
        payload = {"program": next((p.public() for p in records if p.id == value.strip()), None)}
    elif name == FIND and key in ("audience", "query"):
        term = _normalized(value)
        matches = []
        for program in records:
            fields = (program.audience,) if key == "audience" else (program.title, *program.aliases)
            if any(term == _normalized(field) for field in fields):
                matches.append(program.public())
        payload = {"programs": matches}
    else:
        return tool_error("INVALID_ARGUMENTS")
    return types.CallToolResult(
        is_error=False, structured_content=payload,
        content=[types.TextContent(text=json.dumps(payload, ensure_ascii=False))],
    )
