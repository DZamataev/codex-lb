"""An account whose weekly window is exhausted has no usable 5h capacity on any surface."""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

import app.modules.proxy.service as proxy_module
from app.core.crypto import TokenEncryptor
from app.core.usage.models import UsagePayload
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeyCreateData, ApiKeysService
from app.modules.proxy._service.rate_limit import _RateLimitMixin as RateLimitMixin
from app.modules.proxy.rate_limit_cache import get_rate_limit_headers_cache
from app.modules.usage.repository import UsageRepository
from tests.integration.test_codex_lb_member_selection import _MEMBER_ID, _member, _seed
from tests.snapshot_helpers import prepare_read_snapshot

pytestmark = pytest.mark.integration

_MINUTE = 60
_DAY = 86400


def _account(account_id: str, plan_type: str) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        chatgpt_account_id=f"ws-{account_id}",
        email=f"{account_id}@example.com",
        plan_type=plan_type,
        access_token_encrypted=encryptor.encrypt(f"access-{account_id}"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
    )


async def _seed_operator_case() -> dict[str, int]:
    """A: team, 5h full; B/C/D: weekly full with 5h left; plus a codex-lb member that must stay out."""
    now = int(time.time())
    resets = {
        "a_primary": now + 248 * _MINUTE,
        "a_secondary": now + 7 * _DAY - 3600,
        "b_primary": now + 231 * _MINUTE,
        "b_secondary": now + 4 * _DAY + 12 * 3600,
        "cd_primary": now + 299 * _MINUTE,
        "cd_secondary": now + 3 * _DAY + 21 * 3600,
    }
    await _seed(
        _account("acct-a", "team"),
        _account("acct-b", "plus"),
        _account("acct-c", "plus"),
        _account("acct-d", "team"),
        _member(),
    )
    rows = [
        ("acct-a", 100.0, 16.0, resets["a_primary"], resets["a_secondary"]),
        ("acct-b", 76.0, 100.0, resets["b_primary"], resets["b_secondary"]),
        ("acct-c", 0.0, 100.0, resets["cd_primary"], resets["cd_secondary"]),
        ("acct-d", 0.0, 100.0, resets["cd_primary"], resets["cd_secondary"]),
    ]
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        for account_id, primary_used, secondary_used, primary_reset, secondary_reset in rows:
            await usage.add_entry(
                account_id, primary_used, window="primary", reset_at=primary_reset, window_minutes=300
            )
            await usage.add_entry(
                account_id, secondary_used, window="secondary", reset_at=secondary_reset, window_minutes=10080
            )
        await usage.add_entry(
            _MEMBER_ID,
            27.0,
            window="secondary",
            reset_at=now + 5 * _DAY,
            window_minutes=10080,
            capacity_credits=37800.0,
        )
    return resets


async def _api_key() -> str:
    async with SessionLocal() as session:
        created = await ApiKeysService(ApiKeysRepository(session)).create_key(
            ApiKeyCreateData(name="weekly-exhaustion", allowed_models=None, limits=[])
        )
    return created.key


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


@pytest.mark.asyncio
async def test_wham_usage_counts_weekly_exhausted_accounts_as_5h_used(async_client, monkeypatch):
    resets = await _seed_operator_case()

    async def stub_fetch_usage(**_: object) -> UsagePayload:
        return UsagePayload.model_validate({"plan_type": "team"})

    monkeypatch.setattr("app.core.auth.dependencies.fetch_usage", stub_fetch_usage)

    pooled = await async_client.get(
        "/backend-api/wham/usage",
        headers={"Authorization": "Bearer weekly-exhaustion-token", "chatgpt-account-id": "ws-acct-a"},
    )
    by_key = await async_client.get("/backend-api/wham/usage", headers={"Authorization": f"Bearer {await _api_key()}"})

    assert pooled.status_code == 200 and by_key.status_code == 200
    for response in (pooled, by_key):
        rate_limit = response.json()["rate_limit"]
        # Before: 5h 44 % used (B, C and D counted as free), reset at B's 5h reset.
        assert rate_limit["primary_window"]["used_percent"] == 100
        assert rate_limit["primary_window"]["reset_at"] == resets["a_primary"]
        # Weekly stays the capacity-weighted mean (the member's 27 % stays out); 78.99999999999999 reads 79.
        assert rate_limit["secondary_window"]["used_percent"] == 79
        assert rate_limit["limit_reached"] is True
        assert rate_limit["allowed"] is False


