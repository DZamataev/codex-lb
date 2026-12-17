"""A reused direct-WebSocket member socket never takes a turn the member may not serve."""

from __future__ import annotations

import json
from collections import deque

import pytest
from fastapi.testclient import TestClient

import app.modules.proxy.api as proxy_api_module
import app.modules.proxy.service as proxy_module
from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts.codex_lb_member import ACCOUNT_KIND_CODEX_LB, CODEX_LB_PLAN_TYPE
from app.modules.proxy._load_balancer.types import AccountLease
from app.modules.proxy.account_cache import get_routing_availability_cache
from tests.integration.test_proxy_websocket_responses import (
    _assert_ws_single_response_lifecycle_completed,
    _completed_first_turn_upstream_batch,
    _receive_until_terminal,
    _SequencedUpstreamWebSocket,
    _websocket_settings,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(20)]

_PATH = "/backend-api/codex/responses"
_FIRST = {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
_FILE = {"role": "user", "content": [{"type": "input_file", "file_id": "file_member_reuse"}]}


def _create(items, *, parent=None):
    payload = {"type": "response.create", "model": "gpt-5.4", "input": items, "stream": True}
    if parent is not None:
        payload["previous_response_id"] = parent
    return payload


def _member() -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id="codex_lb_ws_reuse",
        kind=ACCOUNT_KIND_CODEX_LB,
        upstream_base_url="https://clb.example.com",
        email="codex-lb+ws@clb.example.com.invalid",
        plan_type=CODEX_LB_PLAN_TYPE,
        access_token_encrypted=encryptor.encrypt("sk-member"),
        refresh_token_encrypted=encryptor.encrypt(""),
        id_token_encrypted=encryptor.encrypt(""),
        last_refresh=proxy_module.utcnow(),
        status=AccountStatus.ACTIVE,
    )


def _chatgpt() -> Account:
    return Account(
        id="chatgpt_ws_reuse",
        chatgpt_account_id="chatgpt_ws_reuse",
        email="ws-reuse@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=proxy_module.utcnow(),
        status=AccountStatus.ACTIVE,
    )


async def _seed(*accounts: Account) -> None:
    async with SessionLocal() as session:
        session.add_all(accounts)
        await session.commit()
        for account in accounts:
            await session.refresh(account)
            session.expunge(account)


@pytest.mark.parametrize("reason", ["held_after_setup", "file_input"])
def test_reused_member_socket_reconnects_movable_turn_elsewhere(app_instance, monkeypatch, reason):
    member, chatgpt = _member(), _chatgpt()
    member_upstream = _SequencedUpstreamWebSocket(
        [], deferred_message_batches=[_completed_first_turn_upstream_batch("r1")]
    )
    chatgpt_upstream = _SequencedUpstreamWebSocket(
        [], deferred_message_batches=[_completed_first_turn_upstream_batch("r2")]
    )
    connections = deque([(member, member_upstream), (chatgpt, chatgpt_upstream)])
    connect_flags: list[bool] = []

    class SettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow(*_args, **_kwargs):
        return None

    async def connect(service, headers, *, request_state, **kwargs):
        del service, headers, kwargs
        connect_flags.append(request_state.codex_lb_members_allowed)
        account, upstream = connections.popleft()
        request_state.websocket_stream_lease = AccountLease(
            lease_id=f"member-reuse-{len(connect_flags)}",
            account_id=account.id,
            kind="stream",
            acquired_at=0.0,
            api_key_id=None,
        )
        return account, upstream

    async def write_request_log(service, **kwargs):
        return None

    async def release(load_balancer, lease):
        return None

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: SettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", connect)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", write_request_log)
    monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", release)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_file_account_for_responses", allow, raising=False)

    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(_seed, member, chatgpt)
        try:
            with client.websocket_connect(_PATH) as websocket:
                websocket.send_json(_create([_FIRST]))
                events, disconnect = _receive_until_terminal(websocket)
                assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == "r1"
                if reason == "held_after_setup":
                    get_routing_availability_cache().note_member_hold(member.id, "auth", 2**31)
                    second = _create([_FIRST, _FIRST])
                else:
                    second = _create([_FIRST, _FILE])
                websocket.send_json(second)
                events, disconnect = _receive_until_terminal(websocket)
                assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == "r2"
        finally:
            get_routing_availability_cache().reset()

    # The member socket carried only the turn it was opened for; the next turn reconnected through selection.
    assert len(member_upstream.sent_text) == 1
    assert member_upstream.closed
    assert len(chatgpt_upstream.sent_text) == 1
    assert json.loads(chatgpt_upstream.sent_text[0])["type"] == "response.create"
    assert connect_flags == [True, reason != "file_input"]


