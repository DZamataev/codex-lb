from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

import pytest
from sqlalchemy import insert

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, RequestLog
from app.db.session import SessionLocal
from app.modules.accounts.auto_preserve import run_auto_preserve_pass
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.account_cache import get_account_selection_cache

pytestmark = pytest.mark.integration


async def _seed_account(
    account_id: str,
    *,
    kind: str = "codex_lb",
    routing_policy: str = "normal",
    enabled: bool = True,
    armed_at: datetime | None = None,
    delete_requested_at: datetime | None = None,
) -> None:
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        session.add(
            Account(
                id=account_id,
                kind=kind,
                email=f"{account_id}@example.com",
                plan_type="codex_lb" if kind == "codex_lb" else "plus",
                upstream_base_url="https://member.example.com" if kind == "codex_lb" else None,
                routing_policy=routing_policy,
                access_token_encrypted=encryptor.encrypt("access"),
                refresh_token_encrypted=encryptor.encrypt("refresh"),
                id_token_encrypted=encryptor.encrypt("id"),
                last_refresh=utcnow(),
                status=AccountStatus.ACTIVE,
                delete_requested_at=delete_requested_at,
                auto_preserve_enabled=enabled,
                auto_preserve_armed_at=armed_at,
            )
        )
        await session.commit()


async def _insert_logs(
    account_id: str,
    *,
    at: datetime,
    successes: int = 0,
    errors: Sequence[tuple[str, str, int]] = (),
) -> None:
    """``errors`` holds ``(status, error_code, count)`` tuples."""
    rows: list[dict[str, object]] = []
    for index in range(successes):
        rows.append(_row(account_id, f"{account_id}-{at.isoformat()}-ok-{index}", "success", at, None))
    for status, code, count in errors:
        for index in range(count):
            rows.append(_row(account_id, f"{account_id}-{at.isoformat()}-{code}-{index}", status, at, code))
    async with SessionLocal() as session:
        await session.execute(insert(RequestLog), rows)
        await session.commit()


def _row(account_id: str, request_id: str, status: str, at: datetime, code: str | None) -> dict[str, object]:
    return {
        "account_id": account_id,
        "request_id": request_id,
        "model": "gpt-5.1",
        "request_kind": "normal",
        "requested_at": at,
        "status": status,
        "error_code": code,
    }


async def _load(account_id: str) -> Account:
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        return account


@pytest.mark.asyncio
async def test_pass_switches_member_with_sustained_faults(async_client, db_setup):
    now = utcnow()
    await _seed_account("member-bad", armed_at=now - timedelta(days=2))
    await _insert_logs(
        "member-bad",
        at=now - timedelta(minutes=30),
        successes=150,
        errors=[
            ("error", "server_is_overloaded", 25),
            ("error", "server_error", 10),
            ("error", "stream_incomplete", 5),
            ("error", "usage_limit_reached", 50),
            ("cancelled", "client_disconnected", 40),
        ],
    )
    generation = get_account_selection_cache().generation

    assert await run_auto_preserve_pass(now=now) == 1

    account = await _load("member-bad")
    assert account.routing_policy == "preserve"
    assert account.auto_preserved_at == now
    assert account.auto_preserve_previous_policy == "normal"
    # 40 own faults over 240 non-cancelled attempts (rate limits count as attempts only).
    assert account.auto_preserve_fault_count == 40
    assert account.auto_preserve_attempt_count == 240
    assert account.auto_preserve_top_codes == "server_is_overloaded,server_error,stream_incomplete"
    assert get_account_selection_cache().generation > generation

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    summary = next(item for item in response.json()["accounts"] if item["accountId"] == "member-bad")
    assert summary["routingPolicy"] == "preserve"
    assert summary["autoPreserveEnabled"] is True
    assert summary["autoPreserve"]["previousPolicy"] == "normal"
    assert summary["autoPreserve"]["faultCount"] == 40
    assert summary["autoPreserve"]["attemptCount"] == 240
    assert summary["autoPreserve"]["topCodes"] == ["server_is_overloaded", "server_error", "stream_incomplete"]
    assert summary["autoPreserve"]["preservedAt"].endswith("Z")

    # Already preserve: the next pass leaves it alone and never restores the old policy.
    later = now + timedelta(hours=30)
    assert await run_auto_preserve_pass(now=later) == 0
    account = await _load("member-bad")
    assert account.routing_policy == "preserve"
    assert account.auto_preserved_at == now