@pytest.mark.asyncio
async def test_v1_usage_pool_5h_counts_weekly_exhausted_accounts(async_client):
    resets = await _seed_operator_case()

    response = await async_client.get("/v1/usage", headers={"Authorization": f"Bearer {await _api_key()}"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["account_pool_usage"]["primary"] == pytest.approx(0.0)
    assert payload["account_pool_usage"]["secondary"] == pytest.approx(21.0)
    limits = {limit["limit_window"]: limit for limit in payload["upstream_limits"]}
    assert limits["5h"]["current_value"] == limits["5h"]["max_value"] == 900
    assert limits["5h"]["reset_at"] == _iso(resets["a_primary"])
    assert limits["7d"]["current_value"] == 23890


@pytest.mark.asyncio
async def test_dashboard_shows_no_5h_left_for_weekly_exhausted_accounts(async_client):
    resets = await _seed_operator_case()

    await prepare_read_snapshot("/api/dashboard/overview")
    overview = (await async_client.get("/api/dashboard/overview")).json()
    accounts = (await async_client.get("/api/accounts")).json()["accounts"]
    usage_summary = (await async_client.get("/api/usage/summary")).json()

    assert overview["summary"]["primaryWindow"]["remainingPercent"] == pytest.approx(0.0)
    assert overview["summary"]["secondaryWindow"]["remainingPercent"] == pytest.approx(21.0)
    assert usage_summary["primaryWindow"]["remainingPercent"] == pytest.approx(0.0)
    for listed in (overview["accounts"], accounts):
        cards = {account["accountId"]: account for account in listed}
        for account_id in ("acct-b", "acct-c", "acct-d"):
            assert cards[account_id]["usage"]["primaryRemainingPercent"] == pytest.approx(0.0)
            assert cards[account_id]["remainingCreditsPrimary"] == pytest.approx(0.0)
            assert cards[account_id]["usage"]["secondaryRemainingPercent"] == pytest.approx(0.0)
        assert cards["acct-b"]["resetAtPrimary"] == cards["acct-b"]["resetAtSecondary"]
        assert cards["acct-a"]["usage"]["secondaryRemainingPercent"] == pytest.approx(84.0)
        assert datetime.fromisoformat(cards["acct-a"]["resetAtPrimary"]).timestamp() == resets["a_primary"]


@pytest.mark.asyncio
async def test_proxy_never_routes_to_a_weekly_exhausted_account_with_5h_left(async_client, monkeypatch):
    now = int(time.time())
    await _seed(_account("acct-weekly-full", "plus"), _account("acct-busy", "plus"))
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        # The weekly-exhausted account has the emptier 5h window, so only the weekly gate keeps it out.
        for account_id, primary_used, secondary_used in (("acct-weekly-full", 0.0, 100.0), ("acct-busy", 80.0, 50.0)):
            await usage.add_entry(account_id, primary_used, window="primary", reset_at=now + 3600, window_minutes=300)
            await usage.add_entry(
                account_id, secondary_used, window="secondary", reset_at=now + 2 * _DAY, window_minutes=10080
            )

    seen_accounts: list[str | None] = []

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        seen_accounts.append(account_id)
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_weekly_gate",'
            '"object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    for _ in range(3):
        async with async_client.stream(
            "POST",
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "", "input": [], "stream": True},
        ) as response:
            assert response.status_code == 200
            _ = [line async for line in response.aiter_lines() if line]

    assert seen_accounts == ["ws-acct-busy"] * 3


@pytest.mark.asyncio
async def test_turn_headers_and_codex_usage_count_weekly_exhausted_accounts(async_client, monkeypatch):
    resets = await _seed_operator_case()
    # A routable account with weekly room and no 5h sample serves the turn without entering the 5h pool.
    await _seed(_account("acct-e", "plus"))
    async with SessionLocal() as session:
        await UsageRepository(session).add_entry(
            "acct-e", 0.0, window="secondary", reset_at=int(time.time()) + 6 * _DAY, window_minutes=10080
        )
    await get_rate_limit_headers_cache().invalidate()

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_weekly_headers",'
            '"object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": "gpt-5.1", "instructions": "", "input": [], "stream": True},
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]
        assert response.headers["x-codex-primary-used-percent"] == "100.0"
        assert response.headers["x-codex-primary-reset-at"] == str(resets["a_primary"])

    async def stub_fetch_usage(**_: object) -> UsagePayload:
        return UsagePayload.model_validate({"plan_type": "team"})

    async def no_refresh(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr("app.core.auth.dependencies.fetch_usage", stub_fetch_usage)
    monkeypatch.setattr(RateLimitMixin, "_refresh_usage", no_refresh)

    codex_usage = await async_client.get(
        "/api/codex/usage",
        headers={"Authorization": "Bearer weekly-codex-usage-token", "chatgpt-account-id": "ws-acct-a"},
    )
    assert codex_usage.status_code == 200
    primary = codex_usage.json()["rate_limit"]["primary_window"]
    assert primary["used_percent"] == 100
    assert primary["reset_at"] == resets["a_primary"]


@pytest.mark.asyncio
async def test_account_card_with_elapsed_5h_sample_shows_no_5h_left_under_exhausted_weekly(async_client):
    now = int(time.time())
    weekly_reset = now + 2 * _DAY
    await _seed(_account("acct-stale-5h", "plus"))
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        await usage.add_entry("acct-stale-5h", 40.0, window="primary", reset_at=now - 60, window_minutes=300)
        await usage.add_entry("acct-stale-5h", 100.0, window="secondary", reset_at=weekly_reset, window_minutes=10080)

    accounts = (await async_client.get("/api/accounts")).json()["accounts"]
    card = next(account for account in accounts if account["accountId"] == "acct-stale-5h")

    # The elapsed 5h sample would display as absent; the exhausted weekly window shows it as empty instead.
    assert card["usage"]["primaryRemainingPercent"] == pytest.approx(0.0)
    assert card["remainingCreditsPrimary"] == pytest.approx(0.0)
    assert card["resetAtPrimary"] == card["resetAtSecondary"]
    assert datetime.fromisoformat(card["resetAtSecondary"]).timestamp() == weekly_reset
    assert card["windowMinutesPrimary"] == 300
