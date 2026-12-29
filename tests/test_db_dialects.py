"""Postgres as an optional backend (issue 523): the dialect-neutral pieces.

No Postgres server is needed here. Each Postgres statement is compiled against
SQLAlchemy's postgresql dialect, and each SQLite path is checked to be what it
was before the change. A later PR runs the whole suite against Postgres.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateIndex

from cabal.core import db
from cabal.core.models import Agent, Conversation, DelegationBudget


def _session(dialect: str) -> SimpleNamespace:
    return SimpleNamespace(bind=SimpleNamespace(dialect=SimpleNamespace(name=dialect)))


# ---- URLs --------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["sqlite+aiosqlite:////data/cabal.db", "sqlite:////data/cabal.db", "sqlite+aiosqlite:///:memory:"],
)
def test_a_sqlite_url_is_unchanged_for_the_app(url: str) -> None:
    assert db.async_db_url(url) == url


def test_a_sqlite_url_for_alembic_is_what_it_was() -> None:
    assert db.sync_db_url("sqlite+aiosqlite:////data/cabal.db") == "sqlite:////data/cabal.db"
    assert db.sync_db_url("sqlite:////data/cabal.db") == "sqlite:////data/cabal.db"


@pytest.mark.parametrize(
    "url",
    [
        "postgres://u:p@db:5432/cabal",
        "postgresql://u:p@db:5432/cabal",
        "postgresql+asyncpg://u:p@db:5432/cabal",
        "postgresql+psycopg://u:p@db:5432/cabal",
    ],
)
def test_any_postgres_url_maps_to_asyncpg_for_the_app_and_psycopg_for_alembic(url: str) -> None:
    assert db.async_db_url(url) == "postgresql+asyncpg://u:p@db:5432/cabal"
    assert db.sync_db_url(url) == "postgresql+psycopg://u:p@db:5432/cabal"


def test_a_postgres_url_without_the_extra_names_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(RuntimeError, match=r"tenish-cabal\[postgres\]"):
        db.make_engine("postgresql://u:p@db/cabal")


@pytest.mark.asyncio
async def test_a_sqlite_engine_still_gets_its_pragmas() -> None:
    from sqlalchemy import text

    from cabal.core.db_pragmas import install_sqlite_pragmas

    engine = db.make_engine("sqlite+aiosqlite:///:memory:")
    install_sqlite_pragmas(engine)
    async with engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA foreign_keys"))).scalar_one() == 1
        assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar_one() == 5000
    await engine.dispose()


# ---- upserts -----------------------------------------------------------------


def _upsert_sql(dialect: str) -> str:
    stmt = db.upsert_insert(_session(dialect), DelegationBudget).values(session_key="k", count=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=[DelegationBudget.session_key], set_={"count": stmt.excluded.count}
    )
    compile_with = postgresql.dialect() if dialect == "postgresql" else sqlite.dialect()
    return str(stmt.compile(dialect=compile_with))


def test_the_upsert_compiles_on_both_backends() -> None:
    assert "ON CONFLICT (session_key) DO UPDATE" in _upsert_sql("sqlite")
    assert "ON CONFLICT (session_key) DO UPDATE" in _upsert_sql("postgresql")


def test_an_unbound_session_reads_as_sqlite() -> None:
    assert db.dialect_name(SimpleNamespace(bind=None)) == "sqlite"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_budget_bump_keeps_the_larger_count_on_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    # Postgres has no two-argument max; the scalar is greatest().
    from cabal.core import budget_store

    seen: list[str] = []

    class _Session:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        async def execute(self, stmt):
            seen.append(str(stmt.compile(dialect=postgresql.dialect())))

        async def commit(self):
            pass

    class _Open:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(budget_store, "open_session", lambda _sm: _Open())
    await budget_store.SqliteDelegationBudgetStore(None).bump("k", 3)  # type: ignore[arg-type]
    assert "greatest(delegation_budgets.count, excluded.count)" in seen[0]


# ---- partial indexes ---------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "name", "where"),
    [
        (Agent, "idx_agents_name_active", "status = 'active'"),
        (Conversation, "idx_conversations_escalation", "cabal_escalated_from IS NOT NULL"),
        (Conversation, "idx_conversations_parent", "parent_task_id IS NOT NULL"),
    ],
)
def test_each_partial_index_stays_partial_on_both_backends(table, name: str, where: str) -> None:
    index = next(i for i in table.__table__.indexes if i.name == name)
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        assert f"WHERE {where}" in str(CreateIndex(index).compile(dialect=dialect))


# ---- ListTasks ordering ------------------------------------------------------


def _request(dialect: str) -> SimpleNamespace:
    bind = SimpleNamespace(dialect=SimpleNamespace(name=dialect))
    sessionmaker = SimpleNamespace(kw={"bind": bind})
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(sessionmaker=sessionmaker)))


def test_list_tasks_orders_by_julianday_on_sqlite_and_epoch_on_postgres() -> None:
    from cabal.core.routes import a2a_v1

    on_sqlite = a2a_v1._status_time(_request("sqlite"))
    on_pg = a2a_v1._status_time(_request("postgresql"))
    assert str(on_sqlite.compile(dialect=sqlite.dialect())) == "julianday(conversations.updated_at)"
    assert "EXTRACT(epoch FROM conversations.updated_at)" in str(on_pg.compile(dialect=postgresql.dialect()))


def test_the_status_timestamp_filter_value_matches_each_key() -> None:
    from datetime import UTC, datetime

    from cabal.core.routes import a2a_v1

    when = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    assert a2a_v1._status_time_at(_request("postgresql"), when) == when.timestamp()
    on_sqlite = a2a_v1._status_time_at(_request("sqlite"), when)
    assert str(on_sqlite.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})) == (
        "julianday('2026-12-02 12:00:00')"
    )
