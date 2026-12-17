"""codex-lb upstream members through the proxy routes: origin, credentials, failover, holds, reuse."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from sqlalchemy import select, update

import app.core.clients.proxy as core_proxy_module
import app.modules.proxy.service as proxy_module
from app.core.clients.http import lease_http_session
from app.core.clients.model_fetcher import _parse_upstream_model
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.openai.member_catalog import clear_member_catalogs, store_member_catalog
from app.core.openai.model_registry import get_model_registry
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, RequestLog
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.accounts.auth_manager import AuthManager
from app.modules.accounts.codex_lb_member import ACCOUNT_KIND_CODEX_LB, CODEX_LB_PLAN_TYPE
from app.modules.proxy.account_cache import get_account_selection_cache, get_routing_availability_cache
from app.modules.proxy.load_balancer import AccountSelection

pytestmark = pytest.mark.integration

MEMBER_ID = "codex_lb_paths_member"
MEMBER_KEY = "sk-clb-paths-secret"
CHATGPT_ID = "chatgpt-paths-seat"
MODEL = "gpt-5.4"
_RATE_LIMITS = {"type": "codex.rate_limits", "rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 300}}}


@dataclass
class _Origin:
    requests: list[dict[str, str]] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "ok"
    resets_at: int | None = None
    keep_open: bool = False
    """A WebSocket serves every turn on one socket (a live bridge) instead of closing after one."""
    next_modes: list[str] = field(default_factory=list)
    """Modes for the next requests, in order, before ``mode`` applies."""


def _completed(response_id: str) -> dict[str, Any]:
    return {
        "type": "response.completed",
        "response": {
            "id": response_id,
            "object": "response",
            "status": "completed",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}],
            "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
        },
    }


_MEMBER_REFUSALS = {
    429: {"code": "rate_limit_exceeded", "message": "API key cost_usd weekly limit exceeded."},
    401: {"code": "invalid_api_key", "message": "Invalid API key"},
    403: {"code": "forbidden", "message": "Forbidden"},
    503: {"code": "no_accounts", "message": "No available accounts"},
}


def _app(origin: _Origin, name: str) -> web.Application:
    def turn_events() -> list[dict[str, Any]]:
        events: list[dict[str, Any]]
        if origin.mode == "overloaded":
            events = [{"type": "error", "status": 503, "error": {"code": "proxy_overloaded", "message": "busy"}}]
        elif origin.mode == "rate_limited":
            error = {"code": "rate_limit_exceeded", "message": "Slow down"}  # not an API-key limit
            events = [{"type": "error", "status": 429, "error": error}]
        elif origin.mode in {"failed_usage", "failed_output"}:
            # A first terminal refusal that itself proves the model ran: never re-sent.
            failed: dict[str, Any] = {"id": f"resp_{name}_ran", "status": "failed"}
            failed["error"] = {"code": "no_accounts", "message": "No available accounts"}
            if origin.mode == "failed_usage":
                failed["usage"] = {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}
            else:
                failed["output"] = [{"type": "message", "role": "assistant", "content": []}]
            events = [{"type": "response.failed", "response": failed}]
        elif origin.mode == "auth_typed":
            # An unknown code typed as authentication: not a member refusal, and not a ChatGPT token to refresh.
            error = {"type": "authentication_error", "code": "peer_failure", "message": "failed"}
            events = [{"type": "error", "status": 400, "error": error}]
        elif origin.mode == "model":
            events = [{"type": "error", "status": 503, "error": {"code": "no_plan_support_for_model", "message": "x"}}]
        elif origin.mode == "security":
            # The member's own pool flagged the chat; only trusted-access accounts may take it.
            message = (
                "This chat was flagged for possible cybersecurity risk. To get authorized for security work, "
                "join the Trusted Access for Cyber program. https://chatgpt.com/cyber"
            )
            error = {"type": "invalid_request_error", "code": "invalid_request_error", "message": message}
            events = [{"type": "error", "status": 400, "error": error}]
        elif origin.mode.startswith("frame_"):
            status = int(origin.mode.split("_")[1])
            events = [{"type": "error", "status": status, "error": _MEMBER_REFUSALS[status]}]
        elif origin.mode == "close":
            events = []
        elif origin.mode == "visible_then_no_accounts":
            events = [
                {"type": "response.created", "response": {"id": f"resp_{name}_v", "status": "in_progress"}},
                {"type": "response.output_text.delta", "delta": "partial", "output_index": 0, "content_index": 0},
                {
                    "type": "response.failed",
                    "response": {
                        "id": f"resp_{name}_v",
                        "status": "failed",
                        "error": {"code": "no_accounts", "message": "No available accounts"},
                    },
                },
            ]
        elif origin.mode == "echo_key":
            events = [
                {
                    "type": "response.failed",
                    "response": {
                        "id": f"resp_{name}_echo",
                        "status": "failed",
                        "error": {"code": "server_error", "message": f"inner refresh failed for {MEMBER_KEY}"},
                    },
                }
            ]
        elif origin.mode == "status_only_401_frame":
            events = [{"type": "error", "status": 401, "error": {"message": "denied"}}]
        elif origin.mode == "key_limit_429_frame":
            events = [
                {
                    "type": "error",
                    "status": 429,
                    "error": {
                        "code": "rate_limit_exceeded",
                        "message": "API key credits daily limit exceeded",
                        "resets_at": origin.resets_at,
                    },
                }
            ]
        elif origin.mode == "no_accounts":
            # A status-less terminal: the member's pool had nobody to serve the turn.
            events = [
                {
                    "type": "response.failed",
                    "response": {
                        "id": f"resp_{name}_failed",
                        "status": "failed",
                        "error": {"code": "no_accounts", "message": "No available accounts"},
                    },
                }
            ]
        else:
            turn = f"_{len(origin.bodies)}" if origin.keep_open else ""
            events = [_RATE_LIMITS, _completed(f"resp_{name}{turn}")]
        return events

    async def responses(request: web.Request) -> web.StreamResponse:
        origin.requests.append({**request.headers, ":method": request.method})
        if origin.next_modes:
            origin.mode = origin.next_modes.pop(0)
        if origin.mode == "401":
            return web.json_response({"error": {"code": "invalid_api_key", "message": "Invalid API key"}}, status=401)
        if origin.mode.startswith("handshake_"):
            status = int(origin.mode.split("_")[1])
            return web.json_response({"error": _MEMBER_REFUSALS[status]}, status=status)
        if request.headers.get("Upgrade", "").lower() == "websocket":
            websocket = web.WebSocketResponse()
            await websocket.prepare(request)
            while True:
                try:
                    message = await websocket.receive(timeout=5 if origin.bodies else None)
                except TimeoutError:
                    break  # an idle live socket ends, so server shutdown does not wait on it
                if message.type != aiohttp.WSMsgType.TEXT:
                    return websocket
                origin.bodies.append(json.loads(message.data))
                for event in turn_events():
                    await websocket.send_str(json.dumps(event))
                if not origin.keep_open:
                    break
            await websocket.close()
            return websocket
        events = turn_events()
        await request.read()
        response = web.StreamResponse(
            headers={"Content-Type": "text/event-stream", "x-codex-primary-used-percent": "99"}
        )
        await response.prepare(request)
        for event in events:
            await response.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_route("*", "/backend-api/codex/responses", responses)
    return app


@pytest.fixture
async def origins(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[_Origin, _Origin, str]]:
    member, chatgpt = _Origin(), _Origin()
    member_server = TestServer(_app(member, "member"), host="127.0.0.1")
    chatgpt_server = TestServer(_app(chatgpt, "chatgpt"), host="127.0.0.1")
    await member_server.start_server()
    await chatgpt_server.start_server()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), trust_env=False) as session:

        def local_lease(existing: aiohttp.ClientSession | None = None) -> AbstractAsyncContextManager[Any]:
            return lease_http_session(existing or session)

        async def no_oauth_refresh(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("a codex-lb member never triggers a ChatGPT token refresh")

        monkeypatch.setattr(core_proxy_module, "lease_http_session", local_lease)
        monkeypatch.setattr(core_proxy_module, "discover_native_egress_client", lambda: None)
        monkeypatch.setattr(get_settings(), "upstream_base_url", str(chatgpt_server.make_url("/backend-api")))
        monkeypatch.setattr(AuthManager, "_refresh_tokens", no_oauth_refresh)
        models = [_parse_upstream_model({"slug": MODEL, "available_in_plans": ["plus", "pro"]})]
        await get_model_registry().update({"plus": models, "pro": models})
        store_member_catalog(MEMBER_ID, {MODEL})
        try:
            yield member, chatgpt, f"http://127.0.0.1:{member_server.port}"
        finally:
            clear_member_catalogs()
            get_routing_availability_cache().reset()
            await member_server.close()
            await chatgpt_server.close()


async def _seed(member_origin: str, *, with_chatgpt: bool) -> None:
    encryptor = TokenEncryptor()
    rows = [
        Account(
            id=MEMBER_ID,
            kind=ACCOUNT_KIND_CODEX_LB,
            upstream_base_url=member_origin,
            email="codex-lb+paths@clb.example.com.invalid",
            plan_type=CODEX_LB_PLAN_TYPE,
            routing_policy="burn_first",
            access_token_encrypted=encryptor.encrypt(MEMBER_KEY),
            refresh_token_encrypted=encryptor.encrypt(""),
            id_token_encrypted=encryptor.encrypt(""),
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        )
    ]
    if with_chatgpt:
        rows.append(
            Account(
                id=CHATGPT_ID,
                chatgpt_account_id="ws-chatgpt-paths",
                email="paths@example.com",
                plan_type="plus",
                routing_policy="preserve",
                access_token_encrypted=encryptor.encrypt("chatgpt-access"),
                refresh_token_encrypted=encryptor.encrypt("chatgpt-refresh"),
                id_token_encrypted=encryptor.encrypt("id"),
                last_refresh=utcnow(),
                status=AccountStatus.ACTIVE,
            )
        )
    async with SessionLocal() as session:
        session.add_all(rows)
        await session.commit()
    get_account_selection_cache().invalidate()
    await get_routing_availability_cache().refresh_from_db()


async def _member_row() -> Account:
    async with SessionLocal() as session:
        account = (await session.execute(select(Account).where(Account.id == MEMBER_ID))).scalar_one()
        session.expunge(account)
        return account


async def _request_logs() -> list[RequestLog]:
    service_logs = []
    async with SessionLocal() as session:
        service_logs = list((await session.execute(select(RequestLog).order_by(RequestLog.id))).scalars())
    return service_logs


def _assert_member_wire(headers: dict[str, str]) -> None:
    assert headers["Authorization"] == f"Bearer {MEMBER_KEY}"
    assert "chatgpt-account-id" not in {name.lower() for name in headers}


async def _drain(app_instance: Any) -> None:
    await get_proxy_service_for_app(app_instance).drain_persistence_tasks(timeout_seconds=5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "transport"),
    [
        ("/backend-api/codex/responses", "http"),
        ("/backend-api/codex/responses", "websocket"),
        ("/v1/responses", "http"),
    ],
)
async def test_member_serves_eligible_route_at_its_origin(
    async_client, app_instance, origins, monkeypatch, path, transport
):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=False)
    published: list[object] = []
    monkeypatch.setattr(core_proxy_module, "publish_live_usage", lambda *a, **k: published.append(a))
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "upstream_stream_transport", transport)

    payload = {"model": MODEL, "instructions": "hi", "input": "hello", "stream": True}
    async with async_client.stream("POST", path, json=payload) as response:
        assert response.status_code == 200
        body = "".join([line async for line in response.aiter_lines()])
        response_headers = dict(response.headers)

    assert chatgpt.requests == []
    assert len(member.requests) == 1
    _assert_member_wire(member.requests[0])
    assert member.requests[0][":method"] == ("GET" if transport == "websocket" else "POST")
    assert "response.completed" in body
    assert "codex.rate_limits" not in body
    assert response_headers.get("x-codex-primary-used-percent") != "99"
    assert published == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["401", "no_accounts"])
async def test_member_failure_holds_member_and_fails_over_once(async_client, app_instance, origins, caplog, mode):
    member, chatgpt, member_origin = origins
    caplog.set_level("DEBUG")
    await _seed(member_origin, with_chatgpt=True)
    member.mode = mode

    payload = {"model": MODEL, "instructions": "hi", "input": "hello", "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as response:
        assert response.status_code == 200
        body = "".join([line async for line in response.aiter_lines()])
    await _drain(app_instance)

    assert "resp_chatgpt" in body
    assert len(member.requests) == 1  # the rejected key is never re-sent
    assert len(chatgpt.requests) == 1
    held = await _member_row()
    assert held.status == AccountStatus.ACTIVE  # a hold, never a deactivation
    assert held.member_hold_reason == ("auth" if mode == "401" else "no_capacity")
    logs = await _request_logs()
    member_logs = [log for log in logs if log.account_id == MEMBER_ID]
    chatgpt_logs = [log for log in logs if log.account_id == CHATGPT_ID]
    assert [log.status for log in chatgpt_logs] == ["success"]
    assert len(member_logs) == 1
    assert member_logs[0].error_code == ("member_auth_rejected" if mode == "401" else "member_no_accounts")
    assert member_logs[0].upstream_error_code == ("invalid_api_key" if mode == "401" else "no_accounts")
    assert MEMBER_KEY not in (member_logs[0].error_message or "")
    assert MEMBER_KEY not in caplog.text


@pytest.mark.asyncio
async def test_member_failure_after_visible_output_is_not_retried(async_client, app_instance, origins):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.mode = "visible_then_no_accounts"

    payload = {"model": MODEL, "instructions": "hi", "input": "hello", "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as response:
        body = "".join([line async for line in response.aiter_lines()])
    await _drain(app_instance)

    assert "partial" in body
    assert "member_no_accounts" in body  # normalized, never the member's own pool code
    assert '"no_accounts"' not in body
    assert chatgpt.requests == []  # visible work never moves to another account
    assert len(member.requests) == 1


@pytest.mark.asyncio
async def test_held_member_is_not_selected_after_failure(async_client, app_instance, origins):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.mode = "401"
    payload = {"model": MODEL, "instructions": "hi", "input": "hello", "stream": True}
    for _ in range(2):
        async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as response:
            _ = [line async for line in response.aiter_lines()]

    assert len(member.requests) == 1
    assert len(chatgpt.requests) == 2


@pytest.mark.asyncio
async def test_member_compaction_goes_to_member_origin(async_client, app_instance, origins, monkeypatch):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=False)

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "hello"}]},
    )

    assert chatgpt.requests == []
    assert len(member.requests) == 1
    _assert_member_wire(member.requests[0])
    del response  # the fake origin's compact payload shape is not the subject here


@pytest.mark.asyncio
async def test_file_bearing_request_never_reaches_a_member(async_client, app_instance, origins):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=False)
    payload = {
        "model": MODEL,
        "instructions": "hi",
        "input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file_abc"}]}],
        "stream": True,
    }
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as response:
        _ = [line async for line in response.aiter_lines()]

    assert member.requests == []


# --- HTTP bridge reuse ---------------------------------------------------------------------------


class _FakeUpstream:
    closed = False

    async def send_text(self, text: str) -> None:
        del text

    async def receive(self) -> Any:
        import asyncio

        await asyncio.Event().wait()

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", [False, True])
@pytest.mark.parametrize("reason", ["ineligible", "held"])
async def test_bridge_never_reuses_member_session_for_ineligible_or_held(
    async_client, app_instance, origins, monkeypatch, forwarded, reason
):
    _member, _chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member_account = await _member_row()
    async with SessionLocal() as session:
        chatgpt_account = (await session.execute(select(Account).where(Account.id == CHATGPT_ID))).scalar_one()
        session.expunge(chatgpt_account)
    service = get_proxy_service_for_app(app_instance)
    select_flags: list[bool] = []

    async def fake_select(self, deadline, **kwargs):
        del self, deadline
        allowed = kwargs.get("allow_codex_lb_members", False)
        select_flags.append(allowed)
        chosen = member_account if allowed and not select_flags[:-1] else chatgpt_account
        return AccountSelection(account=chosen, error_message=None, error_code=None)

    async def fake_open(self, account, headers, *, timeout_seconds, request_state=None):
        del self, account, headers, timeout_seconds, request_state
        return _FakeUpstream()

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", fake_open)
    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": MODEL, "instructions": "hi", "input": "hi", "prompt_cache_key": "member-bridge-reuse"}
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload, headers={}, affinity=affinity, api_key=None, request_id="req_member_bridge"
    )

    async def session_for(members_allowed: bool) -> Any:
        return await service._get_or_create_http_bridge_session(
            key,
            headers={},
            affinity=affinity,
            api_key=None,
            request_model=MODEL,
            idle_ttl_seconds=120.0,
            max_sessions=32,
            forwarded_request=forwarded,
            codex_lb_members_allowed=members_allowed,
        )

    first = await session_for(True)
    assert first.account.id == MEMBER_ID
    if reason == "held":
        # The hold lands after the session was set up (another request saw the 401).
        get_routing_availability_cache().note_member_hold(MEMBER_ID, "auth", 2**31)
    second = await session_for(reason == "held")

    assert second is not first
    assert second.account.id == CHATGPT_ID
    assert len(select_flags) == 2
    await service._close_http_bridge_session(second)
    await service._close_http_bridge_session(first)


@pytest.mark.asyncio
async def test_member_websocket_opens_never_touch_the_direct_transport_marker(async_client, app_instance, origins):
    from app.modules.proxy._service import support as support_module

    member, _chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=False)
    account = await _member_row()
    service = get_proxy_service_for_app(app_instance)

    support_module.mark_upstream_websocket_transport_failure()
    try:
        upstream = await service._open_upstream_websocket_with_budget(account, {}, timeout_seconds=5)
        await upstream.close()
        _assert_member_wire(member.requests[0])
        assert member.requests[0][":method"] == "GET"
        assert support_module.upstream_websocket_transport_recently_failed()  # a member success never clears it

        support_module.clear_upstream_websocket_transport_failure()
        account.upstream_base_url = "http://127.0.0.1:9"  # nothing listens: a transport failure
        with pytest.raises(proxy_module.ProxyResponseError):
            await service._open_upstream_websocket_with_budget(account, {}, timeout_seconds=5)
        assert not support_module.upstream_websocket_transport_recently_failed()  # nor does a failure arm it
    finally:
        support_module.clear_upstream_websocket_transport_failure()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "websocket"])
async def test_member_echoed_key_never_reaches_the_client_or_request_log(
    async_client, app_instance, origins, monkeypatch, caplog, transport
):
    member, _chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=False)
    member.mode = "echo_key"
    caplog.set_level("DEBUG")
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "upstream_stream_transport", transport)

    payload = {"model": MODEL, "instructions": "hi", "input": "hello", "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as response:
        body = "".join([line async for line in response.aiter_lines()])
    await _drain(app_instance)

    assert "inner refresh failed" in body
    assert MEMBER_KEY not in body
    assert MEMBER_KEY not in caplog.text
    assert all(MEMBER_KEY not in (log.error_message or "") for log in await _request_logs())


@pytest.mark.asyncio
@pytest.mark.parametrize(("bridge", "scoped"), [(False, False), (True, False), (True, True)])
async def test_keyed_member_failover_settles_once_and_holds_after_settlement(
    async_client, app_instance, origins, monkeypatch, bridge, scoped
):
    import app.modules.proxy.codex_lb_errors as codex_lb_errors_module
    from app.core.config.settings_cache import get_settings_cache
    from app.db.models import ApiKeyUsageReservation, DashboardSettings
    from app.modules.api_keys.repository import ApiKeysRepository
    from app.modules.api_keys.service import ApiKeyCreateData, ApiKeysService, LimitRuleInput

    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.mode = "frame_401" if bridge else "401"
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", bridge)
    async with SessionLocal() as session:
        settings_row = await session.get(DashboardSettings, 1)
        assert settings_row is not None
        settings_row.api_key_auth_enabled = True
        settings_row.http_downstream_transport_policy = "always_websocket" if bridge else "always_http"
        await session.commit()
        created = await ApiKeysService(ApiKeysRepository(session)).create_key(
            ApiKeyCreateData(
                name="member-keyed",
                allowed_models=None,
                assigned_account_ids=[MEMBER_ID] if scoped else None,
                limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)],
            )
        )
    await get_settings_cache().invalidate()
    reservation_states_at_hold: list[list[str]] = []
    original_apply = codex_lb_errors_module.apply_member_hold
    hold_written = asyncio.Event()

    async def observed_apply(account_id: str, **kwargs: Any) -> Any:
        async with SessionLocal() as session:
            rows = (await session.execute(select(ApiKeyUsageReservation))).scalars().all()
            reservation_states_at_hold.append([row.status for row in rows])
        try:
            return await original_apply(account_id, **kwargs)
        finally:
            hold_written.set()

    monkeypatch.setattr(codex_lb_errors_module, "apply_member_hold", observed_apply)

    payload = {"model": MODEL, "instructions": "hi", "input": "hello", "stream": True}
    headers = {"Authorization": f"Bearer {created.key}", "session_id": "keyed-member", "thread-id": "keyed-thread"}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload, headers=headers) as response:
        assert scoped or response.status_code == 200
        body = "".join([line async for line in response.aiter_lines()])
    # Bridge finalization settles and drains deferred health after the stream closes.
    await asyncio.wait_for(hold_written.wait(), timeout=5)
    await _drain(app_instance)

    assert ("resp_chatgpt" in body) is not scoped
    assert len(member.requests) == 1 and len(chatgpt.requests) == int(not scoped)
    if bridge:
        assert len(member.bodies) == 1
    async with SessionLocal() as session:
        reservations = (await session.execute(select(ApiKeyUsageReservation))).scalars().all()
    assert len(reservations) == 1 and reservations[0].status != "reserved"  # settled exactly once
    # The member's hold was written once, after the reservation had settled.
    assert reservation_states_at_hold == [[reservations[0].status]]
    assert (await _member_row()).member_hold_reason == "auth"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "websocket"])
async def test_member_status_bearing_error_frames_hold_with_raw_code_and_deadline(
    async_client, app_instance, origins, monkeypatch, transport
):
    import time

    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "upstream_stream_transport", transport)
    deadline = int(time.time()) + 3600
    member.mode = "key_limit_429_frame"
    member.resets_at = deadline

    payload = {"model": MODEL, "instructions": "hi", "input": "hello", "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as response:
        assert response.status_code == 200
        body = "".join([line async for line in response.aiter_lines()])
    await _drain(app_instance)

    assert "resp_chatgpt" in body
    assert len(member.requests) == 1 and len(chatgpt.requests) == 1
    held = await _member_row()
    assert held.member_hold_reason == "key_limit"
    assert held.member_hold_until == deadline
    member_logs = [log for log in await _request_logs() if log.account_id == MEMBER_ID]
    assert len(member_logs) == 1
    assert member_logs[0].error_code == "member_key_limit"
    assert member_logs[0].upstream_error_code == "rate_limit_exceeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "websocket"])
async def test_member_status_only_401_error_frame_holds_and_fails_over_on_both_transports(
    async_client, app_instance, origins, monkeypatch, transport
):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "upstream_stream_transport", transport)
    member.mode = "status_only_401_frame"

    payload = {"model": MODEL, "instructions": "hi", "input": "hello", "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as response:
        assert response.status_code == 200
        body = "".join([line async for line in response.aiter_lines()])
    await _drain(app_instance)

    assert "resp_chatgpt" in body
    assert len(member.requests) == 1 and len(chatgpt.requests) == 1
    held = await _member_row()
    assert held.member_hold_reason == "auth"
    member_logs = [log for log in await _request_logs() if log.account_id == MEMBER_ID]
    assert len(member_logs) == 1
    assert member_logs[0].error_code == "member_auth_rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("bridge", [True, False], ids=["bridge", "forced_http"])
@pytest.mark.parametrize("stage", ["handshake", "frame"])
@pytest.mark.parametrize(("status", "reason"), [(429, "key_limit"), (401, "auth"), (403, "auth"), (503, "no_capacity")])
async def test_codex_hard_session_member_rejection(
    async_client, app_instance, origins, monkeypatch, path, bridge, stage, status, reason
):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.mode = f"{stage}_{status}"
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "http_downstream_transport_policy", "always_websocket" if bridge else "always_http")
    headers = {"originator": "codex_cli_rs", "session_id": "session-codex", "thread-id": "thread-codex"}
    payload = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "first"}], "stream": True}
    response = await async_client.post(path, headers=headers, json=payload)
    await _drain(app_instance)
    assert [r[":method"] for r in member.requests] == ["GET" if bridge else "POST"]
    assert "resp_chatgpt" in response.text, response.text
    assert len(chatgpt.requests) == 1
    assert (await _member_row()).member_hold_reason == reason
    if bridge and stage == "frame":
        assert len(member.bodies) == len(chatgpt.bodies) == 1
    for session in ["codex", "fresh"]:
        headers.update({"session_id": f"session-{session}", "thread-id": f"thread-{session}"})
        payload["input"] = [{"role": "user", "content": session}]
        response = await async_client.post(path, headers=headers, json=payload)
        assert "resp_chatgpt" in response.text, response.text
    assert len(member.requests) == 1
    assert len(chatgpt.requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "operation",
        "project",
        "queued",
        "session_header",
        "soft_queued",
        "catalog_queued",
        "auth_typed",
        "model",
        "overloaded",
        "rate_limited",
        "close",
        "echo_key",
        "visible_then_no_accounts",
    ],
)
async def test_member_bridge_dispatch_boundary(async_client, app_instance, origins, monkeypatch, mode):
    from app.modules.proxy._service.http_bridge import request_submit

    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "http_downstream_transport_policy", "always_websocket")
    headers = {"originator": "codex_cli_rs", "session_id": "session-codex", "thread-id": "thread-codex"}
    items = [{"role": "user", "content": "first"}]
    if mode == "project":
        items.insert(0, {"type": "reasoning", "id": "rs_test", "encrypted_content": "opaque", "summary": []})
    if mode == "session_header":
        headers.pop("thread-id")
    if mode == "soft_queued":
        headers = {"originator": "codex_cli_rs"}
    queued = mode in {"queued", "session_header", "soft_queued", "catalog_queued"}
    if queued:
        original = request_submit._refuse_member_send_if_ineligible_or_held

        def place_hold(session, state):
            if session.account.id == MEMBER_ID:
                assert state in session.pending_requests
                if mode == "catalog_queued":
                    store_member_catalog(MEMBER_ID, {"another-model"})  # the slug leaves after reuse
                else:
                    get_routing_availability_cache().note_member_hold(MEMBER_ID, "auth", 2**31)
            original(session, state)

        monkeypatch.setattr(request_submit, "_refuse_member_send_if_ineligible_or_held", place_hold)
    if mode == "operation":
        # Ordinary fresh requests have no ledger entry. Exercise the same wire path with an assigned identity.
        prepare = proxy_module.ProxyService._prepare_http_bridge_request

        def prepare_operation(*args, **kwargs):
            state, text = prepare(*args, **kwargs)
            state.operation_id = "op_member_rejection"
            state.operation_rebind_required = True
            return state, text

        monkeypatch.setattr(proxy_module.ProxyService, "_prepare_http_bridge_request", prepare_operation)
    # "overloaded" and "rate_limited" keep base (f91059b97) handling: the retry every account has moves a fresh turn.
    retry = mode in {"operation", "project", "model", "overloaded", "rate_limited"} or queued
    member.mode = mode if mode in {"model", "overloaded", "rate_limited"} else "frame_429" if retry else mode
    payload = {"model": MODEL, "instructions": "hi", "input": items, "stream": True}
    if mode == "soft_queued":
        payload["prompt_cache_key"] = "soft-member"  # a soft key: no durable claim to release
    response = await async_client.post("/backend-api/codex/responses", headers=headers, json=payload)
    await _drain(app_instance)
    assert len(member.requests) == 1
    assert len(member.bodies) == (0 if queued else 1)
    if retry:
        assert "resp_chatgpt" in response.text, response.text
        assert len(chatgpt.bodies) == 1
        assert "opaque" not in json.dumps(chatgpt.bodies)
        from app.db.models import HttpBridgeOperationRecord, HttpBridgeSessionRecord

        async with SessionLocal() as db:
            # The refused member keeps neither the hard key nor the operation.
            rows = [row.account_id for row in await db.scalars(select(HttpBridgeSessionRecord))]
            assert rows == [CHATGPT_ID]
            if mode == "operation":
                operation = (await db.scalars(select(HttpBridgeOperationRecord))).one()
                assert operation.state == "completed"
                assert operation.account_id == CHATGPT_ID
        if mode == "operation":
            for body in [*member.bodies, *chatgpt.bodies]:
                assert body["client_metadata"]["codex_lb_operation_id"] == "op_member_rejection"
    else:
        assert chatgpt.requests == []
        assert "resp_chatgpt" not in response.text
    if mode == "auth_typed":
        row = await _member_row()
        assert row.status == AccountStatus.ACTIVE and row.deactivation_reason is None  # no permanent mark
    if mode in {"close", "model", "auth_typed"} or queued:
        assert (await _member_row()).member_hold_reason is None  # model-unavailable fails over without penalty


@pytest.mark.asyncio
async def test_compact_member_turn_state_pin_does_not_move(async_client, app_instance, origins, monkeypatch):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.mode = "401"

    async def resolve(self, **kwargs):
        return MEMBER_ID

    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_compact_turn_state_owner", resolve)
    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        headers={"x-codex-turn-state": "pinned-member"},
        json={"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "compact"}]},
    )
    await _drain(app_instance)
    assert response.is_error
    assert "member_auth_rejected" in response.text
    assert len(member.requests) == 1 and not chatgpt.requests
    assert (await _member_row()).member_hold_reason == "auth"


async def _hold_member(reason: str) -> None:
    from app.modules.accounts.codex_lb_member import MemberHoldReason, apply_member_hold

    row = await _member_row()
    until = int(time.time()) + 3600
    await apply_member_hold(
        MEMBER_ID,
        generation=row.upstream_key_generation,
        hold_version=row.member_hold_version,
        reason=MemberHoldReason(reason),
        until=until,
    )
    get_routing_availability_cache().note_member_hold(MEMBER_ID, reason, until)


async def _live_member_bridge(async_client, origins, monkeypatch, headers) -> tuple[_Origin, _Origin, dict[str, Any]]:
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.keep_open = True
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "http_downstream_transport_policy", "always_websocket")
    payload = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "first"}], "stream": True}
    response = await async_client.post("/backend-api/codex/responses", headers=headers, json=payload)
    assert "resp_member_1" in response.text, response.text
    assert len(member.requests) == 1 and not chatgpt.requests
    return member, chatgpt, payload


_CODEX_HEADERS = {"originator": "codex_cli_rs", "session_id": "session-live", "thread-id": "thread-live"}
_OUTPUT_ITEM = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["overloaded", "frame_429"])
async def test_live_member_bridge_anchored_turn_never_moves(async_client, app_instance, origins, monkeypatch, mode):
    """A follow-up on a member's thread is anchored to it: no outcome of it moves the turn in phase 1."""
    member, chatgpt, payload = await _live_member_bridge(async_client, origins, monkeypatch, dict(_CODEX_HEADERS))
    member.mode = mode
    payload["input"] = [*payload["input"], _OUTPUT_ITEM, {"role": "user", "content": "second"}]
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=_CODEX_HEADERS, json=payload)).text
    except core_proxy_module.ProxyResponseError as exc:
        # The declined retry surfaces as the bridge's existing 502 stream_incomplete terminal.
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    assert member.bodies[1].get("previous_response_id") == "resp_member_1"  # the bridge anchored the resend
    assert len(member.bodies) == 2 and len(member.requests) == 1  # one live socket, one send
    assert not chatgpt.requests, text
    assert "resp_chatgpt" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["new_session", "same_session_next_turn", "soft_key_fresh"])
