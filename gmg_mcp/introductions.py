"""Synthetic opt-in introductions. No contact data, persistence, or delivery."""

from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from threading import Lock
from uuid import uuid4

from mcp import types

from .server import tool_error


REQUEST = "gmg_request_introduction"
GET = "gmg_get_introduction"
RESPOND = "gmg_respond_introduction"
_STRING = {"type": "string", "minLength": 1, "maxLength": 80}
_ACTIONS = {"accept": "accepted", "decline": "declined", "cancel": "cancelled"}
_FIELDS = {
    REQUEST: {"recipient": _STRING, "idempotency_key": _STRING},
    GET: {"request_id": _STRING},
    RESPOND: {"request_id": _STRING, "action": {"type": "string", "enum": list(_ACTIONS)}},
}


@dataclass
class _Request:
    request_id: str
    requester: str
    recipient: str
    expires_at: datetime
    status: str = "pending"

    def result(self) -> types.CallToolResult:
        payload = {
            "request_id": self.request_id, "status": self.status,
            "handoff": "Simulation only. No contact details shared or messages sent.",
        }
        return types.CallToolResult(
            is_error=False, structured_content=payload,
            content=[types.TextContent(text=json.dumps(payload))],
        )


class IntroductionRegister:
    """Injected fixture only. The protected app supplies the authenticated subject."""

    names = frozenset(_FIELDS)
    tools = [
        types.Tool(
            name=name, description="Simulate an opt-in introduction. No outreach.",
            input_schema={"type": "object", "properties": fields, "required": list(fields),
                          "additionalProperties": False},
        )
        for name, fields in _FIELDS.items()
    ]

    def __init__(self, clock: Callable[[], datetime], roster: Mapping[str, bool], opted_in: Set[str]):
        self._clock = clock
        self._roster = roster
        self._opted_in = opted_in
        self._requests: dict[str, _Request] = {}
        self._keys: dict[tuple[str, str], str] = {}
        self._lock = Lock()

    def __len__(self):
        return len(self._requests)

    def _accepting(self, recipient: str) -> bool:
        return self._roster.get(recipient) is True and recipient in self._opted_in

    def _refresh(self, request: _Request, now: datetime) -> None:
        if request.status != "pending":
            return
        if now >= request.expires_at:
            request.status = "expired"
        elif not self._accepting(request.recipient) or self._roster.get(request.requester) is not True:
            request.status = "cancelled"

    def call(self, subject: str, name: str, arguments: dict) -> types.CallToolResult:
        if name not in _FIELDS or arguments.keys() != _FIELDS[name].keys() or any(
            not isinstance(value, str) or not value.strip() or len(value) > 80
            for value in arguments.values()
        ):
            return tool_error("INVALID_ARGUMENTS")
        if name == RESPOND and arguments["action"] not in _ACTIONS:
            return tool_error("INVALID_ARGUMENTS")
        with self._lock:
            if self._roster.get(subject) is not True:
                return tool_error("ACCESS_DENIED")
            now = self._clock()
            if name == REQUEST:
                recipient = arguments["recipient"]
                key = (subject, arguments["idempotency_key"])
                if key in self._keys:
                    request = self._requests[self._keys[key]]
                    if request.recipient != recipient:
                        return tool_error("INVALID_ARGUMENTS")
                    self._refresh(request, now)
                    return request.result()
                if recipient == subject or not self._accepting(recipient):
                    return tool_error("ACCESS_DENIED")
                request = _Request(uuid4().hex, subject, recipient, now + timedelta(days=7))
                self._requests[request.request_id] = request
                self._keys[key] = request.request_id
                return request.result()

            request = self._requests.get(arguments["request_id"])
            if request is None or subject not in (request.requester, request.recipient):
                return tool_error("ACCESS_DENIED")
            self._refresh(request, now)
            if name == RESPOND:
                action = arguments["action"]
                actor = request.requester if action == "cancel" else request.recipient
                if subject != actor:
                    return tool_error("ACCESS_DENIED")
                if request.status != "pending":
                    return tool_error("REQUEST_CLOSED")
                request.status = _ACTIONS[action]
            return request.result()
