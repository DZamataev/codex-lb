from __future__ import annotations

import pytest
import sqlalchemy as sa
from alembic import command
from anyio import to_thread
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config.settings import get_settings
from app.db.migrate import _build_alembic_config, run_upgrade
from app.db.session import SessionLocal

pytestmark = pytest.mark.integration

_PARENT = "20261216_000000_add_codex_lb_upstream_members"
_REVISION = "20261217_000000_add_account_auto_preserve"
_COLUMNS = {
    "auto_preserve_enabled",
    "auto_preserve_armed_at",
    "auto_preserved_at",
    "auto_preserve_previous_policy",
    "auto_preserve_fault_count",
    "auto_preserve_attempt_count",
    "auto_preserve_top_codes",
}
_INSERT_ACCOUNT = text(
    """
    INSERT INTO accounts (
        id, email, plan_type, codex_installation_id, routing_policy, kind,
        access_token_encrypted, refresh_token_encrypted, id_token_encrypted,
        last_refresh, created_at, status, limit_warmup_enabled, security_work_authorized,
        delete_history_requested
    ) VALUES (
        :id, :email, :plan_type, :installation_id, 'normal', :kind, :token, :token, :token,
        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'active', false, false, false
    )
    """
)


async def _columns(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        return await conn.run_sync(lambda sync: {column["name"] for column in sa.inspect(sync).get_columns("accounts")})


async def _exercise_auto_preserve_migration(db_url: str) -> None:
    await to_thread.run_sync(lambda: run_upgrade(db_url, _PARENT, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            for index, kind in enumerate(("chatgpt", "codex_lb"), start=1):
                await conn.execute(
                    _INSERT_ACCOUNT,
                    {
                        "id": f"{kind}-1",
                        "email": f"{kind}@example.com",
                        "plan_type": "plus" if kind == "chatgpt" else "codex_lb",
                        "installation_id": f"00000000-0000-4000-8000-00000000000{index}",
                        "kind": kind,
                        "token": b"x",
                    },
                )

        await to_thread.run_sync(lambda: run_upgrade(db_url, _REVISION, bootstrap_legacy=False))
        assert _COLUMNS <= await _columns(engine)
        async with engine.connect() as conn:
            rows = {
                row.id: row
                for row in (
                    await conn.execute(
                        text(
                            "SELECT id, auto_preserve_enabled, auto_preserve_armed_at, auto_preserved_at, "
                            "routing_policy FROM accounts"
                        )
                    )
                ).all()
            }
        assert bool(rows["chatgpt-1"].auto_preserve_enabled) is False
        assert rows["chatgpt-1"].auto_preserve_armed_at is None
        # Members are backfilled on and armed at the upgrade.
        assert bool(rows["codex_lb-1"].auto_preserve_enabled) is True
        assert rows["codex_lb-1"].auto_preserve_armed_at is not None
        assert rows["codex_lb-1"].auto_preserved_at is None
        assert rows["codex_lb-1"].routing_policy == "normal"

        config = _build_alembic_config(db_url)
        await to_thread.run_sync(lambda: command.downgrade(config, _PARENT))
        assert not _COLUMNS & await _columns(engine)
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT COUNT(*) FROM accounts"))).scalar_one() == 2

        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert _COLUMNS <= await _columns(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_auto_preserve_migration_sqlite_backfill_up_and_down(tmp_path):
    await _exercise_auto_preserve_migration(f"sqlite+aiosqlite:///{tmp_path / 'auto-preserve.sqlite'}")


@pytest.mark.asyncio
@pytest.mark.skipif(
    not get_settings().database_url.startswith("postgresql+"),
    reason="PostgreSQL-only: needs a throwaway CODEX_LB_TEST_DATABASE_URL",
)
async def test_auto_preserve_migration_postgresql_backfill_up_and_down(db_setup):
    async with SessionLocal() as session:
        await session.execute(text("DROP SCHEMA public CASCADE"))
        await session.execute(text("CREATE SCHEMA public"))
        await session.commit()
    await _exercise_auto_preserve_migration(get_settings().database_url)