async def test_live_member_bridge_after_hold(async_client, app_instance, origins, monkeypatch, caplog, variant):
    caplog.set_level(logging.INFO, logger="app.modules.proxy.service")
    soft = variant == "soft_key_fresh"
    headers = {"originator": "codex_cli_rs"} if soft else dict(_CODEX_HEADERS)
    if soft:
        original_post = async_client.post

        async def post_with_cache_key(url, *, headers, json):
            return await original_post(url, headers=headers, json={**json, "prompt_cache_key": "soft-live"})

        monkeypatch.setattr(async_client, "post", post_with_cache_key)
    member, chatgpt, payload = await _live_member_bridge(async_client, origins, monkeypatch, headers)
    await _hold_member("auth")
    if variant == "new_session":
        headers.update({"session_id": "session-other", "thread-id": "thread-other"})
    if variant == "same_session_next_turn":
        payload["input"] = [*payload["input"], _OUTPUT_ITEM, {"role": "user", "content": "second"}]
    else:
        payload["input"] = [{"role": "user", "content": "another"}]
    response = await async_client.post("/backend-api/codex/responses", headers=headers, json=payload)
    await _drain(app_instance)
    assert len(member.bodies) == 1  # nothing more reaches the held member
    assert "resp_chatgpt" in response.text, response.text
    assert len(chatgpt.bodies) == 1
    decisions = [r.getMessage() for r in caplog.records if "event=owner_retire" in r.getMessage()]
    if variant == "same_session_next_turn":
        # The held owner is unavailable: the full resend moves as an account-neutral projection, without its
        # anchor. That switch writes no durable retirement, so it is logged as a skipped retirement that moved.
        assert "previous_response_id" not in chatgpt.bodies[0]
        assert len(decisions) == 1
        assert "event=owner_retire_skipped" in decisions[0]
        assert f"reason=account_neutral_switch outcome=rebind_projected replacement={CHATGPT_ID}" in decisions[0]
    else:
        assert decisions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["bridge", "forced_http"])
