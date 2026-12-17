"""Persisted owner eligibility for a waiting bridge and its independent inactivity sweep."""

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import Account, HttpBridgeOperationRecord, HttpBridgeSessionAlias, HttpBridgeSessionRecord
from app.db.session import SessionLocal
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeSessionCoordinator
from app.modules.proxy.durable_bridge_repository import DurableBridgeRepository, OwnerRetirement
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
        anchored = await repo.retire_continuity_owner_if_unavailable(
            session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=epoch + 90, client_anchor=True
        )
        assert anchored is OwnerRetirement.OWNER_AVAILABLE
        assert await repo.retire_stale_unavailable_bridge_owners(now - timedelta(hours=6), now=now) == int(sweep)
        if sweep:
            await db.execute(update(HttpBridgeSessionRecord).values(continuity_abandoned_at=None))
            await db.commit()
        retirement = await repo.retire_continuity_owner_if_unavailable(
            session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=epoch + 90
        )
        assert retirement is (OwnerRetirement.RETIRED if immediate else OwnerRetirement.OWNER_AVAILABLE)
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
        retirement = await DurableBridgeRepository(db).retire_continuity_owner_if_unavailable(
            session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=2**31
        )
        assert retirement is OwnerRetirement.OWNER_AVAILABLE
    assert (await _lookup(coordinator)).account_id == MEMBER_ID


async def test_member_retirement_reports_each_outcome(db_setup):
    """R9: the request path tells a retirement from a lost race, a racing winner and an available owner."""
    await _seed("http://127.0.0.1:9", with_chatgpt=False)
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    session_id = await _claim(coordinator, account_id=MEMBER_ID)
    retire = coordinator.retire_continuity_owner_if_unavailable
    assert await retire(session_id=session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=2**31) is (
        OwnerRetirement.OWNER_AVAILABLE
    )
    async with SessionLocal() as db:
        await db.execute(update(Account).values(member_hold_reason="auth"))
        await db.commit()
    assert await retire(session_id=session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=2**31) is (
        OwnerRetirement.RETIRED
    )
    assert await retire(session_id=session_id, expected_account_id=MEMBER_ID, recovery_deadline_epoch=2**31) is (
        OwnerRetirement.ALREADY_RETIRED
    )
    other = await _claim(coordinator, account_id=MEMBER_ID, key="thread-2")
    async with SessionLocal() as db:
        # The row moved to another owner after the caller read it: the guarded write matches nothing.
        await db.execute(
            update(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.id == other).values(account_id=None)
        )
        await db.commit()
    assert await retire(session_id=other, expected_account_id=MEMBER_ID, recovery_deadline_epoch=2**31) is (
        OwnerRetirement.CAS_LOST
    )


@pytest.mark.parametrize("pin", ["operation", "alias", "cleared_anchor", "live", "successor", "reclaimed"])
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
        elif pin in {"successor", "reclaimed"}:
            await db.execute(update(HttpBridgeSessionRecord).values(owner_epoch=2))
        await db.commit()
        if pin != "live":
            await DurableBridgeRepository(db).release_session(
                session_id=session_id,
                instance_id="instance-a",
                owner_epoch=1 if pin not in {"successor", "reclaimed"} else 2,
                draining=False,
            )
        # "successor": another claim advanced the epoch past ours; "reclaimed": our own later claim, still unused.
        released = await DurableBridgeRepository(db).release_unsent_member(
            session_id=session_id, account_id=MEMBER_ID, owner_epoch=2 if pin == "reclaimed" else 1
        )
    assert released is (pin == "reclaimed")
    lookup = await _lookup(coordinator)
    assert (lookup.account_id if lookup is not None else None) == (None if released else MEMBER_ID)


