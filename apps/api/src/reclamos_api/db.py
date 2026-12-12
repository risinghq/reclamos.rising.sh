import hashlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Any

import asyncpg
from rqueue.migrations import migrate  # pyright: ignore[reportMissingTypeStubs]

SCHEMA_SQL = files("reclamos_api").joinpath("schema.sql")

# Advisory lock key for applying schema.sql, distinct from rqueue's namespace.
_SCHEMA_LOCK_KEY = 0x5245_434C  # "RECL"


async def prepare_database(connection: Any, *, queue_schema: str) -> None:
    """Apply the app schema when it changed, then install rqueue's packaged schema.

    schema.sql takes AccessExclusive locks even when every statement is a
    no-op, so running it beside a sync that holds row locks deadlocks one of
    them. The checksum of the applied script is stored, and a process that
    finds it current runs no DDL.
    """
    sql = SCHEMA_SQL.read_text(encoding="utf-8")
    checksum = hashlib.sha256(sql.encode()).hexdigest()
    if await _applied_checksum(connection) != checksum:
        await connection.execute("SELECT pg_advisory_lock($1)", _SCHEMA_LOCK_KEY)
        try:
            if await _applied_checksum(connection) != checksum:
                await _apply_schema(connection, sql, checksum)
        finally:
            await connection.execute("SELECT pg_advisory_unlock($1)", _SCHEMA_LOCK_KEY)
    await migrate(connection, schema=queue_schema)


async def _applied_checksum(connection: Any) -> str | None:
    if await connection.fetchval("SELECT to_regclass('app_schema')") is None:
        return None
    return await connection.fetchval("SELECT checksum FROM app_schema")


async def _apply_schema(connection: Any, sql: str, checksum: str) -> None:
    async with connection.transaction():
        await connection.execute(sql)
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS app_schema ("
            "id boolean PRIMARY KEY DEFAULT true CHECK (id), checksum text NOT NULL)"
        )
        await connection.execute(
            "INSERT INTO app_schema (checksum) VALUES ($1) "
            "ON CONFLICT (id) DO UPDATE SET checksum = EXCLUDED.checksum",
            checksum,
        )


@asynccontextmanager
async def database_pool(database_url: str, *, queue_schema: str) -> AsyncGenerator[Any]:
    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=5)
    try:
        async with pool.acquire() as connection:
            await prepare_database(connection, queue_schema=queue_schema)
        yield pool
    finally:
        await pool.close()
