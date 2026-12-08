import logging
import math
import time

from fastapi import HTTPException, Request, status
from limits import parse, storage, strategies

logger = logging.getLogger(__name__)

_WARNING_INTERVAL_SECONDS = 60


class RateLimiter:
    """Moving-window limit per key (a client IP or an advisor), e.g. "120/minute".

    With Redis storage the limit is shared by all API workers and containers. `scope` keeps
    the counters of different limiters apart in the same storage.
    """

    def __init__(self, limit: str, storage_uri: str, scope: str = "ip") -> None:
        self._limit = parse(limit)
        self._scope = scope
        options = {}
        if storage_uri.startswith(("redis://", "rediss://")):
            # Fail fast: an unreachable Redis must not block request threads.
            options = {"socket_connect_timeout": 1, "socket_timeout": 1}
        self._strategy = strategies.MovingWindowRateLimiter(
            storage.storage_from_string(storage_uri, **options)
        )
        self._last_warning = 0.0

    def check(self, key: str) -> None:
        try:
            allowed = self._strategy.hit(self._limit, self._scope, key)
        except Exception:
            # Fail open: an unavailable rate-limit store must not take the API down.
            now = time.monotonic()
            if now - self._last_warning > _WARNING_INTERVAL_SECONDS:
                self._last_warning = now
                logger.warning("Rate limit storage unavailable, requests allowed", exc_info=True)
            return
        if not allowed:
            reset_at, _ = self._strategy.get_window_stats(self._limit, self._scope, key)
            retry_after = max(1, math.ceil(reset_at - time.time()))
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Rate limit exceeded, try again later",
                headers={"Retry-After": str(retry_after)},
            )


def enforce_rate_limit(request: Request) -> None:
    """Per client IP, before authentication: also throttles API-key guessing."""
    limiter: RateLimiter | None = request.app.state.rate_limiter
    if limiter is not None:
        limiter.check(request.client.host if request.client else "unknown")


def enforce_advisor_rate_limit(request: Request, advisor_id: str) -> None:
    """Per advisor, after authentication: advisors sharing an office IP get their own quota."""
    limiter: RateLimiter | None = request.app.state.advisor_rate_limiter
    if limiter is not None:
        limiter.check(advisor_id)
