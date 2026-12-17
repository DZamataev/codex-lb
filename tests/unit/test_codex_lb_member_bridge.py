"""Bridge / direct-WS member guards: the send boundary and keyed health that waits for settlement."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

import app.modules.proxy.service as proxy_module
from app.core.clients.proxy import ProxyResponseError
from app.core.errors import openai_error
from app.modules.accounts.codex_lb_member import ACCOUNT_KIND_CODEX_LB
from app.modules.proxy._service.http_bridge.proxy_failover import (
    _HTTPBridgePreDispatchFailover,
    drain_deferred_member_health,
    record_member_handshake_failure,
)
from app.modules.proxy._service.http_bridge.request_submit import _send_http_bridge_request_text_with_archive_id
from app.modules.proxy._service.support import _DeferredAccountBackoffLifecycle, _WebSocketRequestState
from app.modules.proxy.account_cache import get_routing_availability_cache
from app.modules.proxy.codex_lb_errors import MEMBER_AUTH_REJECTED_CODE, MEMBER_NO_ACCOUNTS_CODE

pytestmark = pytest.mark.unit

_MEMBER_ID = "codex_lb_bridge_guard"


@pytest.fixture(autouse=True)
def _clean_routing_cache():
    get_routing_availability_cache().reset()
    yield
    get_routing_availability_cache().reset()


class _Upstream:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


def _member() -> Any:
    return SimpleNamespace(id=_MEMBER_ID, kind=ACCOUNT_KIND_CODEX_LB, upstream_key_generation=1, member_hold_version=1)


def _request_state(*, allowed: bool, reservation: object | None = None) -> _WebSocketRequestState:
    return _WebSocketRequestState(
        request_id="req_member_guard",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=cast(Any, reservation),
        started_at=0.0,
        codex_lb_members_allowed=allowed,
    )


@pytest.fixture
def member_catalog():
    """The member's current catalog (generation 1, like ``_member``); it lists ``gpt-5.4`` unless replaced."""
    from app.core.openai.member_catalog import clear_member_catalogs, store_member_catalog

    def store(slugs: set[str]) -> None:
        store_member_catalog(_MEMBER_ID, slugs, generation=1)

    store({"gpt-5.4"})
    yield store
    clear_member_catalogs()


def _session() -> Any:
    return SimpleNamespace(account=_member(), upstream=_Upstream(), upstream_reader_wakeup=asyncio.Event())


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["held_while_queued", "ineligible", "uncatalogued"])
async def test_member_turn_is_refused_at_the_send_boundary_before_dispatch(reason, member_catalog) -> None:
    session = _session()
    request_state = _request_state(allowed=reason != "ineligible")
    if reason == "uncatalogued":
        # The turn passed reuse; the member's own catalog dropped the model before send.
        member_catalog({"another-model"})
    if reason == "held_while_queued":
        # The turn already passed session reuse; the hold lands while it waits for admission.
        get_routing_availability_cache().note_member_hold(_MEMBER_ID, "auth", 2**31)
    started: list[bool] = []

    with pytest.raises(ProxyResponseError) as excinfo:
        await _send_http_bridge_request_text_with_archive_id(
            session,
            request_state,
            json.dumps({"type": "response.create", "model": "gpt-5.4"}),
            on_send_started=lambda: started.append(True),
        )

    assert excinfo.value.local_pre_dispatch_refusal  # cleanup settles it as undispatched
    assert started == []
    assert session.upstream.sent == []
    assert request_state.response_create_sent_at is None


@pytest.mark.asyncio
async def test_eligible_member_turn_crosses_the_send_boundary(member_catalog) -> None:
    session = _session()
    request_state = _request_state(allowed=True)

    await _send_http_bridge_request_text_with_archive_id(
        session, request_state, json.dumps({"type": "response.create", "model": "gpt-5.4"})
    )

    assert len(session.upstream.sent) == 1


class _Service:
    def __init__(self) -> None:
        self.proxy_errors: list[str] = []
        self.stream_errors: list[tuple[str, str]] = []
        self.released: list[object] = []
        self._load_balancer = SimpleNamespace(release_account_lease=self._release, record_error_backoff=self._backoff)

    async def _release(self, lease: object) -> None:
        self.released.append(lease)

    async def _backoff(self, account: Any) -> None:
        raise AssertionError("a member refusal is a hold, never an error backoff")

    async def _handle_proxy_error(self, account: Any, exc: ProxyResponseError) -> None:
        self.proxy_errors.append(account.id)

    async def _handle_stream_error(self, account: Any, error: Any, code: str) -> None:
        self.stream_errors.append((account.id, code))


def _member_refusal() -> ProxyResponseError:
    return ProxyResponseError(502, openai_error(MEMBER_AUTH_REJECTED_CODE, "codex-lb upstream member rejected its key"))


@pytest.mark.asyncio
async def test_keyed_bridge_member_refusal_holds_only_after_settlement() -> None:
    service = _Service()
    lifecycle = _DeferredAccountBackoffLifecycle(reservation=cast(Any, object()))
    failover = _HTTPBridgePreDispatchFailover(set(), _MEMBER_ID, False)

    moved = await failover.handle(
        cast(Any, service),
        _member(),
        None,
        _member_refusal(),
        required_account=False,
        deferred_account_backoff_lifecycle=lifecycle,
        defer_account_health_write=True,
    )

    assert moved and _MEMBER_ID in failover.excluded_account_ids
    assert service.proxy_errors == [] and service.stream_errors == []  # nothing before settlement
    lifecycle.settlement_confirmed = True
    await drain_deferred_member_health(cast(Any, service), lifecycle)
    await drain_deferred_member_health(cast(Any, service), lifecycle)  # drained once
    assert service.stream_errors == [(_MEMBER_ID, MEMBER_AUTH_REJECTED_CODE)]


