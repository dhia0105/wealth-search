"""Database protections: precise constraint errors, statement timeout, pool sizing."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.config import Settings
from app.db import create_db_engine
from app.deps import SessionDep


@pytest.fixture
def forbidden_first_name(db_engine):
    """A temporary extra rule on clients, to provoke a non-email IntegrityError."""
    with db_engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE clients ADD CONSTRAINT ck_test_forbidden "
                "CHECK (first_name <> 'Forbidden')"
            )
        )
    yield
    with db_engine.begin() as conn:
        conn.execute(text("ALTER TABLE clients DROP CONSTRAINT ck_test_forbidden"))


def test_other_integrity_errors_are_not_reported_as_duplicate_email(api, forbidden_first_name):
    response = api.post(
        "/clients", json={"first_name": "Forbidden", "last_name": "X", "email": "f@example.com"}
    )
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}


def test_engine_applies_statement_timeout(database_url):
    engine = create_db_engine(Settings(database_url=database_url, db_statement_timeout_ms=150))
    try:
        with engine.connect() as conn:
            assert conn.scalar(text("SHOW statement_timeout")) == "150ms"
            with pytest.raises(OperationalError):
                conn.execute(text("SELECT pg_sleep(1)"))
    finally:
        engine.dispose()


def test_engine_pool_size_comes_from_settings(database_url):
    engine = create_db_engine(
        Settings(database_url=database_url, db_pool_size=3, db_max_overflow=2)
    )
    assert engine.pool.size() == 3
    engine.dispose()


def test_slow_query_returns_503_with_retry_after(api):
    def slow(session: SessionDep) -> None:
        session.execute(text("SET LOCAL statement_timeout = 50"))
        session.execute(text("SELECT pg_sleep(1)"))

    api.app.add_api_route("/test-slow", slow)
    try:
        response = api.get("/test-slow", headers={"X-Request-ID": "slow-1"})
    finally:
        api.app.router.routes.pop()
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.headers["x-request-id"] == "slow-1"


@pytest.fixture
def small_body_limit(api):
    """The body-size middleware reads its limit at app creation; lower it for this test."""
    middleware = api.app.middleware_stack
    while middleware is not None and type(middleware).__name__ != "BodySizeLimitMiddleware":
        middleware = getattr(middleware, "app", None)
    assert middleware is not None
    original = middleware.max_bytes
    middleware.max_bytes = 1_000
    yield
    middleware.max_bytes = original


def test_body_over_limit_with_content_length_is_413(api, small_body_limit):
    response = api.post(
        "/clients",
        json={"first_name": "A", "last_name": "B", "email": "a@x.com", "description": "x" * 2000},
        headers={"X-Request-ID": "big-1"},
    )
    assert response.status_code == 413
    assert response.headers["x-request-id"] == "big-1"


def test_chunked_body_over_limit_is_413(api, small_body_limit):
    chunks = (b'{"first_name": "A", "description": "' + b"x" * 500 for _ in range(4))
    response = api.post("/clients", content=chunks, headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert "too large" in response.json()["detail"]


def test_body_under_limit_is_accepted(api, small_body_limit):
    response = api.post(
        "/clients", json={"first_name": "A", "last_name": "B", "email": "small@example.com"}
    )
    assert response.status_code == 201


def test_search_holds_no_database_connection_while_embedding(api):
    """A search waiting for a free embedding slot must not keep a pooled connection busy."""
    state = api.app.state
    pool = state.session_factory.kw["bind"].pool
    original = state.embedder
    checked_out: list[int] = []

    class RecordingEmbedder:
        dim, max_tokens = original.dim, original.max_tokens

        def count_tokens(self, text_: str) -> int:
            return original.count_tokens(text_)

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return original.embed_documents(texts)

        def embed_query(self, text_: str) -> list[float]:
            checked_out.append(pool.checkedout())
            return original.embed_query(text_)

    state.embedder = RecordingEmbedder()
    try:
        response = api.get("/search", params={"q": "address proof"})
    finally:
        state.embedder = original
    assert response.status_code == 200
    assert checked_out == [0]
