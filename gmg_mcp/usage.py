"""In-memory quota and audit state for the synthetic partner fixture."""

from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone
from threading import Lock

from .entitlements import Entitlements

PARTNER_TOOL_NAME = "gmg_partner_fixture"
USAGE_TOOL_NAME = "gmg_partner_usage"


class PartnerUsage:
    def __init__(
        self,
        tenants: Mapping[str, str],
        *,
        enabled: bool,
        clock: Callable[[], datetime],
        audit_sink: list[dict[str, str]],
        entitlements: Entitlements | None = None,
    ) -> None:
        self._tenants = dict(tenants)
        self.entitlements = entitlements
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

    def visible_tools(self, subject: str) -> frozenset[str]:
        with self._lock:
            tenant = self.tenant_for(subject)
            if not tenant:
                return frozenset()
            tools = {PARTNER_TOOL_NAME} if self._enabled else set()
            if self.entitlements is not None:
                plan = self.entitlements.active_plan(subject, tenant, self._clock())
                if not plan:
                    return frozenset()
                tools.add(USAGE_TOOL_NAME)
                tools.intersection_update(plan.tools)
            return frozenset(tools)

    def read_usage(self, subject: str, *, has_arguments: bool) -> dict[str, int] | str:
        """A usage read never spends quota or changes the fixture audit."""
        with self._lock:
            tenant = self.tenant_for(subject)
            if not tenant or self.entitlements is None:
                return "ACCESS_DENIED"
            now = self._clock().astimezone(timezone.utc)
            plan = self.entitlements.active_plan(subject, tenant, now)
            if not plan or USAGE_TOOL_NAME not in plan.tools:
                return "ACCESS_DENIED"
            if has_arguments:
                return "INVALID_ARGUMENTS"
            return {"used": self._counts.get((tenant, now.date()), 0), "limit": plan.daily_limit}

    def record_call(self, tenant: str, *, has_arguments: bool, subject: str | None = None) -> str:
        """Decide and audit one call after the app has authorized its tenant."""
        with self._lock:
            now = self._clock().astimezone(timezone.utc)
            limit = 2
            if self.entitlements is not None:
                if not subject or self.tenant_for(subject) != tenant:
                    return "ACCESS_DENIED"
                plan = self.entitlements.active_plan(subject, tenant, now)
                if not plan or PARTNER_TOOL_NAME not in plan.tools:
                    return "ACCESS_DENIED"
                limit = plan.daily_limit
            key = tenant, now.date()
            if not self._enabled:
                outcome = "TOOL_DISABLED"
            elif has_arguments:
                outcome = "INVALID_ARGUMENTS"
            else:
                count = self._counts.get(key, 0)
                if count >= limit:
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