def test_member_idle_close_1001_signals_reconnect_without_penalty(app_instance, monkeypatch):
    import threading

    from starlette.websockets import WebSocket

    import app.modules.proxy.codex_lb_errors as codex_lb_errors_module
    from tests.integration.test_proxy_websocket_responses import _FakeUpstreamMessage
    from tests.integration.test_websocket_idle_loss import _IdleSocketFixture

    member = _member()
    first = _SequencedUpstreamWebSocket([], deferred_message_batches=[_completed_first_turn_upstream_batch("r1")])
    fixture = _IdleSocketFixture(monkeypatch, [first])
    original_prepare = fixture.prepare

    async def prepare_member():
        await original_prepare()
        await _seed(member)
        fixture.account = member

    health_writes: list[object] = []
    holds: list[object] = []

    async def record_health(service, account, *args, **kwargs):
        health_writes.append((account.id, args))

    async def record_hold(*args, **kwargs):
        holds.append(args)

    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", record_health)
    monkeypatch.setattr(codex_lb_errors_module, "apply_member_hold", record_hold)
    closed = threading.Event()
    close_codes: list[int] = []
    original_close = WebSocket.close

    async def close(ws, code=1000, reason=None):
        close_codes.append(code)
        await original_close(ws, code, reason)
        closed.set()

    monkeypatch.setattr(WebSocket, "close", close)
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(prepare_member)
        with client.websocket_connect(_PATH, headers=fixture.headers()) as downstream:
            downstream.send_json(_create([_FIRST]))
            events, disconnect = _receive_until_terminal(downstream)
            assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == "r1"
            # The member closes its idle socket (clb does this after 120 s): nothing is pending.
            client.portal.call(first._messages.put_nowait, _FakeUpstreamMessage(kind="close", close_code=1001))
            assert closed.wait(2)
            assert close_codes[0] == 1012

    assert health_writes == []
    assert holds == []


@pytest.mark.parametrize("path", [_PATH, "/v1/responses"])
@pytest.mark.parametrize("mode", ["rejection", "reused", "close", "send"])
def test_direct_member_first_turn_failover(app_instance, monkeypatch, path, mode):
    from app.core.openai.member_catalog import clear_member_catalogs, store_member_catalog
    from tests.integration.test_codex_lb_member_paths import CHATGPT_ID, MEMBER_ID, MODEL
    from tests.integration.test_codex_lb_member_paths import _seed as seed_pool
    from tests.integration.test_proxy_websocket_responses import (
        _FailingSendUpstreamWebSocket,
        _FakeUpstreamMessage,
        _ws_event,
    )

    async def prepare():
        await seed_pool("http://127.0.0.1:9", with_chatgpt=True)
        store_member_catalog(MEMBER_ID, {MODEL})

    rejection = _ws_event({"type": "error", "status": 401, "error": {"message": "denied"}})
    batches = [_completed_first_turn_upstream_batch("r1")] if mode == "reused" else []
    batches.append([_FakeUpstreamMessage("close", close_code=1000) if mode == "close" else rejection])
    member = (
        _FailingSendUpstreamWebSocket([])
        if mode == "send"
        else _SequencedUpstreamWebSocket([], deferred_message_batches=batches)
    )
    fallback = _SequencedUpstreamWebSocket([], deferred_message_batches=[_completed_first_turn_upstream_batch("r2")])
    selected = []

    async def connect(self, account, *args, **kwargs):
        selected.append(account.id)
        return member if len(selected) == 1 else fallback

    async def allow(*args, **kwargs):
        return None

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", connect)
    headers = {"originator": "codex_cli_rs", "session_id": "session-member-ws", "thread-id": "thread-member-ws"}
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(prepare)
        try:
            with client.websocket_connect(path, headers=headers) as downstream:
                if mode == "reused":
                    downstream.send_json(_create([_FIRST]))
                    assert _assert_ws_single_response_lifecycle_completed(*_receive_until_terminal(downstream)) == "r1"
                downstream.send_json(_create([_FIRST]))
                events, disconnect = _receive_until_terminal(downstream)
                if mode in {"close", "send"}:
                    assert selected == [MEMBER_ID]
                    assert not fallback.sent_text
                    assert disconnect or events[-1]["type"] in {"error", "response.failed"}
                else:
                    assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == "r2"
                    assert selected == [MEMBER_ID, CHATGPT_ID]
                    assert len(fallback.sent_text) == 1
        finally:
            clear_member_catalogs()
            get_routing_availability_cache().reset()


