"""
Voice AI Assistant - Provider Cooldowns

Groq and ElevenLabs both enforce tight per-model limits. When one of them turns us
away, asking again on every sentence only adds a failed round trip before the
fallback gets its chance. This remembers who said no, and for how long to believe it.
"""

import logging
import time

logger = logging.getLogger("netwise.cooldowns")

# Bad key, no credit left, or a model this account cannot use. None of these fix
# themselves in seconds.
_REFUSED = {401, 402, 403, 404}
_REFUSED_SECONDS = 600
_RATE_LIMITED_SECONDS = 20


def status_code(error: BaseException) -> int | None:
    """HTTP status carried by a Groq, ElevenLabs or httpx error, if any"""
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    return status


def _retry_after(error: BaseException) -> float:
    headers = getattr(error, "headers", None) or getattr(getattr(error, "response", None), "headers", None) or {}
    try:
        return min(float(headers["retry-after"]), _REFUSED_SECONDS)
    except (KeyError, TypeError, ValueError):
        return _RATE_LIMITED_SECONDS


class Cooldowns:
    """Tracks which providers are temporarily not worth calling"""

    def __init__(self):
        self._until: dict[str, float] = {}

    def note_failure(self, name: str, error: BaseException) -> None:
        """Rest a provider if this kind of failure is going to repeat"""
        status = status_code(error)
        if status == 429:
            seconds = _retry_after(error)
        elif status in _REFUSED:
            seconds = _REFUSED_SECONDS
        else:
            return  # A timeout or a 500 is worth retrying straight away.

        self._until[name] = time.monotonic() + seconds
        logger.warning("%s returned HTTP %s, resting it for %.0fs", name, status, seconds)

    def is_resting(self, name: str) -> bool:
        return self._until.get(name, 0.0) > time.monotonic()

    def usable(self, names: list[str]) -> list[str]:
        """
        The names worth trying now, in order.

        If every one of them is resting they are all returned: a long shot beats
        refusing to answer.
        """
        return [n for n in names if not self.is_resting(n)] or list(names)

    def resting(self) -> list[str]:
        """Names currently being rested, for the status endpoint"""
        return sorted(n for n in self._until if self.is_resting(n))


cooldowns = Cooldowns()
