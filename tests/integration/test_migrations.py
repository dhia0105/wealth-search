"""Migrations against a throwaway database, so the shared test schema is untouched."""

import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError


@pytest.fixture
def scratch_database(database_url: str):
    url = make_url(database_url)
    name = f"wealth_migration_{uuid.uuid4().hex[:8]}"
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    scratch_url = url.set(database=name).render_as_string(hide_password=False)
    try:
        yield scratch_url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _alembic(url: str) -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def test_upgrade_downgrade_upgrade(scratch_database):
    config = _alembic(scratch_database)
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    engine = create_engine(scratch_database)
    with engine.connect() as conn:
        tables = set(
            conn.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
        )
    engine.dispose()
    assert {"advisors", "clients", "documents", "document_chunks", "audit_events"} <= tables


@pytest.fixture
def app_role(scratch_database):
    """A uniquely named restricted role; removed again afterwards (roles are cluster-wide)."""
    role = f"wealth_app_test_{uuid.uuid4().hex[:8]}"
    yield role
    owner = create_engine(scratch_database, isolation_level="AUTOCOMMIT")
    with owner.connect() as conn:
        conn.execute(text(f'DROP OWNED BY "{role}"'))
        conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
    owner.dispose()


def test_migrate_creates_a_least_privilege_app_role(scratch_database, app_role):
    from app.migrate import ensure_app_role, run_migrations

    run_migrations(scratch_database)
    ensure_app_role(scratch_database, app_role, "first-password")
    ensure_app_role(scratch_database, app_role, "app-password")  # idempotent, updates password

    as_app = make_url(scratch_database).set(username=app_role, password="app-password")
    engine = create_engine(as_app)
    try:
        with engine.begin() as conn:  # normal data access works
            conn.execute(
                text(
                    "INSERT INTO advisors (id, email, api_key_hash) "
                    "VALUES (gen_random_uuid(), 'a@example.com', repeat('0', 64))"
                )
            )
            conn.execute(
                text("INSERT INTO audit_events (action, resource_type) VALUES ('test', 'test')")
            )
            assert conn.scalar(text("SELECT count(*) FROM audit_events")) == 1

        forbidden = [
            "DELETE FROM audit_events",  # the audit log is append-only
            "UPDATE audit_events SET action = 'x'",
            "DELETE FROM advisors",
            "CREATE TABLE sneaky (id int)",  # no DDL
            "DROP TABLE clients",
            "ALTER TABLE clients ADD COLUMN x int",
        ]
        for statement in forbidden:
            with (
                pytest.raises(ProgrammingError, match="permission denied|must be owner"),
                engine.begin() as conn,
            ):
                conn.execute(text(statement))
    finally:
        engine.dispose()


def test_models_match_the_migrated_schema(scratch_database):
    """Fails if app/models.py and the migrations drift apart (columns, types, nullability,
    indexes, unique constraints, foreign keys)."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from app.models import Base

    command.upgrade(_alembic(scratch_database), "head")
    engine = create_engine(scratch_database)
    with engine.connect() as conn:
        differences = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert differences == []