@pytest.mark.asyncio
async def test_pass_skips_ineligible_accounts_and_non_faults(db_setup):
    now = utcnow()
    long_ago = now - timedelta(days=2)
    heavy_faults = [("error", "server_is_overloaded", 60)]
    # Flag off, already preserve, pending deletion: never evaluated.
    await _seed_account("flag-off", enabled=False, armed_at=long_ago)
    await _seed_account("already-preserve", routing_policy="preserve", armed_at=long_ago)
    await _seed_account("pending-delete", armed_at=long_ago, delete_requested_at=now)
    # Faults older than the arming time do not count.
    await _seed_account("re-armed", armed_at=now - timedelta(hours=1))
    # Faults older than 24h do not count.
    await _seed_account("stale-faults", armed_at=long_ago)
    # 19 faults is below the count floor however high the rate.
    await _seed_account("nineteen", armed_at=long_ago)
    # 20 faults over 202 attempts is 9.9%.
    await _seed_account("below-rate", armed_at=long_ago)
    # Capacity, continuity, policy and unclassified errors are not own faults.
    await _seed_account("non-faults", armed_at=long_ago)
    for account_id in ("flag-off", "already-preserve", "pending-delete"):
        await _insert_logs(account_id, at=now - timedelta(minutes=10), errors=heavy_faults)
    await _insert_logs("re-armed", at=now - timedelta(hours=2), errors=heavy_faults)
    await _insert_logs("re-armed", at=now - timedelta(minutes=10), errors=[("error", "server_error", 19)])
    await _insert_logs("stale-faults", at=now - timedelta(hours=25), errors=heavy_faults)
    await _insert_logs("nineteen", at=now - timedelta(minutes=10), errors=[("error", "server_error", 19)])
    await _insert_logs(
        "below-rate", at=now - timedelta(minutes=10), successes=182, errors=[("error", "invalid_api_key", 20)]
    )
    await _insert_logs(
        "non-faults",
        at=now - timedelta(minutes=10),
        errors=[
            ("error", "usage_limit_reached", 30),
            ("error", "insufficient_quota", 30),
            ("error", "member_no_accounts", 30),
            ("error", "previous_response_not_found", 30),
            ("error", "content_policy_violation", 30),
            ("error", "some_unknown_code", 30),
            ("error", "interrupted", 30),
        ],
    )

    assert await run_auto_preserve_pass(now=now) == 0

    for account_id, policy in (
        ("flag-off", "normal"),
        ("already-preserve", "preserve"),
        ("pending-delete", "normal"),
        ("re-armed", "normal"),
        ("stale-faults", "normal"),
        ("nineteen", "normal"),
        ("below-rate", "normal"),
        ("non-faults", "normal"),
    ):
        account = await _load(account_id)
        assert account.routing_policy == policy, account_id
        assert account.auto_preserved_at is None, account_id


@pytest.mark.asyncio
async def test_cancelled_rows_leave_the_denominator(db_setup):
    now = utcnow()
    await _seed_account("cancel-heavy", kind="chatgpt", routing_policy="burn_first", armed_at=now - timedelta(days=1))
    # 20 faults / 200 attempts = exactly 10%; the 60 cancelled rows (including
    # legacy error/interrupted) would push it under 10% if they were attempts.
    await _insert_logs(
        "cancel-heavy",
        at=now - timedelta(minutes=5),
        successes=180,
        errors=[
            ("error", "upstream_unavailable", 20),
            ("cancelled", "client_disconnected", 30),
            ("error", "interrupted", 30),
        ],
    )

    assert await run_auto_preserve_pass(now=now) == 1

    account = await _load("cancel-heavy")
    assert account.routing_policy == "preserve"
    assert account.auto_preserve_previous_policy == "burn_first"
    assert (account.auto_preserve_fault_count, account.auto_preserve_attempt_count) == (20, 200)


