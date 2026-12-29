"""SQLAlchemy 2.0 async engine, on SQLite (the default) or Postgres (issue 523).

The engine is constructed once per process. Tests substitute an in-memory
SQLite URL; the daemon defaults to a file under `data/`.

Postgres is optional and only used when `CABAL_DB_URL` names it. The app runs
on asyncpg and alembic on psycopg, so a Postgres URL is normalised per side:
`async_db_url` for the engine, `sync_db_url` for migrations. Both drivers come
from the `postgres` extra. A SQLite URL passes through both exactly as before.

Litestream replication runs as a sidecar in SQLite deployments and is
invisible to this module (it operates against the file directly).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def effective_db_url(url: str | None = None) -> str:
    """The URL cabal will open: explicit, else ``CABAL_DB_URL``, else
    ``<state_root>/data/cabal.db`` (#211). One function so every caller —
    the engine, migrations, the startup logs and ``cbl reset-auth`` — agrees."""
    from cabal.config.home import default_db_url

    return url or os.environ.get("CABAL_DB_URL") or default_db_url()


# The Postgres schemes a caller may write, and the driver each side uses.
_PG_SCHEMES = ("postgres://", "postgresql://", "postgresql+asyncpg://", "postgresql+psycopg://")
_PG_ASYNC = "postgresql+asyncpg://"
_PG_SYNC = "postgresql+psycopg://"


def is_postgres(url: str) -> bool:
    return url.startswith(_PG_SCHEMES)


def _with_scheme(url: str, scheme: str) -> str:
    return scheme + url.split("://", 1)[1]


def async_db_url(url: str | None = None) -> str:
    """`effective_db_url` for the app's async engine: any Postgres scheme becomes
    asyncpg. Anything else is returned unchanged."""
    url = effective_db_url(url)
    return _with_scheme(url, _PG_ASYNC) if is_postgres(url) else url


def sync_db_url(url: str | None = None) -> str:
    """`effective_db_url` with the async driver swapped for a sync one, for
    alembic (which is sync): aiosqlite becomes the stdlib driver, and any
    Postgres scheme becomes psycopg. Importable so the migration default is
    testable: `migrations/env.py` runs migrations when imported, so its own
    lines cannot be (#215)."""
    url = effective_db_url(url)
    if is_postgres(url):
        return _with_scheme(url, _PG_SYNC)
    return url.replace("sqlite+aiosqlite://", "sqlite://", 1)


def _require_postgres_drivers() -> None:
    """Fail with the fix, not a bare ModuleNotFoundError, when a Postgres URL is
    configured on an install without the `postgres` extra."""
    import importlib.util

    missing = [name for name in ("asyncpg", "psycopg") if importlib.util.find_spec(name) is None]
    if missing:
        raise RuntimeError(
            f"CABAL_DB_URL names Postgres but {', '.join(missing)} is not installed; "
            "install the postgres extra: pip install 'tenish-cabal[postgres]'"
        )


def make_engine(url: str | None = None, *, echo: bool = False) -> AsyncEngine:
    """Create an async engine for the given SQLite or Postgres URL.

    SQLite: pragmas (foreign_keys, journal_mode=WAL, synchronous=NORMAL) are
    applied on every connect via `connect_args` + an event listener registered
    in `cabal.core.db_pragmas`.

    Postgres: every connection's session runs in UTC. The columns are
    `timestamptz` and cabal writes some naive UTC values; Postgres reads a
    naive value in the session's zone, so a server or role default other than
    UTC would shift those times without an error.
    """
    url = async_db_url(url)
    if is_postgres(url):
        _require_postgres_drivers()
        return create_async_engine(
            url,
            echo=echo,
            connect_args={"server_settings": {"timezone": "UTC"}},
            pool_pre_ping=True,
        )
    return create_async_engine(
        url,
        echo=echo,
        # SQLite + asyncio requires future=True (default in SA 2.0) and
        # connect_args to opt out of same-thread checks.
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@asynccontextmanager
async def open_session(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with sessionmaker() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def dialect_name(session: AsyncSession) -> str:
    """The backend a session talks to: "sqlite" or "postgresql". An unbound
    session (none in cabal today) reads as SQLite, the behaviour before issue 523."""
    bind = session.bind
    if bind is None:
        return "sqlite"
    return bind.dialect.name


def upsert_insert(session: AsyncSession, table: Any) -> Any:
    """An INSERT for `table` that takes `.on_conflict_do_update(...)`, for the
    session's backend. SQLite and Postgres spell the clause the same way, with
    the same arguments and the same `.excluded`, so the caller writes it once."""
    if dialect_name(session) == "postgresql":
        return postgresql.insert(table)
    return sqlite.insert(table)


def sessionmaker_dialect(sessionmaker: async_sessionmaker[AsyncSession]) -> str:
    """The backend a sessionmaker's sessions talk to, without opening one.
    Falls back to "sqlite" for a sessionmaker built without a bind (tests)."""
    bind = sessionmaker.kw.get("bind")
    return bind.dialect.name if bind is not None else "sqlite"
