"""Alembic environment. Migrations are plain SQL (op.execute); no ORM models."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from aegis_common.pg import sqlalchemy_url
from aegis_common.settings import get_settings

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

URL, CONNECT_ARGS = sqlalchemy_url(get_settings().database_url)


def run_migrations_offline() -> None:
    context.configure(url=URL, target_metadata=None, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def _run(connection) -> None:  # type: ignore[no-untyped-def]
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(URL, connect_args=CONNECT_ARGS)
    async with engine.connect() as conn:
        await conn.run_sync(_run)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
