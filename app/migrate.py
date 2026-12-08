"""One-shot database setup, run by the `migrate` service before the app starts.

  python -m app.migrate

1. Applies the Alembic migrations as the database owner (DATABASE_URL). migrations/env.py
   takes a Postgres advisory lock, so two runs can never migrate at the same time.
2. Creates (or updates the password of) the restricted role the app connects as
   (APP_DB_USER / APP_DB_PASSWORD) and grants it only what it needs: no DDL, and the audit
   log is append-only. A migration that adds a table must also add it to GRANTS below.
"""

import logging
import sys

from alembic import command
from alembic.config import Config
from psycopg import connect, sql
from sqlalchemy.engine import make_url

from app.config import get_settings
from app.observability import configure_logging

logger = logging.getLogger(__name__)

GRANTS = [
    "GRANT CONNECT ON DATABASE {database} TO {role}",
    "GRANT USAGE ON SCHEMA public TO {role}",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON clients, documents, document_chunks TO {role}",
    # Advisors are created and changed by the admin CLI; never deleted (audit references).
    "GRANT SELECT, INSERT, UPDATE ON advisors TO {role}",
    # Append-only: the app can add audit entries but not change or delete them.
    "GRANT SELECT, INSERT ON audit_events TO {role}",
    "GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {role}",
]


def _libpq_url(database_url: str) -> str:
    """SQLAlchemy URL (postgresql+psycopg://...) -> plain libpq URL for psycopg."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


def run_migrations(database_url: str) -> None:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    config.attributes["configure_logger"] = False  # keep our JSON logging
    command.upgrade(config, "head")


def ensure_app_role(database_url: str, role: str, password: str) -> None:
    with connect(_libpq_url(database_url)) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        statement = (
            "ALTER ROLE {} WITH LOGIN PASSWORD {}"
            if exists
            else ("CREATE ROLE {} WITH LOGIN PASSWORD {}")
        )
        conn.execute(sql.SQL(statement).format(sql.Identifier(role), sql.Literal(password)))
        for grant in GRANTS:
            conn.execute(
                sql.SQL(grant).format(
                    database=sql.Identifier(conn.info.dbname), role=sql.Identifier(role)
                )
            )
    logger.info("App database role ready", extra={"role": role})


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    run_migrations(settings.database_url)
    logger.info("Migrations applied")
    if settings.app_db_password:
        ensure_app_role(settings.database_url, settings.app_db_user, settings.app_db_password)
    else:
        logger.warning("APP_DB_PASSWORD not set: no restricted role created")
    return 0


if __name__ == "__main__":
    sys.exit(main())
