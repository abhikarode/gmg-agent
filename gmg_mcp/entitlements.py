"""Synthetic, operator-controlled grant and plan register for the local pilot."""

from dataclasses import dataclass
from datetime import datetime
from threading import Lock


@dataclass(frozen=True)
class Plan:
    tools: frozenset[str]
    billing_active: bool
    start: datetime
    end: datetime
    daily_limit: int

    def __post_init__(self):
        if type(self.daily_limit) is not int or self.daily_limit < 1:
            raise ValueError("daily_limit must be a positive integer")
        if self.start.utcoffset() is None or self.end.utcoffset() is None or self.end <= self.start:
            raise ValueError("start and end must specify an increasing, timezone-aware window")
        object.__setattr__(self, "tools", frozenset(self.tools))


class Entitlements:
    """Only the local operator harness can change grants or mock billing."""

    def __init__(self):
        self._grants: dict[str, str] = {}
        self._plans: dict[str, Plan] = {}
        self._lock = Lock()

    def grant(self, subject: str, tenant: str):
        with self._lock:
            self._grants[subject] = tenant

    def revoke(self, subject: str):
        with self._lock:
            self._grants.pop(subject, None)

    def set_plan(self, tenant: str, plan: Plan):
        with self._lock:
            self._plans[tenant] = plan

    def active_plan(self, subject: str, mapped_tenant: str, now: datetime) -> Plan | None:
        with self._lock:
            if not subject or not mapped_tenant or self._grants.get(subject) != mapped_tenant:
                return None
            plan = self._plans.get(mapped_tenant)
            if plan and plan.billing_active is True and plan.start <= now < plan.end:
                return plan
            return None
