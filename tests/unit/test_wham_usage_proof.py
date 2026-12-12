from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.core.auth import dependencies, wham_usage_proof
from app.core.auth.wham_usage_proof import WhamUsageProofCache, wham_usage_proof_key
from app.core.clients.usage import UsageFetchError
from app.core.exceptions import (
    ProxyAuthError,
    ProxyRateLimitError,
    ProxyUpstreamBadGatewayError,
    ProxyUpstreamError,
)
from app.core.upstream_proxy import UpstreamProxyRouteError
from app.core.usage.models import UsagePayload
from app.db.models import AccountStatus


def _request(token: str, account_id: str | None = "personal-account") -> Request:
    headers = [(b"authorization", f"Bearer {token}".encode())]
    if account_id is not None:
        headers.append((b"chatgpt-account-id", account_id.encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/backend-api/wham/usage",
            "query_string": b"",
            "headers": headers,
        }
    )


def test_proof_key_hashes_the_bearer_the_presented_account_and_the_mode() -> None:
    key = wham_usage_proof_key("personal-token", "personal-account", pooled=False)

    assert "personal-token" not in key
    assert key == wham_usage_proof_key("personal-token", "personal-account", pooled=False)
    assert key != wham_usage_proof_key("personal-token", "other-account", pooled=False)
    assert key != wham_usage_proof_key("other-token", "personal-account", pooled=False)
    # Pooled and foreign proofs never share an entry, even for the same tuple.
    assert key != wham_usage_proof_key("personal-token", "personal-account", pooled=True)


@pytest.mark.asyncio
async def test_concurrent_identical_proofs_share_one_upstream_call() -> None:
    cache = WhamUsageProofCache()
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def prove() -> None:
        calls.append("call")
        started.set()
        await release.wait()

    first = asyncio.create_task(cache.prove("key", prove))
    await started.wait()
    second = asyncio.create_task(cache.prove("key", prove))
    await asyncio.sleep(0)

    assert not second.done()
    release.set()
    await asyncio.gather(first, second)
    assert calls == ["call"]


@pytest.mark.asyncio
async def test_a_cancelled_caller_does_not_fail_the_shared_proof() -> None:
    cache = WhamUsageProofCache()
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def prove() -> None:
        calls.append("call")
        started.set()
        await release.wait()

    owner = asyncio.create_task(cache.prove("key", prove))
    await started.wait()
    waiter = asyncio.create_task(cache.prove("key", prove))
    await asyncio.sleep(0)

    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner

    release.set()
    await waiter
    assert calls == ["call"]

    # The shared proof finished normally, so its success is cached.
    await cache.prove("key", prove)
    assert calls == ["call"]


@pytest.mark.asyncio
async def test_a_proved_key_is_not_reproved() -> None:
    cache = WhamUsageProofCache()
    calls: list[str] = []

    async def prove() -> None:
        calls.append("call")

    await cache.prove("key", prove)
    await cache.prove("key", prove)

    assert calls == ["call"]