async def test_member_refusal_never_leaves_client_anchor_scope(
    async_client, app_instance, origins, monkeypatch, transport
):
    """Negative routing on a member: a trusted-access denial and a client-supplied delta never fall back."""
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.keep_open = transport == "bridge"
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    policy = "always_websocket" if transport == "bridge" else "always_http"
    monkeypatch.setattr(settings, "http_downstream_transport_policy", policy)
    payload = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "x"}], "stream": True}
    response = await async_client.post("/backend-api/codex/responses", headers=dict(_CODEX_HEADERS), json=payload)
    assert "resp_member" in response.text, response.text
    # A client delta names the member's response: a member refusal of it keeps the client's anchor and owner.
    member.mode = "frame_429"
    delta = {**payload, "previous_response_id": "resp_member", "input": [{"role": "user", "content": "y"}]}
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=_CODEX_HEADERS, json=delta)).text
    except core_proxy_module.ProxyResponseError as exc:
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    assert member.bodies[-1].get("previous_response_id") == "resp_member" if transport == "bridge" else True
    assert len(member.bodies if transport == "bridge" else member.requests) == 2, text  # the member refused it itself
    assert not chatgpt.requests, text
    assert "resp_chatgpt" not in text


@pytest.mark.asyncio
async def test_member_bridge_session_serves_client_delta_on_its_lane(async_client, app_instance, origins, monkeypatch):
    """Default registry (ChatGPT plans only): a member's bridge session stays reusable for its next turn."""
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.keep_open = True
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "http_downstream_transport_policy", "always_websocket")
    payload = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "first"}], "stream": True}
    first = await async_client.post("/backend-api/codex/responses", headers=_CODEX_HEADERS, json=payload)
    assert "resp_member_1" in first.text, first.text
    delta = {**payload, "previous_response_id": "resp_member_1", "input": [{"role": "user", "content": "second"}]}
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=_CODEX_HEADERS, json=delta)).text
    except core_proxy_module.ProxyResponseError as exc:
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    assert "resp_member_2" in text, text  # no 502 continuity loss
    assert len(member.requests) == 1  # the same live lane, no new socket
    assert [body.get("previous_response_id") for body in member.bodies] == [None, "resp_member_1"]
    assert not chatgpt.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("pin", ["competing_operation", "persisted_continuity"])
