"""Tests for the additive schema migration in ``init_db``.

``create_all`` only creates missing *tables*. When a column is added to a model,
an existing database keeps its old table definition and every query touching the
new column fails with ``no such column``. These tests pin the behaviour that
closes that gap.
"""

from __future__ import annotations

import pytest
from sqlalchemy import Column, MetaData, String, Table, inspect, text

from app.db import get_engine, init_db, session_scope
from app.models import Job, JobStatus


def _columns(table: str) -> set[str]:
    return {col["name"] for col in inspect(get_engine()).get_columns(table)}


def test_init_db_creates_the_full_schema() -> None:
    init_db()

    tables = set(inspect(get_engine()).get_table_names())

    assert {"users", "jobs", "findings", "changes", "attempts"} <= tables
    assert {"user_id", "hop_plan"} <= _columns("jobs")


def test_init_db_adds_a_column_missing_from_an_existing_table() -> None:
    """Simulate a database created before ``user_id``/``hop_plan`` existed."""
    engine = get_engine()
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS jobs"))
        # An older 'jobs' table: no user_id, no hop_plan.
        connection.execute(
            text(
                """
                CREATE TABLE jobs (
                    id VARCHAR(32) NOT NULL PRIMARY KEY,
                    status VARCHAR(32) NOT NULL,
                    source_version VARCHAR(16) NOT NULL,
                    target_version VARCHAR(16) NOT NULL,
                    module_name VARCHAR(255) NOT NULL,
                    original_filename VARCHAR(512),
                    validation_status VARCHAR(16) NOT NULL,
                    validation_log TEXT,
                    validation_exit_code INTEGER,
                    retry_count INTEGER NOT NULL,
                    partial BOOLEAN NOT NULL,
                    error TEXT,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    ai_calls INTEGER NOT NULL,
                    ai_cache_hits INTEGER NOT NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    finished_at DATETIME
                )
                """
            )
        )
    assert "user_id" not in _columns("jobs")

    init_db()

    assert {"user_id", "hop_plan"} <= _columns("jobs")

    # And the ORM can actually round-trip through the migrated table.
    with session_scope() as session:
        session.add(
            Job(
                id="migrated01",
                status=JobStatus.QUEUED,
                source_version="18.0",
                target_version="19.0",
                module_name="m",
                user_id=None,
                hop_plan="18.0>19.0",
            )
        )
    with session_scope() as session:
        assert session.get(Job, "migrated01").hop_plan == "18.0>19.0"


def test_init_db_is_idempotent() -> None:
    init_db()
    before = _columns("jobs")

    init_db()
    init_db()

    assert _columns("jobs") == before


def test_unmigratable_column_is_reported_not_guessed_at() -> None:
    """A NOT NULL column with no default cannot be added to a populated table.

    Rather than inventing a value, ``init_db`` must refuse and say so.
    """
    engine = get_engine()
    metadata = MetaData()
    Table(
        "probe_table",
        metadata,
        Column("id", String(8), primary_key=True),
    ).create(engine)

    from app.models import Base

    probe = Table(
        "probe_table",
        Base.metadata,
        Column("id", String(8), primary_key=True),
        Column("mandatory", String(8), nullable=False),
    )
    try:
        with pytest.raises(RuntimeError, match="cannot auto-migrate probe_table"):
            init_db()
    finally:
        Base.metadata.remove(probe)
