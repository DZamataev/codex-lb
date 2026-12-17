from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from app.core.audit.service import AuditService
from app.core.clients.oauth import OAuthError
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import SessionLocal
from app.modules.accounts.codex_lb_member import (
    ChatGPTCredentialRequired,
    MemberHoldReason,
    apply_member_hold,
    clear_member_hold,
    lock_member_key_generation,
    member_hold,
)
from app.modules.accounts.repository import AccountsRepository
from app.modules.oauth.service import OauthService

pytestmark = pytest.mark.integration

_KEY = "sk-clb-member-secret-0123456789"
_NEW_KEY = "sk-clb-member-rotated-9876543210"


def _spy_audit(monkeypatch) -> list[tuple[str, dict[str, object]]]:
    events: list[tuple[str, dict[str, object]]] = []

    def fake_log(action: str, **kwargs: object) -> None:
        details = kwargs.get("details")
        events.append((action, dict(details) if isinstance(details, dict) else {}))

    monkeypatch.setattr(AuditService, "log_async", fake_log)
    return events


async def _create_member(async_client, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "alias": "clb",
        "baseUrl": "https://clb.example.com/backend-api/codex/",
        "apiKey": _KEY,
    }
    payload.update(overrides)
    response = await async_client.post("/api/accounts/codex-lb", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


async def _load(account_id: str) -> Account:
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        return account


async def _seed_chatgpt_account(account_id: str = "chatgpt-seat") -> str:
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        session.add(
            Account(
                id=account_id,
                chatgpt_account_id="ws-1",
                email=f"{account_id}@example.com",
                plan_type="plus",
                access_token_encrypted=encryptor.encrypt("access"),
                refresh_token_encrypted=encryptor.encrypt("refresh"),
                id_token_encrypted=encryptor.encrypt("id"),
                last_refresh=utcnow(),
                status=AccountStatus.ACTIVE,
            )
        )
        await session.commit()
    return account_id


async def _set_hold(account_id: str, *, reason: str, until: int, level: int = 1) -> None:
    async with SessionLocal() as session:
        await session.execute(
            update(Account)
            .where(Account.id == account_id)
            .values(member_hold_reason=reason, member_hold_until=until, member_hold_level=level)
        )
        await session.commit()


@pytest.mark.asyncio
async def test_create_member_stores_origin_and_encrypted_key_and_never_returns_it(async_client, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    events = _spy_audit(monkeypatch)

    created = await _create_member(async_client)

    account_id = str(created["accountId"])
    assert account_id.startswith("codex_lb_")
    assert created == {
        "catalog": {"state": "missing", "fetchedAt": None, "modelCount": 0, "lastError": None},
        "accountId": account_id,
        "alias": "clb",
        "upstreamBaseUrl": "https://clb.example.com",
        "routingPolicy": "preserve",
        "apiKeyConfigured": True,
    }
    stored = await _load(account_id)
    assert stored.kind == "codex_lb"
    assert stored.chatgpt_account_id is None
    assert stored.plan_type == "codex_lb"
    assert stored.email == f"codex-lb+{account_id.removeprefix('codex_lb_')[:8]}@clb.example.com.invalid"
    assert stored.upstream_key_generation == 0
    assert _KEY.encode() not in stored.access_token_encrypted
    assert TokenEncryptor().decrypt(stored.access_token_encrypted) == _KEY

    listed = await async_client.get("/api/accounts")
    assert _KEY not in listed.text
    summary = next(item for item in listed.json()["accounts"] if item["accountId"] == account_id)
    assert summary["kind"] == "codex_lb"
    assert summary["upstreamBaseUrl"] == "https://clb.example.com"
    assert summary["apiKeyConfigured"] is True
    assert summary["memberHold"] is None
    assert summary["catalog"] == created["catalog"]
    assert summary["auth"] is None

    assert events == [("account_created", {"account_id": account_id, "kind": "codex_lb", "host": "clb.example.com"})]
    assert _KEY not in caplog.text


@pytest.mark.asyncio
async def test_create_member_honors_explicit_routing_policy(async_client):
    created = await _create_member(async_client, routingPolicy="burn_first", baseUrl="https://clb.example.com:8443/v1")
    assert created["routingPolicy"] == "burn_first"
    assert created["upstreamBaseUrl"] == "https://clb.example.com:8443"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "http://clb.example.com",
        "https://user:pw@clb.example.com",
        "https://clb.example.com/?x=1",
        "https://clb.example.com/#frag",
        "https://clb.example.com/other/path",
        "https://localhost",
        "https://api.localhost:8443",
        "https://127.0.0.1",
        "https://10.1.2.3",
        "https://[::1]",
        "https://169.254.169.254",
        "https://testserver",
        "https://TestServer./backend-api",
        "https://faß.example",
        "not a url",
    ],
)
async def test_create_member_rejects_invalid_base_url_without_echoing_key(async_client, caplog, base_url):
    caplog.set_level(logging.DEBUG)
    response = await async_client.post(
        "/api/accounts/codex-lb",
        json={"alias": "clb", "baseUrl": base_url, "apiKey": _KEY},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "invalid_base_url"
    assert _KEY not in response.text
    assert _KEY not in caplog.text
    async with SessionLocal() as session:
        assert await AccountsRepository(session).list_accounts() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"alias": "clb", "baseUrl": "https://clb.example.com"},
        {"alias": " ", "baseUrl": "https://clb.example.com", "apiKey": _KEY},
        {"alias": "clb", "baseUrl": "https://clb.example.com", "apiKey": _KEY, "routingPolicy": "fastest"},
    ],
)
async def test_create_member_validation_errors_do_not_echo_key(async_client, caplog, payload):
    caplog.set_level(logging.DEBUG)
    response = await async_client.post("/api/accounts/codex-lb", json=payload)
    assert response.status_code == 422
    assert _KEY not in response.text
    assert _KEY not in caplog.text