@pytest.mark.asyncio
async def test_an_expired_proof_is_reproved(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(wham_usage_proof.time, "monotonic", lambda: now[0])
    cache = WhamUsageProofCache(ttl_seconds=60.0)
    calls: list[str] = []

    async def prove() -> None:
        calls.append("call")

    await cache.prove("key", prove)
    now[0] += 61.0
    await cache.prove("key", prove)

    assert calls == ["call", "call"]


@pytest.mark.asyncio
async def test_a_failed_proof_is_retried_and_reaches_every_waiter() -> None:
    cache = WhamUsageProofCache()
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def prove() -> None:
        calls.append("call")
        started.set()
        await release.wait()
        raise UsageFetchError(401, "bad token")

    first = asyncio.create_task(cache.prove("key", prove))
    await started.wait()
    second = asyncio.create_task(cache.prove("key", prove))
    await asyncio.sleep(0)
    release.set()

    for attempt in (first, second):
        with pytest.raises(UsageFetchError):
            await attempt
    assert calls == ["call"]

    async def succeeds() -> None:
        calls.append("retry")

    await cache.prove("key", succeeds)
    assert calls == ["call", "retry"]


@pytest.mark.asyncio
async def test_second_identical_request_does_not_prove_upstream_again(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = WhamUsageProofCache()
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

    async def no_pool_account(account_id: str) -> str | None:
        del account_id
        return None

    monkeypatch.setattr(dependencies, "get_wham_usage_proof_cache", lambda: cache)
    monkeypatch.setattr(dependencies, "fetch_usage", stub_fetch_usage)
    monkeypatch.setattr(dependencies, "_pool_account_id_for_chatgpt_account", no_pool_account)

    assert await dependencies.validate_wham_usage_identity(_request("personal-token")) is None
    assert await dependencies.validate_wham_usage_identity(_request("personal-token")) is None

    # One bounded identity check, shared by both reads of the same bearer.
    assert calls == [("personal-token", "personal-account", 0)]


@pytest.mark.asyncio
async def test_a_refused_bearer_costs_one_upstream_call_per_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = WhamUsageProofCache()
    calls: list[str] = []

    async def rejecting_fetch_usage(**_: object) -> UsagePayload:
        calls.append("call")
        raise UsageFetchError(401, "bad token")

    async def no_pool_account(account_id: str) -> str | None:
        del account_id
        return None

    monkeypatch.setattr(dependencies, "get_wham_usage_proof_cache", lambda: cache)
    monkeypatch.setattr(dependencies, "fetch_usage", rejecting_fetch_usage)
    monkeypatch.setattr(dependencies, "_pool_account_id_for_chatgpt_account", no_pool_account)

    for _ in range(2):
        with pytest.raises(ProxyAuthError):
            await dependencies.validate_wham_usage_identity(_request("bogus-token"))

    assert calls == ["call", "call"]


@pytest.mark.parametrize(
    ("status", "expected", "expected_http_status"),
    [
        (401, ProxyAuthError, 401),
        (403, ProxyAuthError, 401),
        (429, ProxyRateLimitError, 429),
        (500, ProxyUpstreamBadGatewayError, 502),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_proof_keeps_the_public_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    expected: type[Exception],
    expected_http_status: int,
) -> None:
    cache = WhamUsageProofCache()

    async def rejecting_fetch_usage(**_: object) -> UsagePayload:
        raise UsageFetchError(status, "upstream said no")

    async def no_pool_account(account_id: str) -> str | None:
        del account_id
        return None

    monkeypatch.setattr(dependencies, "get_wham_usage_proof_cache", lambda: cache)
    monkeypatch.setattr(dependencies, "fetch_usage", rejecting_fetch_usage)
    monkeypatch.setattr(dependencies, "_pool_account_id_for_chatgpt_account", no_pool_account)

    with pytest.raises(expected) as raised:
        await dependencies.validate_wham_usage_identity(_request(f"token-{status}"))
    assert getattr(raised.value, "status_code", None) == expected_http_status
    if expected is ProxyUpstreamBadGatewayError:
        assert isinstance(raised.value, ProxyUpstreamError)


class _PooledAccount:
    id = "acc-pool"
    email = "pool@example.com"


@contextmanager
def _pooled_dependency_stubs(monkeypatch: pytest.MonkeyPatch, *, account: object = _PooledAccount()):
    """Wire the pooled branch to one account without a database or network."""

    @asynccontextmanager
    async def session_context():
        yield object()

    class Repo:
        def __init__(self, session: object) -> None:
            del session

        async def get_active_by_chatgpt_account_id(self, chatgpt_account_id: str) -> object | None:
            return account

    async def resolve_route(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def pool_account_id(account_id: str) -> str | None:
        del account_id
        return "acc-pool"

    monkeypatch.setattr(dependencies, "get_background_session", session_context)
    monkeypatch.setattr(dependencies, "AccountsRepository", Repo)
    monkeypatch.setattr(dependencies, "resolve_upstream_route", resolve_route)
    monkeypatch.setattr(dependencies, "_pool_account_id_for_chatgpt_account", pool_account_id)
    yield


@pytest.mark.asyncio
async def test_a_pooled_bearer_is_proved_once_without_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = WhamUsageProofCache()
    calls: list[tuple[str, str | None, int | None]] = []

    async def stub_fetch_usage(
        *,
        access_token: str,
        account_id: str | None,
        max_retries: int | None = None,
        **_: object,
    ) -> UsagePayload:
        calls.append((access_token, account_id, max_retries))
        return UsagePayload.model_validate({"plan_type": "plus"})

    monkeypatch.setattr(dependencies, "get_wham_usage_proof_cache", lambda: cache)
    monkeypatch.setattr(dependencies, "fetch_usage", stub_fetch_usage)
    with _pooled_dependency_stubs(monkeypatch):
        for _ in range(2):
            assert await dependencies.validate_wham_usage_identity(_request("pooled-token", "pool-account")) is None

    # One bounded identity check, shared by both reads of the pool account's bearer.
    assert calls == [("pooled-token", "pool-account", 0)]


@pytest.mark.asyncio
async def test_a_refused_pooled_bearer_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = WhamUsageProofCache()
    calls: list[str] = []

    async def rejecting_fetch_usage(**_: object) -> UsagePayload:
        calls.append("call")
        raise UsageFetchError(401, "bad token")

    monkeypatch.setattr(dependencies, "get_wham_usage_proof_cache", lambda: cache)
    monkeypatch.setattr(dependencies, "fetch_usage", rejecting_fetch_usage)
    with _pooled_dependency_stubs(monkeypatch):
        for _ in range(2):
            with pytest.raises(ProxyAuthError):
                await dependencies.validate_wham_usage_identity(_request("pooled-bogus", "pool-account"))

    assert calls == ["call", "call"]


@pytest.mark.asyncio
async def test_a_pooled_route_failure_is_a_bad_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = WhamUsageProofCache()

    async def failing_resolve_route(*args: object, **kwargs: object) -> None:
        raise UpstreamProxyRouteError("default_pool_unconfigured", account_id="acc-pool")

    async def should_not_fetch(**_: object) -> UsagePayload:
        raise AssertionError("a route failure must not reach upstream")

    monkeypatch.setattr(dependencies, "get_wham_usage_proof_cache", lambda: cache)
    monkeypatch.setattr(dependencies, "fetch_usage", should_not_fetch)
    with _pooled_dependency_stubs(monkeypatch):
        monkeypatch.setattr(dependencies, "resolve_upstream_route", failing_resolve_route)
        with pytest.raises(ProxyUpstreamBadGatewayError) as raised:
            await dependencies.validate_wham_usage_identity(_request("pooled-token", "pool-account"))

    assert raised.value.status_code == 502


@pytest.mark.asyncio
async def test_a_pooled_proof_rejects_an_inactive_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = WhamUsageProofCache()
    workspace_account = SimpleNamespace(
        id=dependencies.generate_unique_account_id("pool-account", "pool@example.com", "ws_1", "Team"),
        chatgpt_account_id="pool-account",
        status=AccountStatus.PAUSED,
    )

    async def stub_fetch_usage(**_: object) -> UsagePayload:
        return UsagePayload(workspace_id="ws_1", workspace_label="Team")

    monkeypatch.setattr(dependencies, "get_wham_usage_proof_cache", lambda: cache)
    monkeypatch.setattr(dependencies, "fetch_usage", stub_fetch_usage)
    with _pooled_dependency_stubs(monkeypatch):

        class WorkspaceRepo:
            def __init__(self, session: object) -> None:
                del session

            async def get_active_by_chatgpt_account_id(self, chatgpt_account_id: str) -> object:
                return _PooledAccount()

            async def get_by_id(self, account_id: str) -> object | None:
                return workspace_account if account_id == workspace_account.id else None

        monkeypatch.setattr(dependencies, "AccountsRepository", WorkspaceRepo)
        with pytest.raises(ProxyAuthError):
            await dependencies.validate_wham_usage_identity(_request("pooled-token", "pool-account"))
