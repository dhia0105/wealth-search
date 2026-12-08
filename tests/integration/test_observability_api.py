import re

import pytest

from app.ratelimit import RateLimiter


def test_request_id_is_echoed_when_valid(api):
    response = api.get("/health/live", headers={"X-Request-ID": "abc-123"})
    assert response.headers["x-request-id"] == "abc-123"


@pytest.mark.parametrize("header", [None, "bad id with spaces", "x" * 65])
def test_request_id_is_generated_when_missing_or_invalid(api, header):
    headers = {"X-Request-ID": header} if header else {}
    response = api.get("/health/live", headers=headers)
    assert re.fullmatch(r"[0-9a-f]{32}", response.headers["x-request-id"])


def test_error_responses_also_carry_request_id(api):
    response = api.get("/clients/not-a-uuid")
    assert response.status_code == 404
    assert response.headers["x-request-id"]


def test_unhandled_error_is_a_500_with_request_id(api, caplog):
    def boom() -> None:
        raise RuntimeError("unexpected")

    api.app.add_api_route("/test-boom", boom)
    try:
        response = api.get("/test-boom", headers={"X-Request-ID": "boom-1"})
    finally:
        api.app.router.routes.pop()
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert response.headers["x-request-id"] == "boom-1"
    assert "Unhandled error" in caplog.text


@pytest.fixture
def strict_rate_limit(api):
    api.app.state.rate_limiter = RateLimiter("2/minute", "memory://")
    yield
    api.app.state.rate_limiter = None


def test_rate_limit_returns_429_and_spares_health(api, strict_rate_limit):
    params = {"q": "rate limit"}
    assert api.get("/search", params=params).status_code == 200
    assert api.get("/search", params=params).status_code == 200
    limited = api.get("/search", params=params)
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) >= 1
    assert limited.json() == {"detail": "Rate limit exceeded, try again later"}
    assert api.get("/health/live").status_code == 200