_MEMBER_TERMINALS = {
    "key_limit": (429, "rate_limit_exceeded", "API key cost_usd weekly limit exceeded."),
    "auth": (401, "invalid_api_key", "Invalid API key"),
    "forbidden": (403, "forbidden", "Forbidden"),
    "no_accounts": (503, "no_accounts", "No available accounts"),
    "overloaded": (503, "proxy_overloaded", "busy"),
    "rate_limited": (429, "rate_limit_exceeded", "Rate limit reached"),
    "model": (503, "no_plan_support_for_model", "x"),
    "unknown": (500, "server_error", "boom"),
}


@pytest.mark.parametrize("path", [_PATH, "/v1/responses"])
@pytest.mark.parametrize("mode", [*_MEMBER_TERMINALS, "visible", "failed_usage", "failed_output"])
def test_keyed_direct_member_failover_moves_only_fail_over_refusals(app_instance, monkeypatch, path, mode):
    import asyncio

    from sqlalchemy import select

    import app.modules.proxy.codex_lb_errors as codex_lb_errors_module
    from app.core.config.settings_cache import get_settings_cache
    from app.core.openai.member_catalog import clear_member_catalogs, store_member_catalog
    from app.db.models import ApiKeyUsageReservation, DashboardSettings
    from app.modules.api_keys.repository import ApiKeysRepository
    from app.modules.api_keys.service import ApiKeyCreateData, ApiKeysService, LimitRuleInput
    from tests.integration.test_codex_lb_member_paths import CHATGPT_ID, MEMBER_ID, MODEL, _member_row
    from tests.integration.test_codex_lb_member_paths import _seed as seed_pool
    from tests.integration.test_proxy_websocket_responses import _ws_event

    status, code, message = _MEMBER_TERMINALS.get(mode, _MEMBER_TERMINALS["key_limit"])
    # MemberFailure.fails_over: the four hold codes and model-unavailable (no hold) move, like forced HTTP.
    failover = mode in {"key_limit", "auth", "forbidden", "no_accounts", "model"}
    held = failover and mode != "model"
    created_key: list[str] = []

    async def prepare():
        await seed_pool("http://127.0.0.1:9", with_chatgpt=True)
        store_member_catalog(MEMBER_ID, {MODEL})
        async with SessionLocal() as session:
            settings_row = await session.get(DashboardSettings, 1)
            assert settings_row is not None
            settings_row.api_key_auth_enabled = True
            await session.commit()
            created = await ApiKeysService(ApiKeysRepository(session)).create_key(
                ApiKeyCreateData(
                    name="member-ws-keyed",
                    allowed_models=None,
                    limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)],
                )
            )
        created_key.append(created.key)
        await get_settings_cache().invalidate()

    refusal = _ws_event({"type": "error", "status": status, "error": {"code": code, "message": message}})
    batch = [refusal]
    if mode in {"failed_usage", "failed_output"}:
        # A first terminal refusal (no_accounts) that itself proves the model ran.
        failed: dict[str, object] = {"id": "r_member_ran", "status": "failed", "error": {"code": "no_accounts"}}
        if mode == "failed_usage":
            failed["usage"] = {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}
        else:
            failed["output"] = [{"type": "message", "role": "assistant", "content": []}]
        batch = [_ws_event({"type": "response.failed", "response": failed})]
    if mode == "visible":
        batch = [
            _ws_event({"type": "response.created", "response": {"id": "r_member", "status": "in_progress"}}),
            _ws_event({"type": "response.output_text.delta", "delta": "x", "output_index": 0, "content_index": 0}),
            refusal,
        ]
    member = _SequencedUpstreamWebSocket([], deferred_message_batches=[batch])
    fallback = _SequencedUpstreamWebSocket([], deferred_message_batches=[_completed_first_turn_upstream_batch("r2")])
    selected: list[str] = []

    async def connect(self, account, *args, **kwargs):
        selected.append(account.id)
        return member if len(selected) == 1 else fallback

    async def allow(*args, **kwargs):
        return None

    reservations_at_hold: list[list[str]] = []
    hold_written = asyncio.Event()
    original_apply = codex_lb_errors_module.apply_member_hold

    async def observed_apply(account_id, **kwargs):
        async with SessionLocal() as session:
            rows = (await session.execute(select(ApiKeyUsageReservation))).scalars().all()
            reservations_at_hold.append([row.status for row in rows])
        try:
            return await original_apply(account_id, **kwargs)
        finally:
            hold_written.set()

    async def reservation_states():
        if held:
            await asyncio.wait_for(hold_written.wait(), timeout=5)
        for _ in range(100):  # settlement finishes after the terminal reaches the client
            async with SessionLocal() as session:
                states = [row.status for row in (await session.execute(select(ApiKeyUsageReservation))).scalars()]
            if "reserved" not in states:
                break
            await asyncio.sleep(0.05)
        return states

    monkeypatch.setattr(codex_lb_errors_module, "apply_member_hold", observed_apply)
    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", connect)
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(prepare)
        headers = {
            "Authorization": f"Bearer {created_key[0]}",
            "originator": "codex_cli_rs",
            "session_id": "session-member-ws-keyed",
            "thread-id": "thread-member-ws-keyed",
        }
        try:
            with client.websocket_connect(path, headers=headers) as downstream:
                downstream.send_json(_create([_FIRST]))
                events, disconnect = _receive_until_terminal(downstream)
                if failover:
                    assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == "r2"
                    assert selected == [MEMBER_ID, CHATGPT_ID]
                    assert len(member.sent_text) == len(fallback.sent_text) == 1
                elif mode in {"overloaded", "rate_limited"}:
                    # Base (f91059b97) handling, unchanged for codes the member contract leaves to it:
                    # the replay re-selects the hard Codex session's owner, /v1 moves.
                    assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == "r2"
                    assert selected == [MEMBER_ID, MEMBER_ID if path == _PATH else CHATGPT_ID]
                else:
                    assert selected == [MEMBER_ID]
                    assert not fallback.sent_text
                    assert disconnect or events[-1]["type"] in {"error", "response.failed"}
            states = client.portal.call(reservation_states)
            assert len(states) == 1 and states[0] != "reserved"  # settled exactly once
            if held:
                # The member's hold was written once, after the single settlement.
                assert reservations_at_hold == [states]
                assert client.portal.call(_member_row).member_hold_reason is not None
            elif failover:
                assert reservations_at_hold == []  # model-unavailable: no penalty
                assert client.portal.call(_member_row).member_hold_reason is None
        finally:
            clear_member_catalogs()
            get_routing_availability_cache().reset()


