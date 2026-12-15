"""Alembic environment for the hosted Core schema.

The production path never embeds a URL in alembic.ini: the connection is either
handed over by vidnote.adapters.db.migrations.run_migrations (web --init, tests) or
resolved from VIDNOTE_DATABASE_URL / VIDNOTE_POSTGRES_* like the rest of the service.
"""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine, pool

from vidnote.adapters.db.core import metadata
from vidnote.config import resolve_database_url

target_metadata = metadata


def _database_url() -> str:
    configured = context.config.get_main_option("sqlalchemy.url")
    if configured:
        return configured
    env_url = os.environ.get("VIDNOTE_DATABASE_URL", "").strip()
    if env_url:
        return env_url
    return str(resolve_database_url() or "")


def run_migrations_offline() -> None:
    url = _database_url()
    if not url:
        raise RuntimeError("Alembic 离线模式需要 VIDNOTE_DATABASE_URL 或 --sql 的数据库地址")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
        return

    url = _database_url()
    if not url:
        raise RuntimeError("Alembic 需要 VIDNOTE_DATABASE_URL 或 VIDNOTE_POSTGRES_* 指向 Postgres")
    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with engine.connect() as live_connection:
            context.configure(
                connection=live_connection, target_metadata=target_metadata, compare_type=True
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
