"""Thin, mockable connection checks for external services (full clients come later)."""

import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass

import httpx

from app.config import Settings

CHECK_TIMEOUT = 10.0


@dataclass
class CheckResult:
    ok: bool
    # Machine-readable outcome; the UI translates `integration.result.<code>`.
    code: str
    detail: str = ""
    latency_ms: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class Integration(ABC):
    name: str

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @abstractmethod
    def is_configured(self) -> bool: ...

    def is_enabled(self) -> bool:
        """Switched on in the settings (a service switched off is never tested)."""
        from app.integrations.providers import service_enabled

        return service_enabled(self.settings, self.name)

    def is_active(self) -> bool:
        """Switched on and set up: the services the checks and the status icon care about."""
        return self.is_enabled() and self.is_configured()

    @abstractmethod
    async def check(self, client: httpx.AsyncClient) -> CheckResult: ...


async def run_check(integration: Integration, transport: httpx.AsyncBaseTransport | None = None):
    """Run a check; never raises and never includes secrets or URLs in the result."""
    if not integration.is_enabled():
        return CheckResult(False, "disabled")
    if not integration.is_configured():
        return CheckResult(False, "not_configured")
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT, transport=transport) as client:
            result = await integration.check(client)
    except httpx.HTTPError as exc:
        # Only the exception class: messages can contain the request URL.
        result = CheckResult(False, "unreachable", type(exc).__name__)
    result.latency_ms = int((time.monotonic() - started) * 1000)
    return result