@pytest.mark.parametrize("path", [_PATH, "/v1/responses"])
def test_direct_member_client_delta_refusal_never_moves(app_instance, monkeypatch, path):
    """A client-supplied ``previous_response_id`` on a member never leaves it, whatever the member answers."""
    from app.core.openai.member_catalog import clear_member_catalogs, store_member_catalog
    from tests.integration.test_codex_lb_member_paths import MEMBER_ID, MODEL
    from tests.integration.test_codex_lb_member_paths import _seed as seed_pool
    from tests.integration.test_proxy_websocket_responses import _ws_event

    async def prepare():
        await seed_pool("http://127.0.0.1:9", with_chatgpt=True)
        store_member_catalog(MEMBER_ID, {MODEL})

    status, code, message = _MEMBER_TERMINALS["key_limit"]
    refusal = _ws_event({"type": "error", "status": status, "error": {"code": code, "message": message}})
    member = _SequencedUpstreamWebSocket(
        [], deferred_message_batches=[_completed_first_turn_upstream_batch("r1"), [refusal]]
    )
    fallback = _SequencedUpstreamWebSocket([], deferred_message_batches=[_completed_first_turn_upstream_batch("r2")])
    selected: list[str] = []

    async def connect(self, account, *args, **kwargs):
        selected.append(account.id)
        return member if len(selected) == 1 else fallback

    async def allow(*args, **kwargs):
        return None

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", connect)
    headers = {"originator": "codex_cli_rs", "session_id": "session-member-delta", "thread-id": "thread-member-delta"}
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(prepare)
        try:
            with client.websocket_connect(path, headers=headers) as downstream:
                downstream.send_json(_create([_FIRST]))
                assert _assert_ws_single_response_lifecycle_completed(*_receive_until_terminal(downstream)) == "r1"
                downstream.send_json(_create([{"role": "user", "content": "next"}], parent="r1"))
                events, disconnect = _receive_until_terminal(downstream)
                assert disconnect or events[-1]["type"] in {"error", "response.failed"}
                assert not fallback.sent_text
                assert set(selected) == {MEMBER_ID}
        finally:
            clear_member_catalogs()
            get_routing_availability_cache().reset()