@pytest.mark.asyncio
async def test_unkeyed_bridge_member_refusal_holds_at_once() -> None:
    service = _Service()
    failover = _HTTPBridgePreDispatchFailover(set(), None, False)

    assert await failover.handle(cast(Any, service), _member(), None, _member_refusal(), required_account=False)
    assert service.stream_errors == [(_MEMBER_ID, MEMBER_AUTH_REJECTED_CODE)]


@pytest.mark.asyncio
@pytest.mark.parametrize("keyed", [True, False])
async def test_bridge_reattach_member_refusal_waits_for_settlement_when_keyed(keyed) -> None:
    service = _Service()
    request_state = _request_state(allowed=True, reservation=object() if keyed else None)

    await record_member_handshake_failure(cast(Any, service), _member(), _member_refusal(), request_state)

    if keyed:
        assert service.stream_errors == [] and service.proxy_errors == []
        assert [(p.account.id, p.code) for p in request_state.deferred_keyed_stream_health] == [
            (_MEMBER_ID, MEMBER_AUTH_REJECTED_CODE)
        ]
    else:
        assert service.stream_errors == [(_MEMBER_ID, MEMBER_AUTH_REJECTED_CODE)]
        assert request_state.deferred_keyed_stream_health == []


@pytest.mark.asyncio
async def test_keyed_direct_websocket_member_refusal_defers_the_hold() -> None:
    handled: list[str] = []

    async def handle_connect_error(account: Any, exc: ProxyResponseError) -> Any:
        handled.append(account.id)
        return {"failure_class": "retryable_transient"}

    fake_proxy = SimpleNamespace(_handle_websocket_connect_error=handle_connect_error)
    request_state = _request_state(allowed=True, reservation=object())

    action = await proxy_module.ProxyService._decide_websocket_failover_action(
        cast(Any, fake_proxy),
        account=_member(),
        exc=_member_refusal(),
        request_state=request_state,
        attempt=1,
        max_attempts=3,
        deterministic_failover_enabled=True,
    )

    assert action == "failover_next"
    assert handled == []  # no health write during the failover decision
    assert [(p.account.id, p.code) for p in request_state.deferred_keyed_stream_health] == [
        (_MEMBER_ID, MEMBER_AUTH_REJECTED_CODE)
    ]


@pytest.mark.asyncio
async def test_precreated_member_failure_with_new_response_id_keeps_its_raw_code(monkeypatch) -> None:
    from contextlib import nullcontext

    from tests.unit.test_proxy_http_bridge import _make_bridge_session

    service = proxy_module.ProxyService(cast(Any, nullcontext()))
    request_state = _request_state(allowed=True)
    request_state.awaiting_response_created = True
    request_state.request_text = '{"type":"response.create"}'
    session = _make_bridge_session(key_value="member-precreated", pending_requests=deque([request_state]))
    session.account = cast(Any, SimpleNamespace(**{**vars(_member()), "status": "active", "plan_type": "codex_lb"}))
    finalized: list[Any] = []

    async def capture_finalize(*args: Any, **kwargs: Any) -> None:
        finalized.append((args, kwargs))

    monkeypatch.setattr(service, "_finalize_websocket_request_state", capture_finalize, raising=False)
    monkeypatch.setattr(service, "_handle_stream_error", AsyncMock())
    frame = json.dumps(
        {
            "type": "response.failed",
            "response": {"id": "resp_never_created", "error": {"code": "no_accounts", "message": "none"}},
        }
    )

    await service._process_http_bridge_upstream_text(session, frame)

    assert request_state.upstream_error_code_override == "no_accounts"
    assert request_state.member_failure is not None
    assert request_state.member_failure.code == MEMBER_NO_ACCOUNTS_CODE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "plan", "catalog", "reusable"),
    [
        (ACCOUNT_KIND_CODEX_LB, "codex_lb", {"gpt-member-reuse"}, True),
        (ACCOUNT_KIND_CODEX_LB, "codex_lb", {"another-model"}, False),
        (None, "free", None, False),
    ],
)
async def test_bridge_session_plan_check_skips_only_members(kind, plan, catalog, reusable):
    """A member is judged by its own current catalog, not a ChatGPT plan; a ChatGPT account outside the model's
    plans stays unreusable."""
    from app.core.clients.model_fetcher import _parse_upstream_model
    from app.core.openai.member_catalog import clear_member_catalogs, store_member_catalog
    from app.core.openai.model_registry import get_model_registry
    from app.modules.proxy._service.support import _http_bridge_session_supports_service_tier

    models = [_parse_upstream_model({"slug": "gpt-member-reuse", "available_in_plans": ["plus", "pro"]})]
    await get_model_registry().update({"plus": models, "pro": models})
    clear_member_catalogs()
    if catalog is not None:
        store_member_catalog("acc-reuse", catalog, generation=3)
    account = SimpleNamespace(id="acc-reuse", kind=kind, plan_type=plan, upstream_key_generation=3)
    session = SimpleNamespace(account=account, catalog_omission_quota_admission=None)
    for tier in (None, "auto"):
        assert (
            _http_bridge_session_supports_service_tier(
                cast(Any, session), request_model="gpt-member-reuse", request_service_tier=tier
            )
            is reusable
        )