@pytest.mark.asyncio
async def test_key_replace_bumps_generation_and_clears_hold(async_client, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    account_id = str((await _create_member(async_client))["accountId"])
    await _set_hold(account_id, reason="auth", until=int(time.time()) + 600, level=3)
    events = _spy_audit(monkeypatch)

    response = await async_client.put(f"/api/accounts/{account_id}/codex-lb", json={"apiKey": _NEW_KEY})

    assert response.status_code == 200, response.text
    assert _NEW_KEY not in response.text
    stored = await _load(account_id)
    assert stored.upstream_key_generation == 1
    assert stored.member_hold_reason is None
    assert stored.member_hold_until is None
    assert stored.member_hold_level == 0
    assert stored.member_hold_version == 1
    assert TokenEncryptor().decrypt(stored.access_token_encrypted) == _NEW_KEY
    assert events == [
        ("account_updated", {"account_id": account_id, "host": "clb.example.com", "changed_fields": ["apiKey"]})
    ]
    assert _NEW_KEY not in caplog.text and _KEY not in caplog.text


@pytest.mark.asyncio
async def test_alias_edit_keeps_key_generation_and_hold(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    until = int(time.time()) + 600
    await _set_hold(account_id, reason="no_capacity", until=until, level=0)

    response = await async_client.put(f"/api/accounts/{account_id}/codex-lb", json={"alias": " renamed "})

    assert response.status_code == 200, response.text
    assert response.json()["alias"] == "renamed"
    stored = await _load(account_id)
    assert stored.upstream_key_generation == 0
    assert stored.member_hold_reason == "no_capacity"
    assert stored.member_hold_until == until


@pytest.mark.asyncio
async def test_member_update_rejects_base_url_and_non_members(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    chatgpt_id = await _seed_chatgpt_account()

    moved = await async_client.put(
        f"/api/accounts/{account_id}/codex-lb", json={"baseUrl": "https://other.example.com", "apiKey": _NEW_KEY}
    )
    assert moved.status_code == 422
    assert (await _load(account_id)).upstream_base_url == "https://clb.example.com"

    empty = await async_client.put(f"/api/accounts/{account_id}/codex-lb", json={})
    assert empty.status_code == 400

    not_member = await async_client.put(f"/api/accounts/{chatgpt_id}/codex-lb", json={"apiKey": _NEW_KEY})
    assert not_member.status_code == 404
    assert TokenEncryptor().decrypt((await _load(chatgpt_id)).access_token_encrypted) == "access"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/export/auth", None),
        ("post", "/probe", {"mode": "wakeup"}),
        ("post", "/probe", None),
        ("get", "/usage-reset-credits", None),
        ("post", "/usage-reset-credits/consume", None),
        ("get", "/rate-limit-reset-credits", None),
        ("post", "/rate-limit-reset-credits/consume", None),
        ("put", "/subscription", {"subscriptionExpiresOn": "2026-12-31", "sellerUrl": None}),
        ("put", "/limit-warmup", {"enabled": True}),
    ],
)
async def test_chatgpt_only_actions_return_409_for_members(async_client, method, path, body):
    account_id = str((await _create_member(async_client))["accountId"])
    url = f"/api/accounts/{account_id}{path}"
    response = await (
        getattr(async_client, method)(url, json=body) if body is not None else getattr(async_client, method)(url)
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "unsupported_for_codex_lb_member"
    assert _KEY not in response.text


@pytest.mark.asyncio
async def test_limit_warmup_can_still_be_disabled_on_a_member(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    response = await async_client.put(f"/api/accounts/{account_id}/limit-warmup", json={"enabled": False})
    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["auth", "no_capacity", "key_limit"])
async def test_completion_probe_on_held_member_returns_member_on_hold(async_client, reason):
    account_id = str((await _create_member(async_client))["accountId"])
    await _set_hold(account_id, reason=reason, until=int(time.time()) + 300)

    response = await async_client.post(f"/api/accounts/{account_id}/probe", json={"mode": "completion"})

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "member_on_hold"


@pytest.mark.asyncio
async def test_member_card_shows_hold_and_stale_usage(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    now = int(time.time())
    await _set_hold(account_id, reason="auth", until=now - 5, level=2)
    async with SessionLocal() as session:
        session.add(
            UsageHistory(
                account_id=account_id,
                recorded_at=utcnow() - timedelta(seconds=900),
                window="secondary",
                used_percent=17.0,
                reset_at=now + 86_400,
                window_minutes=10_080,
                capacity_credits=37_800.0,
            )
        )
        await session.commit()

    listed = await async_client.get("/api/accounts")
    summary = next(item for item in listed.json()["accounts"] if item["accountId"] == account_id)

    assert summary["memberHold"]["reason"] == "auth"
    assert summary["memberHold"]["level"] == 2
    assert summary["memberHold"]["awaitingCheck"] is True
    assert summary["usage"]["secondaryRemainingPercent"] == pytest.approx(83.0)
    stale_since = datetime.fromisoformat(summary["memberUsageStaleSince"].replace("Z", "+00:00"))
    assert (datetime.now(stale_since.tzinfo) - stale_since).total_seconds() > 600


@pytest.mark.asyncio
async def test_expired_capacity_hold_is_not_shown(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    await _set_hold(account_id, reason="no_capacity", until=int(time.time()) - 1, level=0)

    listed = await async_client.get("/api/accounts")
    summary = next(item for item in listed.json()["accounts"] if item["accountId"] == account_id)
    assert summary["memberHold"] is None


@pytest.mark.asyncio
async def test_auth_share_never_returns_a_member(async_client, monkeypatch):
    account_id = str((await _create_member(async_client))["accountId"])
    email = (await _load(account_id)).email
    monkeypatch.setenv("CODEX_LB_CODEX_AUTH_SHARE_KEY", "share-key")
    monkeypatch.setenv("CODEX_LB_CODEX_AUTH_SHARE_EMAILS", email)
    get_settings.cache_clear()
    try:
        response = await async_client.get(
            "/api/codex/auth-share", params={"email": email}, headers={"Authorization": "Bearer share-key"}
        )
    finally:
        get_settings.cache_clear()
    assert response.status_code == 404
    assert _KEY not in response.text


@pytest.mark.asyncio
async def test_oauth_cannot_target_a_member(async_client):
    account_id = str((await _create_member(async_client))["accountId"])

    for method in ("device", "browser"):
        response = await async_client.post("/api/oauth/start", json={"accountId": account_id, "forceMethod": method})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "unsupported_for_codex_lb_member"


@pytest.mark.asyncio
async def test_other_oauth_start_errors_stay_502(async_client, monkeypatch):
    async def fail_start(self, request):
        del self, request
        raise OAuthError("oauth_route_unavailable", "route unavailable", status_code=502)

    monkeypatch.setattr(OauthService, "start_oauth", fail_start)
    response = await async_client.post("/api/oauth/start", json={"forceMethod": "device"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "oauth_route_unavailable"


@pytest.mark.asyncio
async def test_oauth_save_and_import_merge_never_overwrite_a_member(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    encryptor = TokenEncryptor()
    incoming = Account(
        id=account_id,
        chatgpt_account_id="ws-1",
        email="someone@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
    )
    async with SessionLocal() as session:
        repo = AccountsRepository(session)
        service = OauthService(repo)
        with pytest.raises(OAuthError) as raised:
            await service._save_oauth_account(repo, incoming, intended_account_id=account_id)
        assert raised.value.code == "unsupported_for_codex_lb_member"
        with pytest.raises(ChatGPTCredentialRequired):
            await repo.replace_reauthorized(account_id, incoming)
    assert TokenEncryptor().decrypt((await _load(account_id)).access_token_encrypted) == _KEY


async def _expire_hold(account_id: str) -> None:
    async with SessionLocal() as session:
        await session.execute(
            update(Account).where(Account.id == account_id).values(member_hold_until=int(time.time()) - 1)
        )
        await session.commit()


@pytest.mark.asyncio
async def test_first_auth_failure_places_a_level_one_hold_once(async_client):
    account_id = str((await _create_member(async_client))["accountId"])

    first = await apply_member_hold(account_id, generation=0, hold_version=0, reason=MemberHoldReason.AUTH)
    assert first is not None and first.level == 1 and first.version == 1
    assert first.until is not None and 55 <= first.until - time.time() <= 61
    # A concurrent 401 that observed the same pre-hold state, or a late 401 from a request that
    # started before the hold, changes nothing.
    assert await apply_member_hold(account_id, generation=0, hold_version=0, reason=MemberHoldReason.AUTH) is None
    # A 401 observed under the running hold is idempotent: no deadline reset, no escalation, no version bump.
    assert await apply_member_hold(account_id, generation=0, hold_version=1, reason=MemberHoldReason.AUTH) is None
    # A result for an older key generation is ignored.
    assert await apply_member_hold(account_id, generation=7, hold_version=1, reason=MemberHoldReason.AUTH) is None
    stored = member_hold(await _load(account_id))
    assert stored == first


@pytest.mark.asyncio
async def test_failed_recovery_checks_escalate_exactly_once_after_expiry(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    first = await apply_member_hold(account_id, generation=0, hold_version=0, reason=MemberHoldReason.AUTH)
    assert first is not None
    await _expire_hold(account_id)

    results = await asyncio.gather(
        *(
            apply_member_hold(
                account_id, generation=0, hold_version=first.version, reason=MemberHoldReason.AUTH, recovery=True
            )
            for _ in range(2)
        )
    )

    written = [hold for hold in results if hold is not None]
    assert len(written) == 1
    stored = member_hold(await _load(account_id))
    assert stored is not None and stored.level == 2 and stored.version == first.version + 1
    assert stored.until is not None and 115 <= stored.until - time.time() <= 121


@pytest.mark.asyncio
async def test_initial_auth_signal_on_an_expired_auth_hold_does_not_escalate(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    first = await apply_member_hold(account_id, generation=0, hold_version=0, reason=MemberHoldReason.AUTH)
    assert first is not None
    await _expire_hold(account_id)

    # Only a recovery check escalates; a request-path 401 is absorbed by the existing auth hold.
    assert (
        await apply_member_hold(account_id, generation=0, hold_version=first.version, reason=MemberHoldReason.AUTH)
        is None
    )
    stored = member_hold(await _load(account_id))
    assert stored is not None and stored.level == 1 and stored.version == first.version


@pytest.mark.asyncio
async def test_stale_recovery_failure_never_overwrites_a_newer_capacity_hold(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    auth = await apply_member_hold(account_id, generation=0, hold_version=0, reason=MemberHoldReason.AUTH)
    assert auth is not None
    await _expire_hold(account_id)
    # Two recovery polls both observe the expired auth hold (version 1). Poll A succeeds and clears it.
    observed = auth.version
    assert await clear_member_hold(account_id, generation=0, hold_version=observed)
    # A request then places a capacity hold on the now-eligible member.
    capacity = await apply_member_hold(
        account_id, generation=0, hold_version=observed + 1, reason=MemberHoldReason.NO_CAPACITY
    )
    assert capacity is not None and capacity.version == observed + 2
    # Poll B's late 401 is a recovery result observed at version 1: it must be discarded.
    stale = await apply_member_hold(
        account_id, generation=0, hold_version=observed, reason=MemberHoldReason.AUTH, recovery=True
    )

    assert stale is None
    assert member_hold(await _load(account_id)) == capacity


@pytest.mark.asyncio
async def test_recovery_clear_needs_elapsed_deadline_and_the_observed_version(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    first = await apply_member_hold(account_id, generation=0, hold_version=0, reason=MemberHoldReason.AUTH)
    assert first is not None

    # An early success (before hold_until) changes nothing.
    assert not await clear_member_hold(account_id, generation=0, hold_version=first.version)
    await _expire_hold(account_id)
    escalated = await apply_member_hold(
        account_id, generation=0, hold_version=first.version, reason=MemberHoldReason.AUTH, recovery=True
    )
    assert escalated is not None
    await _expire_hold(account_id)
    # A success from a poll that observed the older hold version does not clear the newer hold.
    assert not await clear_member_hold(account_id, generation=0, hold_version=first.version)
    assert not await clear_member_hold(account_id, generation=1, hold_version=escalated.version)
    assert await clear_member_hold(account_id, generation=0, hold_version=escalated.version)
    assert member_hold(await _load(account_id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("key_limit", "no_capacity", MemberHoldReason.KEY_LIMIT),
        ("no_capacity", "key_limit", MemberHoldReason.KEY_LIMIT),
        ("no_capacity", "auth", MemberHoldReason.AUTH),
        ("auth", "no_capacity", MemberHoldReason.AUTH),
        ("key_limit", "auth", MemberHoldReason.AUTH),
        ("auth", "key_limit", MemberHoldReason.AUTH),
    ],
)
async def test_initial_failure_signals_racing_from_one_version_reconcile_by_precedence(
    async_client, first, second, expected
):
    account_id = str((await _create_member(async_client))["accountId"])
    reset_at = int(time.time()) + 3600
    reasons = {
        "auth": MemberHoldReason.AUTH,
        "no_capacity": MemberHoldReason.NO_CAPACITY,
        "key_limit": MemberHoldReason.KEY_LIMIT,
    }

    async def signal(name: str):
        # Both signals observed the member before any hold existed (hold_version 0).
        return await apply_member_hold(
            account_id,
            generation=0,
            hold_version=0,
            reason=reasons[name],
            until=reset_at if name == "key_limit" else None,
        )

    assert await signal(first) is not None
    await signal(second)

    stored = member_hold(await _load(account_id))
    assert stored is not None and stored.reason is expected
    if expected is MemberHoldReason.KEY_LIMIT:
        assert stored.until == reset_at
    else:
        assert stored.level == 1
        assert stored.until is not None and 55 <= stored.until - time.time() <= 61


@pytest.mark.asyncio
async def test_capacity_hold_never_replaces_auth_and_stale_signals_never_resurrect_a_cleared_hold(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    auth = await apply_member_hold(account_id, generation=0, hold_version=0, reason=MemberHoldReason.AUTH)
    assert auth is not None
    for version in (0, auth.version):
        assert (
            await apply_member_hold(account_id, generation=0, hold_version=version, reason=MemberHoldReason.NO_CAPACITY)
            is None
        )
    assert member_hold(await _load(account_id)) == auth

    await _expire_hold(account_id)
    assert await clear_member_hold(account_id, generation=0, hold_version=auth.version)
    # Signals that observed the member before the clear are stale: they must not re-create a hold.
    for reason in (MemberHoldReason.AUTH, MemberHoldReason.NO_CAPACITY):
        assert await apply_member_hold(account_id, generation=0, hold_version=auth.version, reason=reason) is None
    assert member_hold(await _load(account_id)) is None


@pytest.mark.asyncio
async def test_key_replace_drops_usage_samples_of_the_old_key(async_client):
    account_id = str((await _create_member(async_client))["accountId"])
    other_id = await _seed_chatgpt_account()
    async with SessionLocal() as session:
        for owner in (account_id, other_id):
            session.add(
                UsageHistory(
                    account_id=owner,
                    recorded_at=utcnow(),
                    window="secondary",
                    used_percent=40.0,
                    reset_at=int(time.time()) + 86_400,
                    window_minutes=10_080,
                    capacity_credits=37_800.0 if owner == account_id else None,
                )
            )
        await session.commit()

    alias_only = await async_client.put(f"/api/accounts/{account_id}/codex-lb", json={"alias": "renamed"})
    assert alias_only.status_code == 200
    assert await _usage_row_count(account_id) == 1

    rotated = await async_client.put(f"/api/accounts/{account_id}/codex-lb", json={"apiKey": _NEW_KEY})
    assert rotated.status_code == 200
    assert await _usage_row_count(account_id) == 0
    assert await _usage_row_count(other_id) == 1
    async with SessionLocal() as session:
        assert await lock_member_key_generation(session, account_id) == 1
        assert await lock_member_key_generation(session, other_id) is None
    listed = await async_client.get("/api/accounts")
    summary = next(item for item in listed.json()["accounts"] if item["accountId"] == account_id)
    assert summary["capacityCreditsSecondary"] is None
    assert summary["usage"]["secondaryRemainingPercent"] is None


async def _usage_row_count(account_id: str) -> int:
    async with SessionLocal() as session:
        result = await session.execute(
            select(func.count()).select_from(UsageHistory).where(UsageHistory.account_id == account_id)
        )
        return int(result.scalar_one())
