"""Persisted owner eligibility for a waiting bridge and its independent inactivity sweep."""

from datetime import timedelta

import pytest
from sqlalchemy import update

from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import Account, HttpBridgeOperationRecord, HttpBridgeSessionAlias, HttpBridgeSessionRecord
from app.db.session import SessionLocal
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeSessionCoordinator
from app.modules.proxy.durable_bridge_repository import DurableBridgeRepository
from tests.integration.test_codex_lb_member_paths import MEMBER_ID, _seed
from tests.unit.test_durable_bridge_owner_retirement import _age_row, _claim, _lookup

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("reason", "offset", "immediate", "sweep"),
    [
        (None, None, False, False),
        ("auth", -60, True, True),
        ("no_capacity", 60, True, False),
        ("key_limit", 0, False, False),
        ("key_limit", 6 * 3600, True, False),
        ("key_limit", 6 * 3600 + 1, True, True),
    ],
)
async def test_member_retirement_horizons(db_setup, reason, offset, immediate, sweep):
    await _seed("http://127.0.0.1:9", with_chatgpt=False)
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    session_id = await _claim(coordinator, account_id=MEMBER_ID)
    await _age_row(SessionLocal, seconds=7 * 3600)
    now = utcnow()
    epoch = naive_utc_to_epoch(now)
    async with SessionLocal() as db:
        await db.execute(
            update(Account).values(
                member_hold_reason=reason, member_hold_until=None if offset is None else epoch + offset
            )
        )
        await db.commit()
        repo = DurableBridgeRepository(db)
        assert not await repo.retire_continuity_owner_if_unavailable(
            session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=epoch + 90, client_anchor=True
        )
        assert await repo.retire_stale_unavailable_bridge_owners(now - timedelta(hours=6), now=now) == int(sweep)
        if sweep:
            await db.execute(update(HttpBridgeSessionRecord).values(continuity_abandoned_at=None))
            await db.commit()
        assert (
            await repo.retire_continuity_owner_if_unavailable(
                session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=epoch + 90
            )
            is immediate
        )
    assert (await _lookup(coordinator)).continuity_abandoned is immediate


async def test_member_retirement_reads_concurrent_clear_under_lock(db_setup):
    await _seed("http://127.0.0.1:9", with_chatgpt=False)
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    session_id = await _claim(coordinator, account_id=MEMBER_ID)
    async with SessionLocal() as db:
        await db.execute(update(Account).values(member_hold_reason="auth"))
        await db.commit()
        cached = await db.get(Account, MEMBER_ID)
        await db.commit()
        async with SessionLocal() as poll:
            await poll.execute(update(Account).values(member_hold_reason=None, member_hold_version=1))
            await poll.commit()
        assert cached is not None and cached.member_hold_reason == "auth"
        assert not await DurableBridgeRepository(db).retire_continuity_owner_if_unavailable(
            session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=2**31
        )
    assert (await _lookup(coordinator)).account_id == MEMBER_ID


@pytest.mark.parametrize("pin", ["operation", "alias", "cleared_anchor", "live", "successor"])
async def test_unsent_claim_cleanup_preserves_independent_ownership(db_setup, pin):
    await _seed("http://127.0.0.1:9", with_chatgpt=False)
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    session_id = await _claim(coordinator, account_id=MEMBER_ID, latest_response_id=None)
    async with SessionLocal() as db:
        if pin == "operation":
            db.add(
                HttpBridgeOperationRecord(
                    operation_id="op_other", session_id=session_id, request_fingerprint="other", state="submitted"
                )
            )
        elif pin == "alias":
            db.add(
                HttpBridgeSessionAlias(
                    session_id=session_id,
                    alias_kind="turn_state",
                    alias_value="other",
                    alias_hash="hash",
                    api_key_scope="key-1",
                )
            )
        elif pin == "cleared_anchor":
            await db.execute(update(HttpBridgeSessionRecord).values(latest_turn_state="retained"))
        elif pin == "successor":
            await db.execute(update(HttpBridgeSessionRecord).values(owner_epoch=2))
        await db.commit()
        if pin != "live":
            await DurableBridgeRepository(db).release_session(
                session_id=session_id,
                instance_id="instance-a",
                owner_epoch=2 if pin == "successor" else 1,
                draining=False,
            )
        assert not await DurableBridgeRepository(db).release_unsent_member(session_id=session_id, account_id=MEMBER_ID)
    assert (await _lookup(coordinator)).account_id == MEMBER_ID
