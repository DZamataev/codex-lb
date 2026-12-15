"""Selection gate for codex-lb upstream members (members are ineligible unless the caller opts in)."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest

import app.modules.proxy.service as proxy_module
from app.core.auth import generate_unique_account_id
from app.core.clients.model_fetcher import _parse_upstream_model
from app.core.crypto import TokenEncryptor
from app.core.openai.member_catalog import clear_member_catalogs, store_member_catalog
from app.core.openai.model_registry import get_model_registry
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, StickySessionKind, UsageHistory
from app.db.session import SessionLocal
from app.modules.accounts.codex_lb_member import (
    ACCOUNT_KIND_CODEX_LB,
    CODEX_LB_PLAN_TYPE,
    MemberHoldReason,
)
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.proxy._load_balancer.image_host import has_selectable_account_for_image_host
from app.modules.proxy._load_balancer.model_eligibility import _gated_limit_name_for_model
from app.modules.proxy._load_balancer.types import RuntimeState
from app.modules.proxy.account_cache import AccountSelectionCache, get_account_selection_cache
from app.modules.proxy.load_balancer import CONTINUITY_OWNER_POLICY_CONFLICT, LoadBalancer, _state_from_account
from app.modules.proxy.repo_bundle import ProxyRepositories
from app.modules.proxy.sticky_repository import StickySessionsRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository

pytestmark = pytest.mark.integration

_CHATGPT_ID = "chatgpt-seat"
_MEMBER_ID = "codex_lb_member"
_MEMBER_KEY = "sk-clb-member-key"


@asynccontextmanager
async def _repo_factory() -> AsyncGenerator[ProxyRepositories]:
    async with SessionLocal() as session:
        yield ProxyRepositories(
            accounts=AccountsRepository(session),
            usage=UsageRepository(session),
            request_logs=RequestLogsRepository(session),
            sticky_sessions=StickySessionsRepository(session),
            api_keys=ApiKeysRepository(session),
            additional_usage=AdditionalUsageRepository(session),
        )


def _chatgpt(account_id: str = _CHATGPT_ID, *, status: AccountStatus = AccountStatus.ACTIVE) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        chatgpt_account_id=f"ws-{account_id}",
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=status,
        reset_at=int(time.time()) + 3600 if status == AccountStatus.RATE_LIMITED else None,
    )


def _member(
    *,
    routing_policy: str = "burn_first",
    hold_reason: MemberHoldReason | None = None,
    hold_until: int | None = None,
) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=_MEMBER_ID,
        kind=ACCOUNT_KIND_CODEX_LB,
        upstream_base_url="https://clb.example.com",
        email="codex-lb+member@clb.example.com.invalid",
        plan_type=CODEX_LB_PLAN_TYPE,
        routing_policy=routing_policy,
        access_token_encrypted=encryptor.encrypt(_MEMBER_KEY),
        refresh_token_encrypted=encryptor.encrypt(""),
        id_token_encrypted=encryptor.encrypt(""),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
        member_hold_reason=None if hold_reason is None else hold_reason.value,
        member_hold_until=hold_until,
        member_hold_level=1 if hold_reason is MemberHoldReason.AUTH else 0,
    )


async def _seed(*accounts: Account) -> None:
    async with SessionLocal() as session:
        session.add_all(accounts)
        await session.commit()
    get_account_selection_cache().invalidate()


async def _pin(key: str, account_id: str, kind: StickySessionKind) -> None:
    async with SessionLocal() as session:
        await StickySessionsRepository(session).upsert(key, account_id, kind=kind)


async def _sticky_owner(key: str, kind: StickySessionKind) -> str | None:
    async with SessionLocal() as session:
        entry = await StickySessionsRepository(session).get_entry(key, kind=kind)
        return None if entry is None else entry.account_id


def _held_member() -> Account:
    return _member(hold_reason=MemberHoldReason.NO_CAPACITY, hold_until=int(time.time()) + 60)


@pytest.mark.asyncio
async def test_members_are_never_selected_without_the_flag(db_setup):
    await _seed(_chatgpt(), _member(routing_policy="burn_first"))
    balancer = LoadBalancer(_repo_factory)

    for _ in range(10):
        selection = await balancer.select_account()
        assert selection.account is not None
        assert selection.account.id == _CHATGPT_ID


@pytest.mark.asyncio
async def test_members_are_never_selected_without_the_flag_even_when_chatgpt_is_limited(db_setup):
    await _seed(_chatgpt(status=AccountStatus.RATE_LIMITED), _member(routing_policy="burn_first"))
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account()

    assert selection.account is None


@pytest.mark.asyncio
async def test_burn_first_member_goes_first_with_the_flag(db_setup):
    await _seed(_chatgpt(), _member(routing_policy="burn_first"))
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(allow_codex_lb_members=True)

    assert selection.account is not None
    assert selection.account.id == _MEMBER_ID


@pytest.mark.asyncio
async def test_preserve_member_serves_only_when_chatgpt_is_limited(db_setup):
    await _seed(_chatgpt(), _member(routing_policy="preserve"))
    balancer = LoadBalancer(_repo_factory)

    for _ in range(5):
        selection = await balancer.select_account(allow_codex_lb_members=True)
        assert selection.account is not None
        assert selection.account.id == _CHATGPT_ID

    async with SessionLocal() as session:
        await AccountsRepository(session).update_status(
            _CHATGPT_ID, AccountStatus.RATE_LIMITED, reset_at=int(time.time()) + 3600
        )
    get_account_selection_cache().invalidate()

    selection = await balancer.select_account(allow_codex_lb_members=True)
    assert selection.account is not None
    assert selection.account.id == _MEMBER_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "until_offset"),
    [
        (MemberHoldReason.NO_CAPACITY, 3600),
        (MemberHoldReason.KEY_LIMIT, 3600),
        # An expired auth hold stays a block until the usage poll clears it.
        (MemberHoldReason.AUTH, -10),
    ],
)
async def test_held_member_alone_gives_the_no_accounts_error(db_setup, reason, until_offset):
    await _seed(_member(hold_reason=reason, hold_until=int(time.time()) + until_offset))
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(allow_codex_lb_members=True)

    assert selection.account is None
    assert selection.error_message is not None
    assert selection.error_message.startswith("No available accounts")


@pytest.mark.asyncio
async def test_expired_capacity_hold_admits_the_member_again(db_setup):
    await _seed(_member(hold_reason=MemberHoldReason.NO_CAPACITY, hold_until=int(time.time()) - 1))
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(allow_codex_lb_members=True)

    assert selection.account is not None
    assert selection.account.id == _MEMBER_ID


@pytest.mark.asyncio
async def test_error_backoff_fallback_never_readmits_a_held_member(db_setup):
    await _seed(_chatgpt(), _held_member())
    balancer = LoadBalancer(_repo_factory)
    now = time.time()
    # Both in error backoff: the fallback re-admits the one nearest recovery, which is the member.
    balancer._runtime[_CHATGPT_ID] = RuntimeState(error_count=6, last_error_at=now)
    balancer._runtime[_MEMBER_ID] = RuntimeState(error_count=3, last_error_at=now - 25)

    selection = await balancer.select_account(allow_codex_lb_members=True)

    assert selection.account is not None
    assert selection.account.id == _CHATGPT_ID


@pytest.mark.asyncio
async def test_overload_fallback_never_readmits_a_held_member(db_setup):
    await _seed(_chatgpt(), _held_member())
    balancer = LoadBalancer(_repo_factory)
    balancer._runtime[_CHATGPT_ID] = RuntimeState(overload_backoff_until=time.time() + 60, overload_backoff_level=1)

    selection = await balancer.select_account(allow_codex_lb_members=True)

    assert selection.account is not None
    assert selection.account.id == _CHATGPT_ID


@pytest.mark.asyncio
async def test_held_hard_owner_member_fails_closed_without_rebinding(db_setup):
    await _seed(_chatgpt(), _held_member())
    await _pin("held-session", _MEMBER_ID, StickySessionKind.CODEX_SESSION)
    balancer = LoadBalancer(_repo_factory)
    balancer._runtime[_MEMBER_ID] = RuntimeState(error_count=3, last_error_at=time.time())

    selection = await balancer.select_account(
        sticky_key="held-session",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        allow_codex_lb_members=True,
    )

    assert selection.account is None
    assert selection.error_code == "hard_affinity_saturated"
    assert await _sticky_owner("held-session", StickySessionKind.CODEX_SESSION) == _MEMBER_ID


@pytest.mark.asyncio
async def test_hard_owner_member_fails_closed_without_the_flag(db_setup):
    await _seed(_chatgpt(), _member())
    await _pin("member-session", _MEMBER_ID, StickySessionKind.CODEX_SESSION)
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(
        sticky_key="member-session",
        sticky_kind=StickySessionKind.CODEX_SESSION,
    )

    assert selection.account is None
    assert selection.error_code == "hard_affinity_saturated"
    # Waiting cannot help: the member stays excluded for this request.
    assert selection.hard_affinity_owner_excluded is True
    assert await _sticky_owner("member-session", StickySessionKind.CODEX_SESSION) == _MEMBER_ID

    allowed = await balancer.select_account(
        sticky_key="member-session",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        allow_codex_lb_members=True,
    )
    assert allowed.account is not None
    assert allowed.account.id == _MEMBER_ID


@pytest.mark.asyncio
async def test_soft_owner_member_is_ignored_and_kept_without_the_flag(db_setup):
    await _seed(_chatgpt(), _member())
    await _pin("cache-key", _MEMBER_ID, StickySessionKind.PROMPT_CACHE)
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(
        sticky_key="cache-key",
        sticky_kind=StickySessionKind.PROMPT_CACHE,
        sticky_max_age_seconds=3600,
    )

    assert selection.account is not None
    assert selection.account.id == _CHATGPT_ID
    assert await _sticky_owner("cache-key", StickySessionKind.PROMPT_CACHE) == _MEMBER_ID


@pytest.mark.asyncio
async def test_required_continuity_owner_member_is_a_policy_conflict_without_the_flag(db_setup):
    await _seed(_chatgpt(), _member())
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(
        required_account_id=_MEMBER_ID,
        required_continuity_owner=True,
    )

    assert selection.account is None
    assert selection.error_code == CONTINUITY_OWNER_POLICY_CONFLICT

    allowed = await balancer.select_account(
        required_account_id=_MEMBER_ID,
        required_continuity_owner=True,
        allow_codex_lb_members=True,
    )
    assert allowed.account is not None
    assert allowed.account.id == _MEMBER_ID


@pytest.mark.asyncio
async def test_image_host_chooser_never_sees_members(db_setup):
    await _seed(_chatgpt(), _member())
    balancer = LoadBalancer(_repo_factory)

    assert await has_selectable_account_for_image_host(balancer, model="gpt-5.6-sol", account_ids=[_MEMBER_ID]) is False
    assert await has_selectable_account_for_image_host(balancer, model="gpt-5.6-sol", account_ids=[_CHATGPT_ID]) is True


# ---------------------------------------------------------------------------
# Route level: the ingress mark beats an E1 call site that opts members in.
# ---------------------------------------------------------------------------


def _encode_jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return f"header.{base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')}.sig"


async def _import_chatgpt(async_client) -> str:
    raw_id, email = "acc_member_gate", "member-gate@example.com"
    claims = {
        "email": email,
        "chatgpt_account_id": raw_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"},
    }
    auth_json = {
        "tokens": {
            "idToken": _encode_jwt(claims),
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "accountId": raw_id,
        }
    }
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200
    return generate_unique_account_id(raw_id, email)


@dataclass
class _RouteSpy:
    # ``allow_codex_lb_members`` as it reached ``LoadBalancer.select_account``.
    member_flags: list[bool] = field(default_factory=list)
    # Access tokens sent upstream.
    upstream_tokens: list[str] = field(default_factory=list)


def _sse(payload: dict[str, object]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


@pytest.fixture
def route_spy(monkeypatch) -> _RouteSpy:
    """Every transport selection site opts members in, as the E1 "yes" sites do."""
    spy = _RouteSpy()
    original_budget_select = proxy_module.ProxyService._select_account_with_budget
    original_balancer_select = LoadBalancer.select_account

    async def opted_in_select(self, deadline, **kwargs):
        kwargs["allow_codex_lb_members"] = True
        return await original_budget_select(self, deadline, **kwargs)

    async def recording_select(self, *args, **kwargs):
        spy.member_flags.append(kwargs.get("allow_codex_lb_members", False))
        return await original_balancer_select(self, *args, **kwargs)

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, account_id, base_url, raise_for_status, kwargs
        spy.upstream_tokens.append(access_token)
        if "image_generation" in str(payload.tools):
            item = {"type": "image_generation_call", "id": "ig_1", "status": "completed", "result": "b64"}
            yield _sse({"type": "response.output_item.done", "output_index": 0, "item": item})
        else:
            yield _sse({"type": "response.output_text.delta", "delta": "hi"})
        yield _sse({"type": "response.completed", "response": {"id": "resp_1", "status": "completed"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", opted_in_select)
    monkeypatch.setattr(LoadBalancer, "select_account", recording_select)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    return spy


@pytest.mark.asyncio
async def test_opted_in_responses_route_keeps_members_eligible(async_client, route_spy):
    await _import_chatgpt(async_client)
    await _seed(_member())

    response = await async_client.post("/v1/responses", json={"model": "gpt-5.2", "input": "hi", "stream": False})

    assert response.status_code == 200, response.text
    assert route_spy.member_flags == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_chat_completions_never_reach_a_member(async_client, route_spy, stream):
    await _import_chatgpt(async_client)
    await _seed(_member())

    payload = {"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}], "stream": stream}
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines()]

    assert route_spy.member_flags and not any(route_spy.member_flags)
    assert route_spy.upstream_tokens == ["access-token"]


@pytest.mark.asyncio
async def test_images_never_reach_a_member(async_client, route_spy):
    await _import_chatgpt(async_client)
    await _seed(_member())

    response = await async_client.post(
        "/v1/images/generations",
        json={"model": "gpt-image-2", "prompt": "red circle", "n": 1, "size": "1024x1024", "quality": "low"},
    )

    assert response.status_code == 200, response.text
    assert route_spy.member_flags and not any(route_spy.member_flags)
    assert set(route_spy.upstream_tokens) == {"access-token"}


@pytest.mark.asyncio
async def test_chat_completions_with_only_a_member_fail(async_client, route_spy):
    await _seed(_member())

    response = await async_client.post(
        "/v1/chat/completions",
        json={"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 503, response.text
    assert route_spy.member_flags and not any(route_spy.member_flags)
    assert route_spy.upstream_tokens == []


# ---------------------------------------------------------------------------
# Step 2: member catalog, member capacity, opportunistic admission.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_member_catalogs():
    clear_member_catalogs()
    yield
    clear_member_catalogs()


async def _registry_with(*slugs: str) -> None:
    models = [_parse_upstream_model({"slug": slug, "available_in_plans": ["plus", "pro"]}) for slug in slugs]
    await get_model_registry().update({"plus": models, "pro": models})


@pytest.mark.asyncio
async def test_member_serves_a_registered_model_only_from_its_own_catalog(db_setup):
    await _registry_with("gpt-5.2", "gpt-5.4")
    await _seed(_chatgpt(), _member(routing_policy="burn_first"))
    balancer = LoadBalancer(_repo_factory)

    never_fetched = await balancer.select_account(model="gpt-5.2", allow_codex_lb_members=True)
    assert never_fetched.account is not None and never_fetched.account.id == _CHATGPT_ID

    store_member_catalog(_MEMBER_ID, {"gpt-5.4"})
    get_account_selection_cache().invalidate()
    other_model = await balancer.select_account(model="gpt-5.2", allow_codex_lb_members=True)
    assert other_model.account is not None and other_model.account.id == _CHATGPT_ID

    store_member_catalog(_MEMBER_ID, {"gpt-5.2"})
    get_account_selection_cache().invalidate()
    in_catalog = await balancer.select_account(model="gpt-5.2", allow_codex_lb_members=True)
    assert in_catalog.account is not None and in_catalog.account.id == _MEMBER_ID

    store_member_catalog(_MEMBER_ID, {"gpt-5.2"}, fetched_at=time.time() - 3601)
    get_account_selection_cache().invalidate()
    expired = await balancer.select_account(model="gpt-5.2", allow_codex_lb_members=True)
    assert expired.account is not None and expired.account.id == _CHATGPT_ID


@pytest.mark.asyncio
async def test_member_is_exempt_from_canonical_additional_quota_gating(db_setup):
    await _registry_with("gpt-5.3-codex-spark")
    await _seed(_member())
    store_member_catalog(_MEMBER_ID, {"gpt-5.3-codex-spark"})
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(model="gpt-5.3-codex-spark", allow_codex_lb_members=True)

    assert selection.account is not None
    assert selection.account.id == _MEMBER_ID


@pytest.mark.asyncio
async def test_member_keeps_its_standard_quota_gating_under_an_explicit_additional_limit(db_setup):
    await _registry_with("gpt-5.3-codex-spark")
    await _seed(_member())
    store_member_catalog(_MEMBER_ID, {"gpt-5.3-codex-spark"})
    balancer = LoadBalancer(_repo_factory)

    inputs = await balancer._load_selection_inputs(
        model="gpt-5.3-codex-spark",
        additional_limit_name=_gated_limit_name_for_model("gpt-5.3-codex-spark"),
    )

    assert [account.id for account in inputs.accounts] == [_MEMBER_ID]
    assert _MEMBER_ID not in inputs.ignore_standard_quota_account_ids


def test_member_capacity_and_usage_come_only_from_a_fresh_row() -> None:
    now = time.time()
    member = _member()

    def secondary(recorded_ago: float) -> UsageHistory:
        return UsageHistory(
            account_id=_MEMBER_ID,
            window="secondary",
            used_percent=17.0,
            reset_at=int(now) + 3600,
            window_minutes=10080,
            capacity_credits=37800.0,
            recorded_at=datetime.fromtimestamp(now - recorded_ago, tz=timezone.utc).replace(tzinfo=None),
        )

    fresh = _state_from_account(
        account=member, primary_entry=None, secondary_entry=secondary(30), runtime=RuntimeState(), now=now
    )
    stale = _state_from_account(
        account=member, primary_entry=None, secondary_entry=secondary(601), runtime=RuntimeState(), now=now
    )

    assert fresh.capacity_credits == 37800.0
    assert fresh.secondary_used_percent == pytest.approx(17.0)
    assert stale.capacity_credits is None
    assert stale.secondary_used_percent is None


@pytest.mark.asyncio
async def test_opportunistic_chat_completions_ignore_member_capacity_at_admission(async_client):
    settings = await async_client.put(
        "/api/settings",
        json={"stickyThreadsEnabled": False, "totpRequiredOnLogin": False, "apiKeyAuthEnabled": True},
    )
    assert settings.status_code == 200
    created = await async_client.post("/api/api-keys/", json={"name": "opp", "trafficClass": "opportunistic"})
    assert created.status_code == 200
    await _seed(_chatgpt(status=AccountStatus.RATE_LIMITED), _member())
    store_member_catalog(_MEMBER_ID, {"gpt-5.2"})
    reset_at = int(time.time()) + 3600
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        await usage.add_entry(_CHATGPT_ID, 100.0, window="primary", reset_at=reset_at, window_minutes=300)
        await usage.add_entry(_CHATGPT_ID, 100.0, window="secondary", reset_at=reset_at, window_minutes=10080)
    get_account_selection_cache().invalidate()

    response = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
        json={"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == "usage_limit_reached"


# ---------------------------------------------------------------------------
# R2: routing eligibility never removes ownership evidence; weekly_first; cache.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_members", [False, True])
async def test_a_member_without_catalog_still_makes_a_conversation_ambiguous(db_setup, allow_members):
    await _registry_with("gpt-5.2")
    await _seed(_chatgpt(), _member())
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(
        model="gpt-5.2", require_unambiguous_account=True, allow_codex_lb_members=allow_members
    )

    assert selection.account is None
    assert selection.error_code == "conversation_owner_unavailable"


@pytest.mark.asyncio
async def test_weekly_first_ignores_an_ineligible_member_when_choosing_purchased_credits(db_setup):
    await _seed(_chatgpt(), _member())
    reset_at = int(time.time()) + 3600
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        await usage.add_entry(
            _CHATGPT_ID,
            100.0,
            window="secondary",
            reset_at=reset_at,
            window_minutes=10080,
            credits_has=True,
            credits_balance=50.0,
        )
        await usage.add_entry(
            _MEMBER_ID, 10.0, window="secondary", reset_at=reset_at, window_minutes=10080, capacity_credits=100.0
        )
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(routing_strategy="weekly_first")

    assert selection.account is not None
    assert selection.account.id == _CHATGPT_ID


@pytest.mark.asyncio
async def test_a_cached_selection_input_stops_routing_to_a_member_once_its_catalog_expires(db_setup):
    await _registry_with("gpt-5.2")
    await _seed(_chatgpt(), _member(routing_policy="burn_first"))
    store_member_catalog(_MEMBER_ID, {"gpt-5.2"})
    balancer = LoadBalancer(_repo_factory)
    balancer._selection_inputs_cache = AccountSelectionCache(ttl_seconds=60)  # the suite runs with TTL 0

    warm = await balancer.select_account(model="gpt-5.2", allow_codex_lb_members=True)
    assert warm.account is not None and warm.account.id == _MEMBER_ID

    store_member_catalog(_MEMBER_ID, {"gpt-5.2"}, fetched_at=time.time() - 3601)  # no cache invalidation
    expired = await balancer.select_account(model="gpt-5.2", allow_codex_lb_members=True)

    assert expired.account is not None
    assert expired.account.id == _CHATGPT_ID
