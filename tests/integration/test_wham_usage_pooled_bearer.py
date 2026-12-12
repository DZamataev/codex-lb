"""`/backend-api/wham/usage` proves a pool account's own bearer once per minute.

Since auth-share, the operator's nodes present the pool account's own token, so
the pooled-account branch is the hot path for every limits poll.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from app.core.clients.usage import UsageFetchError
from app.core.crypto import TokenEncryptor
from app.core.upstream_proxy import UpstreamProxyRouteError
from app.core.usage.models import UsagePayload
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.usage.repository import UsageRepository

pytestmark = pytest.mark.integration


def _make_account(account_id: str, email: str, *, chatgpt_account_id: str | None = None) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        chatgpt_account_id=chatgpt_account_id,
        email=email,
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


async def _seed_pool_with_bound_account(*, now: datetime) -> str:
    """Two-account pool: the bound account alone would report 10/20, the pool 20/30."""
    suffix = str(int(now.replace(tzinfo=timezone.utc).timestamp() * 1_000_000))
    chatgpt_account_id = f"chatgpt-wham-pooled-{suffix}"
    bound_account_id = f"acc-wham-pooled-{suffix}"
    other_account_id = f"acc-wham-other-{suffix}"
    primary_reset = int((now + timedelta(hours=4)).replace(tzinfo=timezone.utc).timestamp())
    secondary_reset = int((now + timedelta(days=6)).replace(tzinfo=timezone.utc).timestamp())

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(
            _make_account(
                bound_account_id,
                f"pooled-{suffix}@example.com",
                chatgpt_account_id=chatgpt_account_id,
            )
        )
        await accounts_repo.upsert(_make_account(other_account_id, f"other-{suffix}@example.com"))
        await usage_repo.add_entry(bound_account_id, 10.0, window="primary", reset_at=primary_reset, window_minutes=300)
        await usage_repo.add_entry(other_account_id, 30.0, window="primary", reset_at=primary_reset, window_minutes=300)
        await usage_repo.add_entry(
            bound_account_id, 20.0, window="secondary", reset_at=secondary_reset, window_minutes=10080
        )
        await usage_repo.add_entry(
            other_account_id, 40.0, window="secondary", reset_at=secondary_reset, window_minutes=10080
        )
    return chatgpt_account_id


def _headers(token: str, chatgpt_account_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "chatgpt-account-id": chatgpt_account_id}


@pytest.mark.asyncio
async def test_pooled_bearer_polls_share_one_upstream_proof(async_client, db_setup, monkeypatch):
    chatgpt_account_id = await _seed_pool_with_bound_account(now=utcnow())
    calls: list[tuple[str, str | None, int | None]] = []

    async def stub_fetch_usage(
        *,
        access_token: str,
        account_id: str | None,
        max_retries: int | None = None,
        **_: object,
    ) -> UsagePayload:
        calls.append((access_token, account_id, max_retries))
        return UsagePayload.model_validate({"plan_type": "free"})

    monkeypatch.setattr("app.core.auth.dependencies.fetch_usage", stub_fetch_usage)

    responses = [
        await async_client.get(
            "/backend-api/wham/usage",
            headers=_headers("pooled-chatgpt-token", chatgpt_account_id),
        )
        for _ in range(2)
    ]

    assert [response.status_code for response in responses] == [200, 200]
    # One upstream identity check, no retries, shared by both polls.
    assert calls == [("pooled-chatgpt-token", chatgpt_account_id, 0)]
    for response in responses:
        payload = response.json()
        assert payload["plan_type"] == "plus"
        assert payload["rate_limit"]["primary_window"]["used_percent"] == 20
        assert payload["rate_limit"]["secondary_window"]["used_percent"] == 30


@pytest.mark.asyncio
async def test_pooled_bearer_rejection_is_not_cached(async_client, db_setup, monkeypatch):
    chatgpt_account_id = await _seed_pool_with_bound_account(now=utcnow())
    calls: list[str] = []

    async def rejecting_fetch_usage(**_: object) -> UsagePayload:
        calls.append("call")
        raise UsageFetchError(401, "bad token")

    monkeypatch.setattr("app.core.auth.dependencies.fetch_usage", rejecting_fetch_usage)

    for _ in range(2):
        response = await async_client.get(
            "/backend-api/wham/usage",
            headers=_headers("rejected-pooled-token", chatgpt_account_id),
        )
        assert response.status_code == 401

    assert calls == ["call", "call"]


@pytest.mark.parametrize(("upstream_status", "expected_status"), [(429, 429), (503, 502)])
@pytest.mark.asyncio
async def test_pooled_bearer_maps_upstream_failures(
    async_client,
    db_setup,
    monkeypatch,
    upstream_status: int,
    expected_status: int,
):
    chatgpt_account_id = await _seed_pool_with_bound_account(now=utcnow())

    async def failing_fetch_usage(**_: object) -> UsagePayload:
        raise UsageFetchError(upstream_status, "upstream said no")

    monkeypatch.setattr("app.core.auth.dependencies.fetch_usage", failing_fetch_usage)

    response = await async_client.get(
        "/backend-api/wham/usage",
        headers=_headers(f"pooled-token-{upstream_status}", chatgpt_account_id),
    )

    assert response.status_code == expected_status


@pytest.mark.asyncio
async def test_pooled_route_failure_is_bad_gateway(async_client, db_setup, monkeypatch):
    chatgpt_account_id = await _seed_pool_with_bound_account(now=utcnow())

    async def failing_resolve_route(*args: object, **kwargs: object) -> None:
        raise UpstreamProxyRouteError("default_pool_unconfigured", account_id="acc-wham-pooled")

    monkeypatch.setattr("app.core.auth.dependencies.resolve_upstream_route", failing_resolve_route)

    response = await async_client.get(
        "/backend-api/wham/usage",
        headers=_headers("pooled-route-token", chatgpt_account_id),
    )

    assert response.status_code == 502


@pytest.mark.asyncio
async def test_foreign_proof_does_not_answer_a_later_pooled_poll(async_client, db_setup, monkeypatch):
    chatgpt_account_id = "chatgpt-wham-imported-later"
    fetches: list[str] = []
    resolved_account_ids: list[str] = []

    async def stub_fetch_usage(**_: object) -> UsagePayload:
        fetches.append("fetch")
        return UsagePayload.model_validate({"plan_type": "free"})

    async def counting_resolve_route(*args: object, **kwargs: object) -> None:
        resolved_account_ids.append(str(kwargs["account_id"]))
        return None

    monkeypatch.setattr("app.core.auth.dependencies.fetch_usage", stub_fetch_usage)
    monkeypatch.setattr("app.core.auth.dependencies.resolve_upstream_route", counting_resolve_route)
    headers = _headers("imported-pooled-token", chatgpt_account_id)

    first = await async_client.get("/backend-api/wham/usage", headers=headers)
    assert first.status_code == 200
    assert fetches == ["fetch"]
    assert resolved_account_ids == []

    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(
            _make_account(
                "acc-wham-imported-later",
                "imported-later@example.com",
                chatgpt_account_id=chatgpt_account_id,
            )
        )

    second = await async_client.get("/backend-api/wham/usage", headers=headers)
    assert second.status_code == 200
    # The cached foreign proof must not answer the now-pooled poll: the pooled
    # proof runs, resolves the route and reaches upstream again.
    assert fetches == ["fetch", "fetch"]
    assert resolved_account_ids == ["acc-wham-imported-later"]


@pytest.mark.asyncio
async def test_pooled_proof_does_not_answer_a_later_foreign_poll(async_client, db_setup, monkeypatch):
    chatgpt_account_id = await _seed_pool_with_bound_account(now=utcnow())
    fetches: list[str] = []
    resolved_account_ids: list[str] = []

    async def stub_fetch_usage(**_: object) -> UsagePayload:
        fetches.append("fetch")
        return UsagePayload.model_validate({"plan_type": "free"})

    async def counting_resolve_route(*args: object, **kwargs: object) -> None:
        resolved_account_ids.append(str(kwargs["account_id"]))
        return None

    monkeypatch.setattr("app.core.auth.dependencies.fetch_usage", stub_fetch_usage)
    monkeypatch.setattr("app.core.auth.dependencies.resolve_upstream_route", counting_resolve_route)
    headers = _headers("pooled-then-paused-token", chatgpt_account_id)

    first = await async_client.get("/backend-api/wham/usage", headers=headers)
    assert first.status_code == 200
    assert fetches == ["fetch"]
    assert resolved_account_ids != []

    async with SessionLocal() as session:
        await session.execute(
            update(Account).where(Account.chatgpt_account_id == chatgpt_account_id).values(status=AccountStatus.PAUSED)
        )
        await session.commit()

    second = await async_client.get("/backend-api/wham/usage", headers=headers)
    assert second.status_code == 200
    # The account is no longer active, so the next poll is a foreign proof; the
    # cached pooled proof must not answer it.
    assert fetches == ["fetch", "fetch"]