@pytest.mark.asyncio
async def test_manual_policy_change_clears_marker_and_re_arms(async_client, db_setup):
    now = utcnow()
    await _seed_account("member-flap", armed_at=now - timedelta(days=2))
    await _insert_logs("member-flap", at=now - timedelta(minutes=10), errors=[("error", "server_error", 30)])
    assert await run_auto_preserve_pass(now=now) == 1

    before = utcnow()
    response = await async_client.put("/api/accounts/member-flap/routing-policy", json={"routingPolicy": "normal"})
    assert response.status_code == 200

    account = await _load("member-flap")
    assert account.routing_policy == "normal"
    assert account.auto_preserved_at is None
    assert account.auto_preserve_previous_policy is None
    assert account.auto_preserve_fault_count is None
    assert account.auto_preserve_attempt_count is None
    assert account.auto_preserve_top_codes is None
    assert account.auto_preserve_armed_at is not None and account.auto_preserve_armed_at >= before

    # The same 24h history no longer counts after the operator's decision.
    assert await run_auto_preserve_pass(now=utcnow()) == 0
    assert (await _load("member-flap")).routing_policy == "normal"

    # Fresh faults after arming trigger again.
    fresh = utcnow() + timedelta(seconds=1)
    await _insert_logs("member-flap", at=fresh, errors=[("error", "server_is_overloaded", 20)])
    assert await run_auto_preserve_pass(now=fresh + timedelta(seconds=1)) == 1
    assert (await _load("member-flap")).auto_preserve_fault_count == 20

    # Choosing ``preserve`` by hand also clears the automatic marker.
    response = await async_client.put("/api/accounts/member-flap/routing-policy", json={"routingPolicy": "preserve"})
    assert response.status_code == 200
    account = await _load("member-flap")
    assert account.routing_policy == "preserve"
    assert account.auto_preserved_at is None


@pytest.mark.asyncio
async def test_operator_change_between_read_and_write_wins(db_setup):
    now = utcnow()
    await _seed_account("member-race", armed_at=now - timedelta(days=2))
    async with SessionLocal() as session:
        repo = AccountsRepository(session)
        [candidate] = await repo.list_auto_preserve_candidates()
    async with SessionLocal() as session:
        # Re-selecting the same policy still re-arms, which invalidates the read.
        assert await AccountsRepository(session).update_routing_policy("member-race", "normal")
    async with SessionLocal() as session:
        switched = await AccountsRepository(session).mark_auto_preserved(
            candidate, preserved_at=now, fault_count=30, attempt_count=30, top_codes="server_error"
        )
    assert switched is False
    account = await _load("member-race")
    assert account.routing_policy == "normal"
    assert account.auto_preserved_at is None


@pytest.mark.asyncio
async def test_auto_preserve_toggle_api(async_client, db_setup):
    await _seed_account("seat", kind="chatgpt", enabled=False)
    response = await async_client.get("/api/accounts")
    seat = next(item for item in response.json()["accounts"] if item["accountId"] == "seat")
    assert seat["autoPreserveEnabled"] is False
    assert seat["autoPreserve"] is None

    before = utcnow()
    response = await async_client.put("/api/accounts/seat/auto-preserve", json={"enabled": True})
    assert response.status_code == 200
    assert response.json() == {"accountId": "seat", "enabled": True}
    account = await _load("seat")
    assert account.auto_preserve_enabled is True
    assert account.auto_preserve_armed_at is not None and account.auto_preserve_armed_at >= before

    # Turning it off clears a standing marker but keeps the operator's policy as is.
    await _insert_logs("seat", at=utcnow(), errors=[("error", "server_error", 25)])
    assert await run_auto_preserve_pass(now=utcnow() + timedelta(seconds=1)) == 1
    response = await async_client.put("/api/accounts/seat/auto-preserve", json={"enabled": False})
    assert response.status_code == 200
    assert response.json() == {"accountId": "seat", "enabled": False}
    account = await _load("seat")
    assert account.auto_preserve_enabled is False
    assert account.routing_policy == "preserve"
    assert account.auto_preserved_at is None
    assert account.auto_preserve_previous_policy is None

    assert (await async_client.put("/api/accounts/missing/auto-preserve", json={"enabled": True})).status_code == 404
    assert (await async_client.put("/api/accounts/seat/auto-preserve", json={})).status_code == 422


@pytest.mark.asyncio
async def test_new_member_defaults_to_auto_preserve(async_client, db_setup):
    response = await async_client.post(
        "/api/accounts/codex-lb",
        json={"alias": "clb", "baseUrl": "https://clb.example.com", "apiKey": "sk-clb-member-secret-0123456789"},
    )
    assert response.status_code == 200, response.text
    account = await _load(response.json()["accountId"])
    assert account.auto_preserve_enabled is True
    assert account.auto_preserve_armed_at is not None