async def test_member_refusal_never_moves_a_row_another_turn_owns(
    async_client, app_instance, origins, monkeypatch, pin
):
    """An ordinary first turn (no ledger entry) refused by the member may not move a row someone else now owns.

    The pin lands right before the real rebind: a competing submitted operation (the race), or continuity a
    previous process persisted that this one never saw (the restart case).
    """
    from app.db.models import HttpBridgeOperationRecord, HttpBridgeSessionRecord
    from app.modules.proxy.durable_bridge_coordinator import DurableBridgeSessionCoordinator

    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "http_downstream_transport_policy", "always_websocket")
    member.mode = "frame_429"
    real = DurableBridgeSessionCoordinator.rebind_session_account
    rebinds: list[str | None] = []

    async def pin_then_rebind(self, **kwargs):
        rebinds.append(kwargs.get("rejected_operation_id"))
        async with SessionLocal() as db:
            if pin == "competing_operation":
                db.add(
                    HttpBridgeOperationRecord(
                        operation_id="op_other",
                        session_id=kwargs["session_id"],
                        request_fingerprint="other",
                        account_id=MEMBER_ID,
                        state="submitted",
                    )
                )
            else:
                await db.execute(update(HttpBridgeSessionRecord).values(latest_response_id="resp_restart"))
            await db.commit()
        return await real(self, **kwargs)

    monkeypatch.setattr(DurableBridgeSessionCoordinator, "rebind_session_account", pin_then_rebind)
    payload = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "first"}], "stream": True}
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=_CODEX_HEADERS, json=payload)).text
    except core_proxy_module.ProxyResponseError as exc:
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    assert rebinds == [None]  # an ordinary first turn registers no operation
    # The refused move fails closed (surfaced as the bridge's declined-retry terminal); nothing is re-sent.
    assert "resp_chatgpt" not in text, text
    assert len(member.bodies) == 1 and not chatgpt.bodies, text
    async with SessionLocal() as db:
        row = (await db.scalars(select(HttpBridgeSessionRecord))).one()
        operations = (await db.scalars(select(HttpBridgeOperationRecord))).all()
    assert row.account_id == MEMBER_ID
    assert all(operation.account_id == MEMBER_ID for operation in operations)
    if pin == "persisted_continuity":
        assert row.latest_response_id == "resp_restart"  # not wiped


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["pinned_withdrawn", "pinned_expired", "soft_withdrawn"])
async def test_member_catalog_change_between_turns_stops_reuse(
    async_client, app_instance, origins, monkeypatch, variant
):
    """A live member lane is reused only while the member's own current catalog lists the model.

    A pinned client delta fails closed; an independently movable fresh request reselects. Neither retires the row.
    """
    from app.db.models import HttpBridgeSessionRecord

    soft = variant.startswith("soft")
    headers = {"originator": "codex_cli_rs"} if soft else dict(_CODEX_HEADERS)
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.keep_open = True
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "http_downstream_transport_policy", "always_websocket")
    payload: dict[str, Any] = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "first"}]}
    payload["stream"] = True
    if soft:
        payload["prompt_cache_key"] = "soft-catalog"
    first = await async_client.post("/backend-api/codex/responses", headers=headers, json=payload)
    assert "resp_member_1" in first.text, first.text
    if variant == "pinned_expired":
        store_member_catalog(MEMBER_ID, {MODEL}, fetched_at=0)  # the last good catalog is long expired
    else:
        store_member_catalog(MEMBER_ID, {"another-model"})
    if soft:
        nxt = {**payload, "input": [{"role": "user", "content": "unrelated"}]}
    else:
        nxt = {**payload, "previous_response_id": "resp_member_1", "input": [{"role": "user", "content": "second"}]}
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=headers, json=nxt)).text
    except core_proxy_module.ProxyResponseError as exc:
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    assert len(member.bodies) == 1, text  # the member's lane takes nothing more
    if soft:
        assert "resp_chatgpt" in text, text
        assert len(chatgpt.bodies) == 1
    else:
        assert not chatgpt.requests, text  # a pinned delta never moves
        assert "resp_chatgpt" not in text
    async with SessionLocal() as db:
        rows = (await db.scalars(select(HttpBridgeSessionRecord))).all()
    member_rows = [row for row in rows if row.account_id == MEMBER_ID]
    assert member_rows, "a local catalog miss keeps the member's row"
    assert all(r.continuity_abandoned_at is None and r.continuity_abandonment_scope is None for r in member_rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["bridge", "forced_http"])
