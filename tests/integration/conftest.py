import os
import uuid

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.admin import create_advisor
from app.config import Settings
from app.main import create_app


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set (run via: docker compose --profile test run tests)")

    parsed = make_url(url)
    admin = create_engine(parsed.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.scalar(
            text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": parsed.database}
        )
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{parsed.database}"'))
    admin.dispose()

    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(config, "head")
    return url


@pytest.fixture(scope="session")
def db_engine(database_url: str):
    engine = create_engine(database_url)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def session_factory(db_engine):
    return sessionmaker(bind=db_engine, expire_on_commit=False)


@pytest.fixture(scope="session")
def advisor(db_engine, session_factory) -> dict:
    """The advisor whose API key the `api` client sends by default."""
    with db_engine.begin() as conn:
        conn.execute(text("TRUNCATE advisors, clients, audit_events CASCADE"))
    with session_factory() as session:
        created, api_key = create_advisor(session, "advisor@example.com", "Test Advisor")
    return {"id": str(created.id), "email": created.email, "api_key": api_key}


@pytest.fixture
def make_advisor(session_factory):
    """Create another advisor; returns {"id", "email", "headers"} to call the API as them."""

    def _make() -> dict:
        with session_factory() as session:
            created, api_key = create_advisor(session, f"{uuid.uuid4().hex[:12]}@example.com")
        return {"id": str(created.id), "email": created.email, "headers": {"X-API-Key": api_key}}

    return _make


@pytest.fixture(scope="session")
def api(database_url: str, advisor: dict):
    settings = Settings(
        database_url=database_url,
        ingestion_mode="inline",
        rate_limit_enabled=False,
        log_format="text",
        llm_base_url=None,
        llm_api_key=None,
    )
    with TestClient(create_app(settings), headers={"X-API-Key": advisor["api_key"]}) as client:
        yield client


def _truncate(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE clients, audit_events CASCADE"))


@pytest.fixture(autouse=True)
def _clean_tables(db_engine):
    # Before as well as after: an interrupted earlier run may have left rows behind.
    _truncate(db_engine)
    yield
    _truncate(db_engine)
