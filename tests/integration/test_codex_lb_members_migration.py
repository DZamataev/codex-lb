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

_PARENT = "20261214_010000_add_account_subscription_info"
_REVISION = "20261216_000000_add_codex_lb_upstream_members"
_MEMBER_COLUMNS = {
    "kind",
    "upstream_base_url",
    "upstream_key_generation",
    "member_hold_reason",
    "member_hold_until",
    "member_hold_level",
    "member_hold_version",
}
_INSERT_ACCOUNT = text(
    """
    INSERT INTO accounts (
        id, email, plan_type, codex_installation_id, routing_policy,
        access_token_encrypted, refresh_token_encrypted, id_token_encrypted,
        last_refresh, created_at, status, limit_warmup_enabled, security_work_authorized,
        delete_history_requested
    ) VALUES (
        :id, :email, :plan_type, :installation_id, 'normal', :token, :token, :token,
        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'active', false, false, false
    )
    """
)


async def _columns(engine: AsyncEngine, table: str) -> set[str]:
    async with engine.connect() as conn:
        return await conn.run_sync(lambda sync: {column["name"] for column in sa.inspect(sync).get_columns(table)})


async def _exercise_member_migration(db_url: str) -> None:
    await to_thread.run_sync(lambda: run_upgrade(db_url, _PARENT, bootstrap_legacy=False))
    engine = create_async_engine(db_url, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                _INSERT_ACCOUNT,
                {
                    "id": "seat-1",
                    "email": "seat@example.com",
                    "plan_type": "plus",
                    "installation_id": "00000000-0000-4000-8000-000000000001",
                    "token": b"x",
                },
            )
            await conn.execute(
                text(
                    "INSERT INTO usage_history (account_id, recorded_at, used_percent) "
                    "VALUES ('seat-1', CURRENT_TIMESTAMP, 5.0)"
                )
            )

        await to_thread.run_sync(lambda: run_upgrade(db_url, _REVISION, bootstrap_legacy=False))
        assert _MEMBER_COLUMNS <= await _columns(engine, "accounts")
        assert "capacity_credits" in await _columns(engine, "usage_history")
        async with engine.connect() as conn:
            backfilled = (
                await conn.execute(
                    text(
                        "SELECT kind, upstream_key_generation, member_hold_level, member_hold_version "
                        "FROM accounts WHERE id = 'seat-1'"
                    )
                )
            ).one()
            assert tuple(backfilled) == ("chatgpt", 0, 0, 0)
            assert (await conn.execute(text("SELECT capacity_credits FROM usage_history"))).scalar_one() is None

        async with engine.begin() as conn:
            await conn.execute(
                _INSERT_ACCOUNT,
                {
                    "id": "codex_lb_1",
                    "email": "codex-lb+1@clb.example.com.invalid",
                    "plan_type": "codex_lb",
                    "installation_id": "00000000-0000-4000-8000-000000000002",
                    "token": b"x",
                },
            )
            await conn.execute(text("UPDATE accounts SET kind = 'codex_lb' WHERE id = 'codex_lb_1'"))

        config = _build_alembic_config(db_url)
        with pytest.raises(RuntimeError, match="Delete them in the dashboard"):
            await to_thread.run_sync(lambda: command.downgrade(config, _PARENT))
        assert _MEMBER_COLUMNS <= await _columns(engine, "accounts")

        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM accounts WHERE id = 'codex_lb_1'"))
        await to_thread.run_sync(lambda: command.downgrade(config, _PARENT))
        assert not _MEMBER_COLUMNS & await _columns(engine, "accounts")
        assert "capacity_credits" not in await _columns(engine, "usage_history")
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT COUNT(*) FROM usage_history"))).scalar_one() == 1

        await to_thread.run_sync(lambda: run_upgrade(db_url, "head", bootstrap_legacy=False))
        assert _MEMBER_COLUMNS <= await _columns(engine, "accounts")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_member_migration_sqlite_populated_up_down_and_refusal(tmp_path):
    await _exercise_member_migration(f"sqlite+aiosqlite:///{tmp_path / 'members.sqlite'}")


@pytest.mark.asyncio
@pytest.mark.skipif(
    not get_settings().database_url.startswith("postgresql+"),
    reason="PostgreSQL-only: needs a throwaway CODEX_LB_TEST_DATABASE_URL",
)
async def test_member_migration_postgresql_populated_up_down_and_refusal(db_setup):
    async with SessionLocal() as session:
        await session.execute(text("DROP SCHEMA public CASCADE"))
        await session.execute(text("CREATE SCHEMA public"))
        await session.commit()
    await _exercise_member_migration(get_settings().database_url)
