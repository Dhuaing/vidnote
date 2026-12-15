"""Versioned migration contract; VIDNOTE_TEST_PG_URL must point to a test database."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import inspect, text

from vidnote.adapters.db import create_schema, make_postgres_engine
from vidnote.adapters.db.core import metadata
from vidnote.adapters.db.migration import current_revision, downgrade_database, migration_config, upgrade_database
from alembic.script import ScriptDirectory

HEAD = ScriptDirectory.from_config(migration_config()).get_current_head()


@pytest.fixture
def fresh_schema():
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run versioned migration tests")
    schema = "t3_mig_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _tables(engine) -> set[str]:
    return set(inspect(engine).get_table_names())


def test_upgrade_creates_every_table_and_stamps_head(fresh_schema) -> None:
    upgrade_database(fresh_schema)

    tables = _tables(fresh_schema)
    assert set(metadata.tables) <= tables
    assert "alembic_version" in tables
    assert current_revision(fresh_schema) == HEAD


def test_upgrade_is_idempotent(fresh_schema) -> None:
    upgrade_database(fresh_schema)
    before = _tables(fresh_schema)
    upgrade_database(fresh_schema)
    assert _tables(fresh_schema) == before
    assert current_revision(fresh_schema) == HEAD


def test_downgrade_empties_schema_and_upgrade_recovers(fresh_schema) -> None:
    upgrade_database(fresh_schema)
    downgrade_database(fresh_schema)

    remaining = _tables(fresh_schema)
    assert set(metadata.tables).isdisjoint(remaining)
    assert current_revision(fresh_schema) is None

    upgrade_database(fresh_schema)
    assert set(metadata.tables) <= _tables(fresh_schema)
    assert current_revision(fresh_schema) == HEAD


def test_create_schema_runs_the_migration_path(fresh_schema) -> None:
    create_schema(fresh_schema)
    assert current_revision(fresh_schema) == HEAD


def test_0003_backfills_redeemed_invites_and_0004_keeps_them_exhausted(fresh_schema) -> None:
    """A code redeemed before the upgrade must not be re-activated by the upgrade."""
    from uuid import uuid4

    upgrade_database(fresh_schema, "0002")
    user_id = str(uuid4())
    with fresh_schema.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, email, password_hash, status, created_at) "
                "VALUES (:id, :email, '!', 'active', now())"
            ),
            {"id": user_id, "email": "legacy-invite@example.com"},
        )
        conn.execute(
            text(
                "INSERT INTO invite_codes "
                "(id, code_hash, note, created_at, used_at, used_by_user_id) "
                "VALUES (gen_random_uuid(), :hash, '', now(), now(), :uid)"
            ),
            {"hash": b"legacy-invite-hash".ljust(32, b"0"), "uid": user_id},
        )

    upgrade_database(fresh_schema)
    with fresh_schema.connect() as conn:
        row = conn.execute(
            text("SELECT max_uses, uses FROM invite_codes")
        ).mappings().one()
        assert row["max_uses"] == 1
        assert row["uses"] == 1
        # The new consume predicate (`uses < max_uses`) therefore refuses a replay.
        replay = conn.execute(
            text(
                "UPDATE invite_codes SET uses = uses + 1 "
                "WHERE uses < max_uses RETURNING uses"
            )
        ).one_or_none()
        assert replay is None
