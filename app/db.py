from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings


def create_db_engine(settings: Settings) -> Engine:
    return create_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        # Waiting longer than this for a free connection fails the request with 503.
        pool_timeout=settings.db_pool_timeout_seconds,
        # Postgres cancels any statement running longer than this.
        connect_args={"options": f"-c statement_timeout={settings.db_statement_timeout_ms}"},
        # SQL errors would otherwise include bound values (document text) in exception
        # messages, logs and the stored ingestion_error.
        hide_parameters=True,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def violated_constraint(error: IntegrityError) -> str | None:
    """Name of the constraint or unique index that an IntegrityError violated."""
    diag = getattr(error.orig, "diag", None)
    return getattr(diag, "constraint_name", None)