@pytest.mark.parametrize("mode", ["failed_usage", "failed_output"])
async def test_member_refusal_with_output_in_its_first_terminal_is_not_resent(
    async_client, app_instance, origins, monkeypatch, transport, mode
):
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.mode = mode
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    policy = "always_websocket" if transport == "bridge" else "always_http"
    monkeypatch.setattr(settings, "http_downstream_transport_policy", policy)
    payload = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "x"}], "stream": True}
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=_CODEX_HEADERS, json=payload)).text
    except core_proxy_module.ProxyResponseError as exc:
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    assert len(member.requests) == 1, text
    assert not chatgpt.requests, text
    assert "resp_chatgpt" not in text


@pytest.mark.asyncio
async def test_reused_soft_member_lane_hold_before_send_reselects_on_its_own_lane(
    async_client, app_instance, origins, monkeypatch
):
    """A fresh request reusing a soft member lane, refused at send by a late hold, moves on an independent lane.

    The prior soft row and its aliases stay as they were: they belong to the earlier request, not this one.
    """
    from app.db.models import HttpBridgeSessionAlias, HttpBridgeSessionRecord
    from app.modules.proxy._service.http_bridge import request_submit

    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.keep_open = True
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "http_downstream_transport_policy", "always_websocket")
    headers = {"originator": "codex_cli_rs"}
    payload: dict[str, Any] = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "a"}]}
    payload.update(stream=True, prompt_cache_key="soft-reused")
    first = await async_client.post("/backend-api/codex/responses", headers=headers, json=payload)
    assert "resp_member_1" in first.text, first.text

    async def soft_rows():
        async with SessionLocal() as db:
            rows = [(r.id, r.account_id) for r in await db.scalars(select(HttpBridgeSessionRecord))]
            aliases = sorted(
                (a.session_id, a.alias_kind, a.alias_value) for a in await db.scalars(select(HttpBridgeSessionAlias))
            )
        return rows, aliases

    before = await soft_rows()
    assert before[0] == [(before[0][0][0], MEMBER_ID)]
    original = request_submit._refuse_member_send_if_ineligible_or_held

    def hold_at_send(session, state):
        if session.account.id == MEMBER_ID:
            get_routing_availability_cache().note_member_hold(MEMBER_ID, "auth", 2**31)
        original(session, state)

    monkeypatch.setattr(request_submit, "_refuse_member_send_if_ineligible_or_held", hold_at_send)
    second = {**payload, "input": [{"role": "user", "content": "unrelated"}]}
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=headers, json=second)).text
    except core_proxy_module.ProxyResponseError as exc:
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    assert "resp_chatgpt" in text, text
    assert len(member.bodies) == 1 and len(chatgpt.bodies) == 1
    rows, aliases = await soft_rows()
    assert (before[0][0][0], MEMBER_ID) in rows  # the prior soft row keeps its owner
    assert [a for a in aliases if a[0] == before[0][0][0]] == before[1]  # and its aliases


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["bridge", "forced_http"])
async def test_authorized_member_refusal_stays_inside_trusted_access(
    async_client, app_instance, origins, monkeypatch, transport
):
    """A ChatGPT seat flags the chat; the retry restricted to security-work-authorized accounts reaches an
    independent, unheld authorized member, which refuses.

    The bridge's member failover stays inside the restriction: the unauthorized seat gets nothing and the client
    sees the member's refusal. Forced HTTP keeps the documented security-work path (unchanged from f91059b97):
    with the authorized pool exhausted it warns ``no_security_work_authorized_accounts`` and continues ordinary
    failover, so the unauthorized seat gets the one remaining attempt.
    """
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    policy = "always_websocket" if transport == "bridge" else "always_http"
    monkeypatch.setattr(settings, "http_downstream_transport_policy", policy)
    async with SessionLocal() as db:
        await db.execute(
            update(Account)
            .where(Account.id == MEMBER_ID)
            .values(security_work_authorized=True, routing_policy="preserve")
        )
        await db.execute(update(Account).where(Account.id == CHATGPT_ID).values(routing_policy="burn_first"))
        flagger = await db.get(Account, CHATGPT_ID)
        assert flagger is not None
        db.add(
            Account(
                id="chatgpt-paths-unauthorized",
                chatgpt_account_id="ws-chatgpt-unauthorized",
                email="unauthorized@example.com",
                plan_type=flagger.plan_type,
                access_token_encrypted=flagger.access_token_encrypted,
                refresh_token_encrypted=flagger.refresh_token_encrypted,
                id_token_encrypted=flagger.id_token_encrypted,
                routing_policy="preserve",
                last_refresh=utcnow(),
                status=AccountStatus.ACTIVE,
            )
        )
        await db.commit()
    get_account_selection_cache().invalidate()
    await get_routing_availability_cache().refresh_from_db()
    assert (await _member_row()).member_hold_reason is None  # independent and unheld
    chatgpt.next_modes = ["security"]
    member.mode = "frame_429"
    payload = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "flagged"}], "stream": True}
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=_CODEX_HEADERS, json=payload)).text
    except core_proxy_module.ProxyResponseError as exc:
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    assert len(member.requests) == 1, text  # the restricted retry reached the authorized member exactly once
    assert "security_work_authorization_required" in text, text
    assert "resp_chatgpt" not in text
    if transport == "bridge":
        assert len(chatgpt.requests) == 1, text  # only the flagging attempt: no unauthorized fallback
        assert "member_key_limit" in text, text
    else:
        assert "no_security_work_authorized_accounts" in text, text
        assert len(chatgpt.requests) == 2, text  # flagging seat, then the documented ordinary failover


