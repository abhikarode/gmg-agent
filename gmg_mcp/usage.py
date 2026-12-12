"""In-memory quota and audit state for the synthetic partner fixture."""

from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone
from threading import Lock

PARTNER_TOOL_NAME = "gmg_partner_fixture"


class PartnerUsage:
    def __init__(
        self,
        tenants: Mapping[str, str],
        *,
        enabled: bool,
        clock: Callable[[], datetime],
        audit_sink: list[dict[str, str]],
    ) -> None:
        self._tenants = dict(tenants)
        self._enabled = enabled
        self._clock = clock
        self._audit_sink = audit_sink
        self._counts: dict[tuple[str, date], int] = {}
        self._lock = Lock()

    def tenant_for(self, subject: str) -> str | None:
        return self._tenants.get(subject)

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = enabled

    def record_call(self, tenant: str, *, has_arguments: bool) -> str:
        """Decide and audit one call after the app has authorized its tenant."""
        with self._lock:
            now = self._clock().astimezone(timezone.utc)
            key = tenant, now.date()
            if not self._enabled:
                outcome = "TOOL_DISABLED"
            elif has_arguments:
                outcome = "INVALID_ARGUMENTS"
            else:
                count = self._counts.get(key, 0)
                if count >= 2:
                    outcome = "QUOTA_EXCEEDED"
                else:
                    self._counts[key] = count + 1
                    outcome = "SUCCESS"

            self._audit_sink.append({
                "tenant_id": tenant,
                "tool": PARTNER_TOOL_NAME,
                "timestamp": now.isoformat(),
                "outcome": outcome,
            })
            return outcome
