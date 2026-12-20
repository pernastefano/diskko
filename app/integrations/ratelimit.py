import asyncio
import time
from collections.abc import Awaitable, Callable


class RateLimiter:
    """Spaces requests at least `min_interval` seconds apart, across all tasks.

    MusicBrainz answers 503 to *every* request while a client exceeds 1 request/second,
    so the interval is a hard floor. `penalize()` pushes the next slot further away (used
    after a 503). Clock and sleep are injectable so tests never really wait.

    The limiter also adapts: every refusal (`throttled()`) widens the interval a little, up to
    `MAX_EXTRA`, and every success (`ok()`) narrows it again. A service that is struggling is
    asked less often without any configuration. It remembers when it last got a good answer
    (`seconds_since_ok`), so a connection check can skip a request a real one already proved.
    """

    EXTRA_STEP = 0.5  # seconds added to the interval after a refusal
    EXTRA_EASE = 0.1  # seconds taken away after a success
    MAX_EXTRA = 3.0

    def __init__(
        self,
        min_interval: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._next_slot = 0.0
        self._extra = 0.0
        self._last_ok: float | None = None
        self._lock: asyncio.Lock | None = None

    async def wait(self) -> None:
        if self._lock is None:  # created lazily: it binds to the running loop
            self._lock = asyncio.Lock()
        async with self._lock:
            now = self._clock()
            delay = self._next_slot - now
            if delay > 0:
                await self._sleep(delay)
                now = self._clock()
            self._next_slot = max(now, self._next_slot) + self.min_interval + self._extra

    def penalize(self, seconds: float) -> None:
        self._next_slot = max(self._next_slot, self._clock() + seconds)

    def penalty_remaining(self) -> float:
        """Seconds until the next request may go out, when a refusal pushed the slot away."""
        left = self._next_slot - self._clock() - self.min_interval - self._extra
        return left if left > 0.001 else 0.0

    def throttled(self) -> None:
        """The service refused a request: ask it less often from now on."""
        self._extra = min(self._extra + self.EXTRA_STEP, self.MAX_EXTRA)

    def ok(self) -> None:
        """The service answered: ease back towards the configured interval."""
        self._extra = max(self._extra - self.EXTRA_EASE, 0.0)
        self._last_ok = self._clock()

    def seconds_since_ok(self) -> float | None:
        return None if self._last_ok is None else self._clock() - self._last_ok


_LIMITERS: dict[str, RateLimiter] = {}


def get_limiter(name: str, min_interval: float) -> RateLimiter:
    """Process-wide limiter per service, shared by every client and job."""
    limiter = _LIMITERS.get(name)
    if limiter is None:
        limiter = _LIMITERS[name] = RateLimiter(min_interval)
    limiter.min_interval = min_interval  # follows the current configuration
    return limiter