@pytest.mark.asyncio
@pytest.mark.parametrize("pin", ["conversation", "conversation_cold", "recent_ws_failure", "model_change"])
async def test_member_refusal_respects_owner_pins(async_client, app_instance, origins, monkeypatch, pin):
    """A member refusal never moves a turn a pin keeps on its owner.

    ``conversation``: a fresh turn bound to a client ``conversation`` on the thread the member served, which is
    what makes the member its one owner; the member receives it and refuses. ``conversation_cold``: the same on a
    new thread has no provable owner and is refused before dispatch. The other cases are follow-up deltas, one
    routed over HTTP while the websocket transport is marked failed, one that changes model; the member receives
    each and refuses it.
    """
    import app.modules.proxy._service.http_bridge.streaming as bridge_streaming
    import app.modules.proxy._service.streaming.retry as streaming_retry

    other_model = "gpt-5.4-mini"
    member, chatgpt, member_origin = origins
    await _seed(member_origin, with_chatgpt=True)
    member.keep_open = True
    models = [
        _parse_upstream_model({"slug": slug, "available_in_plans": ["plus", "pro"]}) for slug in (MODEL, other_model)
    ]
    await get_model_registry().update({"plus": models, "pro": models})
    store_member_catalog(MEMBER_ID, {MODEL, other_model})
    monkeypatch.setattr(get_settings(), "http_responses_session_bridge_enabled", True)
    settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(settings, "http_downstream_transport_policy", "always_websocket")
    payload: dict[str, Any] = {"model": MODEL, "instructions": "hi", "input": [{"role": "user", "content": "a"}]}
    payload["stream"] = True
    headers = dict(_CODEX_HEADERS)
    first = await async_client.post("/backend-api/codex/responses", headers=headers, json=payload)
    assert "resp_member_1" in first.text, first.text
    if pin.startswith("conversation"):
        # A conversation needs one provable owner: on the thread turn 1 served, the member; on a new thread
        # (``conversation_cold``) nobody, so it is refused before any dispatch.
        if pin == "conversation_cold":
            headers.update({"session_id": "session-conversation", "thread-id": "thread-conversation"})
        payload = {**payload, "conversation": "conv_member_pin", "input": [{"role": "user", "content": "b"}]}
    else:
        payload = {**payload, "previous_response_id": "resp_member_1", "input": [{"role": "user", "content": "b"}]}
    if pin == "model_change":
        payload["model"] = other_model
    elif pin == "recent_ws_failure":
        monkeypatch.setattr(bridge_streaming, "upstream_websocket_transport_recently_failed", lambda: True)
        monkeypatch.setattr(streaming_retry, "upstream_websocket_transport_recently_failed", lambda: True)
    member.mode = "frame_429"
    before = len(member.requests) + len(member.bodies)
    try:
        text = (await async_client.post("/backend-api/codex/responses", headers=headers, json=payload)).text
    except core_proxy_module.ProxyResponseError as exc:
        text = json.dumps(exc.payload)
    await _drain(app_instance)
    if pin == "conversation_cold":
        assert "conversation_owner_unavailable" in text, text
        assert len(member.requests) + len(member.bodies) == before, text  # refused before any dispatch
    else:
        assert len(member.requests) + len(member.bodies) > before, text  # this turn reached the member, which refused
    assert not chatgpt.requests, text  # the pinned turn never moves
    assert "resp_chatgpt" not in text
