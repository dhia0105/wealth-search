def test_liveness_and_readiness(api):
    assert api.get("/health/live").json() == {"status": "ok"}
    response = api.get("/health/ready")
    assert response.status_code == 200
    # Inline ingestion mode has no queue to check.
    assert response.json() == {"status": "ok", "checks": {"database": "ok"}}


def test_metrics_endpoint_exposes_request_metrics(api):
    api.get("/search", params={"q": "anything"})
    body = api.get("/metrics").text
    assert "http_requests_total" in body
    assert 'route="/search"' in body
