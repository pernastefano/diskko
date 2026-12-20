import httpx

from app.integrations.base import CheckResult, Integration
from app.integrations.ratelimit import get_limiter

# Release group used as an example in the official MusicBrainz API documentation.
SAMPLE_RELEASE_GROUP = "3bd76d40-7f0e-36b7-9348-91a33afee20e"

# A real request that succeeded this recently proves the connection: no need to ask again.
RECENT_OK_SECONDS = 15 * 60
THROTTLE_PAUSE = 30.0  # how long to leave MusicBrainz alone after it refused a check


class MusicBrainz(Integration):
    name = "musicbrainz"

    def is_configured(self) -> bool:
        # MusicBrainz requires a User-Agent that identifies the app and a contact.
        return bool(self.settings.mb_user_agent.strip())

    async def check(self, client: httpx.AsyncClient) -> CheckResult:
        # The check shares the limit of every other MusicBrainz request: the service counts
        # them all together, so a check on its own clock made the jobs' requests fail with 503.
        limiter = get_limiter("musicbrainz", self.settings.mb_min_interval)
        since_ok = limiter.seconds_since_ok()
        if since_ok is not None and since_ok < RECENT_OK_SECONDS:
            return CheckResult(True, "ok")
        if limiter.penalty_remaining() > 0:  # it just refused a request: do not insist
            return CheckResult(False, "rate_limited")
        await limiter.wait()
        url = f"{self.settings.musicbrainz_url.rstrip('/')}/release-group/{SAMPLE_RELEASE_GROUP}"
        resp = await client.get(
            url,
            params={"fmt": "json"},
            headers={"User-Agent": self.settings.mb_user_agent, "Accept": "application/json"},
        )
        if resp.status_code == 200:
            limiter.ok()
            return CheckResult(True, "ok")
        if resp.status_code in (429, 503):  # MusicBrainz answers 503 when throttling
            limiter.throttled()
            limiter.penalize(THROTTLE_PAUSE)
            return CheckResult(False, "rate_limited")
        return CheckResult(False, "http_error", str(resp.status_code))