@pytest.mark.parametrize("own_operation", [True, False], ids=["registered", "unregistered"])
@pytest.mark.parametrize(
    "pin",
    [
        None,
        "own_turn_state",
        "other_operation",
        "alias",
        "turn_state",
        "persisted_response",
        "recovery",
        "other_owner",
        "row_owner",
    ],
)
async def test_refused_operation_rebind_moves_only_an_unused_row(db_setup, pin, own_operation):
    """The class-(b) rebind moves the member's unused row (and the request's own operation), or nothing.

    The fence holds whether or not the refused first turn registered an operation; a pinned row is not wiped.
    """
    from app.db.models import HttpBridgeRecoveryAttemptRecord, HttpBridgeRecoveryAttemptState
    from tests.integration.test_codex_lb_member_paths import CHATGPT_ID

    await _seed("http://127.0.0.1:9", with_chatgpt=True)
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    # "persisted_response" is the restart case: the row kept continuity that no in-memory session remembers.
    session_id = await _claim(
        coordinator, account_id=MEMBER_ID, latest_response_id="resp_old" if pin == "persisted_response" else None
    )
    async with SessionLocal() as db:
        if own_operation:
            db.add(
                HttpBridgeOperationRecord(
                    operation_id="op_new",
                    session_id=session_id,
                    request_fingerprint="new",
                    account_id=CHATGPT_ID if pin == "other_owner" else MEMBER_ID,
                    state="submitted",
                )
            )
        if pin == "row_owner":
            # The row already belongs to someone other than the refusing member.
            await db.execute(update(HttpBridgeSessionRecord).values(account_id=CHATGPT_ID))
        if pin == "other_operation" or (pin == "other_owner" and not own_operation):
            # A competing submitted operation on the same row (the ordinary-route race).
            db.add(
                HttpBridgeOperationRecord(
                    operation_id="op_prev",
                    session_id=session_id,
                    request_fingerprint="prev",
                    account_id=MEMBER_ID,
                    state="submitted",
                )
            )
        elif pin == "alias":
            db.add(
                HttpBridgeSessionAlias(
                    session_id=session_id,
                    alias_kind="turn_state",
                    alias_value="kept",
                    alias_hash="hash",
                    api_key_scope="key-1",
                )
            )
        elif pin == "turn_state":
            await db.execute(update(HttpBridgeSessionRecord).values(latest_turn_state="kept"))
        elif pin == "own_turn_state":
            # The turn state the proxy synthesized for the refused request itself, with its alias.
            await db.execute(update(HttpBridgeSessionRecord).values(latest_turn_state="own"))
            db.add(
                HttpBridgeSessionAlias(
                    session_id=session_id,
                    alias_kind="turn_state",
                    alias_value="own",
                    alias_hash="own-hash",
                    api_key_scope="key-1",
                )
            )
        elif pin == "recovery":
            db.add(
                HttpBridgeRecoveryAttemptRecord(
                    session_id=session_id,
                    request_fingerprint="prev",
                    request_id="req-prev",
                    state=HttpBridgeRecoveryAttemptState.REPLAYED,
                )
            )
        await db.commit()
    moved = await coordinator.rebind_session_account(
        session_id=session_id,
        api_key_id="key-1",
        instance_id="instance-a",
        owner_epoch=1,
        account_id=CHATGPT_ID,
        clear_continuity=True,
        expected_latest_turn_state="own",
        refused_member_id=MEMBER_ID,
        rejected_operation_id="op_new" if own_operation else None,
    )
    assert moved is (pin in {None, "own_turn_state"})
    async with SessionLocal() as db:
        row = await db.get(HttpBridgeSessionRecord, session_id)
        operations = {op.operation_id: op.account_id for op in await db.scalars(select(HttpBridgeOperationRecord))}
        aliases = (await db.scalars(select(HttpBridgeSessionAlias.alias_value))).all()
    assert row is not None
    assert row.account_id == (CHATGPT_ID if moved or pin == "row_owner" else MEMBER_ID)
    if own_operation:
        assert operations["op_new"] == (CHATGPT_ID if moved or pin == "other_owner" else MEMBER_ID)
    # Session and every other operation never split across accounts.
    assert operations.get("op_prev", row.account_id) == row.account_id
    if not moved:  # fail closed without wiping
        assert row.latest_response_id == ("resp_old" if pin == "persisted_response" else None)
        assert row.latest_turn_state == ("kept" if pin == "turn_state" else None)
        assert ("kept" in aliases) is (pin == "alias")


@pytest.mark.parametrize(("reason", "retired"), [("auth", True), ("no_capacity", False)])
async def test_member_sweep_reads_the_hold_not_a_stray_reset(db_setup, reason, retired):
    """A member's hold has its own horizon: a future ``reset_at`` on the row does not shield an auth hold."""
    await _seed("http://127.0.0.1:9", with_chatgpt=False)
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    await _claim(coordinator, account_id=MEMBER_ID)
    await _age_row(SessionLocal, seconds=7 * 3600)
    now = utcnow()
    epoch = naive_utc_to_epoch(now)
    async with SessionLocal() as db:
        await db.execute(
            update(Account).values(member_hold_reason=reason, member_hold_until=epoch + 60, reset_at=epoch + 3600)
        )
        await db.commit()
        swept = await DurableBridgeRepository(db).retire_stale_unavailable_bridge_owners(
            now - timedelta(hours=6), now=now
        )
    assert swept == int(retired)
