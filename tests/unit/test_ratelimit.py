import pytest
from fastapi import HTTPException

from app.ratelimit import RateLimiter


def test_requests_over_the_limit_get_429_with_retry_after():
    limiter = RateLimiter("2/minute", "memory://")
    limiter.check("1.2.3.4")
    limiter.check("1.2.3.4")
    with pytest.raises(HTTPException) as error:
        limiter.check("1.2.3.4")
    assert error.value.status_code == 429
    assert 1 <= int(error.value.headers["Retry-After"]) <= 60


def test_limits_are_per_client():
    limiter = RateLimiter("1/minute", "memory://")
    limiter.check("1.1.1.1")
    limiter.check("2.2.2.2")


def test_storage_failure_fails_open():
    limiter = RateLimiter("1/minute", "memory://")

    class BrokenStrategy:
        def hit(self, *args):
            raise ConnectionError("storage down")

    limiter._strategy = BrokenStrategy()
    limiter.check("1.1.1.1")
    limiter.check("1.1.1.1")
