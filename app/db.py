"""Database engine and session plumbing."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.models import Base

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _configure_sqlite(engine: Engine) -> None:
    """Enable WAL and foreign keys so cascade deletes actually cascade."""

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _connection_record):  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


def get_engine() -> Engine:
    """Return the process-wide SQLAlchemy engine, creating it on first use."""
    global _engine
    if _engine is None:
        settings = get_settings()
        connect_args = {}
        if settings.db_url.startswith("sqlite"):
            # The pipeline runs in asyncio background tasks on other threads.
            connect_args["check_same_thread"] = False
        _engine = create_engine(
            settings.db_url, connect_args=connect_args, future=True
        )
        if settings.db_url.startswith("sqlite"):
            _configure_sqlite(_engine)
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    """Return the process-wide session factory."""
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(
            bind=get_engine(), expire_on_commit=False, future=True
        )
    return _session_factory


def init_db() -> None:
    """Create missing tables and apply additive column migrations.

    ``create_all`` only creates tables that do not exist -- it never alters one
    that does. Without the second step, adding a column to a model would leave
    every existing database raising ``no such column`` at runtime.
    """
    engine = get_engine()
    Base.metadata.create_all(engine)
    _apply_additive_migrations(engine)


def _apply_additive_migrations(engine: Engine) -> None:
    """Add columns present in the models but missing from the live schema.

    Deliberately limited to **additive, nullable** columns, which SQLite can do
    with a plain ``ALTER TABLE ... ADD COLUMN``. Anything else -- dropping a
    column, changing a type, adding a constraint or a non-null column without a
    default -- is not attempted, and is reported rather than guessed at. If this
    project grows a real migration history, replace this with Alembic; the point
    here is to fail loudly instead of silently serving a stale schema.
    """
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())

    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue  # create_all just made it, so it is already current
        live_columns = {col["name"] for col in inspector.get_columns(table.name)}
        missing = [c for c in table.columns if c.name not in live_columns]
        if not missing:
            continue

        unsupported = [
            c.name for c in missing if not c.nullable and c.server_default is None
        ]
        if unsupported:
            raise RuntimeError(
                f"cannot auto-migrate {table.name}: column(s) "
                f"{', '.join(unsupported)} are NOT NULL without a server default. "
                "Add a migration for this change."
            )

        with engine.begin() as connection:
            for column in missing:
                column_type = column.type.compile(dialect=engine.dialect)
                connection.execute(
                    text(
                        f'ALTER TABLE "{table.name}" '
                        f'ADD COLUMN "{column.name}" {column_type}'
                    )
                )


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional session: commits on success, rolls back on exception."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def reset_engine_cache() -> None:
    """Dispose the engine and drop cached factories (used by tests)."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
