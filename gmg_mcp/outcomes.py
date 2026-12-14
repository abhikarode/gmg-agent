"""Tenant-isolated, fixed-window outcome counters for a synthetic pilot."""

from collections.abc import Callable
from datetime import datetime, timezone
from threading import Lock

DEFINITIONS = {
    "service_successes": "Successful service calls",
    "service_errors": "Failed service calls",
    "accepted_introductions": "Introductions accepted by the recipient",
    "attempted_handoffs": "Outbound registration links followed",
    "confirmed_enrollments": "Enrollments independently confirmed by the program",
}
PRIVATE = frozenset({"accepted_introductions", "attempted_handoffs", "confirmed_enrollments"})
MIN_PRIVATE = 3


class OutcomeReport:
    """The operator injects a verified tenant resolver. Neither method accepts a tenant."""

    def __init__(self, start: datetime, end: datetime, *, verified_tenant: Callable[[], str | None]):
        if start.utcoffset() is None or end.utcoffset() is None or end <= start:
            raise ValueError("An increasing timezone-aware window is required")
        self._start = start.astimezone(timezone.utc)
        self._end = end.astimezone(timezone.utc)
        self._verified_tenant = verified_tenant
        self._events: dict[tuple[str, str], set[str]] = {}
        self._lock = Lock()

    def _tenant(self) -> str:
        tenant = self._verified_tenant()
        if not isinstance(tenant, str) or not tenant.strip():
            raise PermissionError("ACCESS_DENIED")
        return tenant

    def record(self, kind: str, event_id: str, occurred_at: datetime) -> None:
        """Service-side ingestion only. Handoffs never imply enrollment."""
        tenant = self._tenant()
        if kind not in DEFINITIONS or not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("A trusted outcome and event ID are required")
        if occurred_at.utcoffset() is None:
            raise ValueError("Event time must include a timezone")
        if self._start <= occurred_at < self._end:
            with self._lock:
                self._events.setdefault((tenant, kind), set()).add(event_id)

    def report(self) -> dict:
        tenant = self._tenant()
        with self._lock:
            counts = {}
            for kind in DEFINITIONS:
                count = len(self._events.get((tenant, kind), ()))
                if kind not in PRIVATE or count >= MIN_PRIVATE:
                    counts[kind] = count
        # No totals or ratios. A caller cannot subtract the visible counts from a
        # parent total to recover the number inside a suppressed category.
        return {
            "window": {"start": self._start.isoformat(), "end": self._end.isoformat()},
            "counts": counts,
            "definitions": {kind: DEFINITIONS[kind] for kind in counts},
        }
