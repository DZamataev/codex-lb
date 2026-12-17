"""codex-lb upstream members on the wire: origin, credentials, redirects, quota frames, error shapes."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import app.core.clients.proxy as proxy_module
import app.core.clients.proxy_websocket as proxy_websocket_module
import app.modules.proxy.codex_lb_errors as codex_lb_errors_module
from app.core.clients.http import lease_http_session
from app.core.clients.proxy import ProxyResponseError, compact_responses, stream_responses
from app.core.clients.proxy_websocket import connect_responses_websocket
from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest
from app.modules.accounts.codex_lb_member import MemberHoldReason
from app.modules.proxy.codex_lb_errors import (
    MEMBER_AUTH_REJECTED_CODE,
    MEMBER_FORBIDDEN_CODE,
    MEMBER_KEY_LIMIT_CODE,
    MEMBER_MODEL_UNAVAILABLE_CODE,
    MEMBER_NO_ACCOUNTS_CODE,
    MEMBER_REDIRECT_REFUSED_CODE,
    classify_member_failure,
    inspect_member_websocket_frame,
    member_failure_for_code,
    member_failure_of,
    member_health_code,
    member_health_error,
    normalize_member_proxy_error,
    record_member_failure,
)

pytestmark = pytest.mark.unit

MEMBER_KEY = "sk-clb-secret-member-key"
_COMPLETED = {"type": "response.completed", "response": {"id": "resp_member", "status": "completed"}}
_ECHO_KEY_FAILED = {
    "type": "response.failed",
    "response": {
        "id": "resp_echo",
        "status": "failed",
        "error": {"code": "server_error", "message": f"inner refresh failed for {MEMBER_KEY}"},
        "metadata": {"detail": MEMBER_KEY},
    },
}
_RATE_LIMITS = {
    "type": "codex.rate_limits",
    "rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 300, "reset_at": 1}},
}


@dataclass
class _Seen:
    requests: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)
    mode: str = "ok"
    # Verbatim frames: ``(sse event label, JSON text)``; WS sends the text, SSE frames it under the label.
    raw_frames: list[tuple[str, str]] = field(default_factory=list)
    binary_frame: bytes | None = None


def _sse(*events: dict[str, Any], pretty: bool = False) -> bytes:
    def data(event: dict[str, Any]) -> str:
        # Pretty-printed: one ``data:`` line per JSON line, assembled by the SSE reader.
        lines = json.dumps(event, indent=2).splitlines() if pretty else [json.dumps(event)]
        return "".join(f"data: {line}\n" for line in lines)

    return b"".join(f"event: {event['type']}\n{data(event)}\n".encode() for event in events)


@pytest.fixture
async def servers(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[_Seen, _Seen, str, str]]:
    """A fake member origin and a redirect target that must never be reached."""
    member, target = _Seen(), _Seen()

    async def redirect_target(request: web.Request) -> web.StreamResponse:
        target.requests.append((request.method, request.path, dict(request.headers)))
        return web.Response(status=200, text="followed")

    target_app = web.Application()
    target_app.router.add_route("*", "/{tail:.*}", redirect_target)
    target_server = TestServer(target_app, host="127.0.0.1")
    await target_server.start_server()

    async def responses(request: web.Request) -> web.StreamResponse:
        member.requests.append((request.method, request.path, dict(request.headers)))
        if member.mode == "redirect":
            raise web.HTTPFound(str(target_server.make_url("/stolen")))
        if member.mode == "401":
            return web.json_response(
                {"error": {"code": "invalid_api_key", "message": f"bad key {MEMBER_KEY}"}}, status=401
            )
        if member.mode == "echo_key_500":
            return web.json_response(
                {"error": {"code": f"server_error_{MEMBER_KEY}", "message": f"boom {MEMBER_KEY}"}}, status=500
            )
        if member.mode == "ws_handshake_escaped_key_500":
            body = (
                '{"error":{"code":"err_'
                + _ESCAPED_KEY
                + '","type":"type_'
                + _ESCAPED_KEY
                + '","message":"msg_'
                + _ESCAPED_KEY
                + '"}}'
            )
            return web.Response(status=500, text=body, content_type="application/json")
        if member.mode == "key_limit_retry_after":
            return web.json_response(
                {"error": {"code": "rate_limit_exceeded", "message": "API key credits daily limit exceeded"}},
                status=429,
                headers={"Retry-After": "900"},
            )
        events = [_RATE_LIMITS, _COMPLETED] if member.mode != "echo_key" else [_ECHO_KEY_FAILED]
        if member.mode == "frames_only":
            events = []
        if member.mode == "pretty":
            events = [_RATE_LIMITS, _COMPLETED]
        if request.headers.get("Upgrade", "").lower() == "websocket":
            websocket = web.WebSocketResponse()
            await websocket.prepare(request)
            await websocket.receive()
            if member.binary_frame is not None:
                await websocket.send_bytes(member.binary_frame)
            for _label, raw_text in member.raw_frames:
                await websocket.send_str(raw_text)
            for event in events:
                await websocket.send_str(json.dumps(event, indent=2 if member.mode == "pretty" else None))
            await websocket.close()
            return websocket
        if request.path.endswith("/responses") and request.method == "POST":
            await request.read()
            response = web.StreamResponse(
                headers={"Content-Type": "text/event-stream", "x-codex-primary-used-percent": "99"}
            )
            await response.prepare(request)
            for label, raw_text in member.raw_frames:
                await response.write(f"event: {label}\ndata: {raw_text}\n\n".encode())
            await response.write(_sse(*events, pretty=member.mode == "pretty"))
            await response.write_eof()
            return response
        return web.Response(status=404)

    member_app = web.Application()
    member_app.router.add_route("*", "/backend-api/codex/responses", responses)
    member_server = TestServer(member_app, host="127.0.0.1")
    await member_server.start_server()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), trust_env=False) as session:

        def local_lease(existing: aiohttp.ClientSession | None = None) -> AbstractAsyncContextManager[Any]:
            return lease_http_session(existing or session)

        def native_forbidden() -> None:
            raise AssertionError("member traffic must never use native egress")

        monkeypatch.setattr(proxy_module, "lease_http_session", local_lease)
        monkeypatch.setattr(proxy_module, "discover_native_egress_client", native_forbidden)
        monkeypatch.setattr(proxy_websocket_module, "discover_native_egress_client", native_forbidden)
        try:
            yield member, target, str(member_server.make_url("/backend-api")), str(target_server.make_url("/"))
        finally:
            await member_server.close()
            await target_server.close()


def _request() -> ResponsesRequest:
    return ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": "hello", "stream": True, "store": False}
    )


async def _collect(base_url: str, *, transport: str = "http", **kwargs: Any) -> list[str]:
    blocks: list[str] = []
    async with asyncio.timeout(10):
        async for block in stream_responses(
            _request(),
            {"chatgpt-account-id": "client-spoofed", "originator": "codex_cli_rs"},
            MEMBER_KEY,
            None,
            base_url=base_url,
            raise_for_status=True,
            upstream_stream_transport_override=transport,
            codex_lb_member=True,
            **kwargs,
        ):
            blocks.append(block)
    return blocks


def _assert_member_credentials(headers: dict[str, str]) -> None:
    assert headers["Authorization"] == f"Bearer {MEMBER_KEY}"
    assert "chatgpt-account-id" not in {name.lower() for name in headers}


@pytest.mark.asyncio
async def test_member_http_stream_goes_to_member_origin_and_drops_member_quota(servers, monkeypatch) -> None:
    member, _target, base_url, _ = servers
    published: list[object] = []
    monkeypatch.setattr(proxy_module, "publish_live_usage", lambda *args, **kwargs: published.append(args))

    blocks = await _collect(base_url)

    assert [(method, path) for method, path, _ in member.requests] == [("POST", "/backend-api/codex/responses")]
    _assert_member_credentials(member.requests[0][2])
    assert not any("codex.rate_limits" in block for block in blocks)
    assert any("response.completed" in block for block in blocks)
    assert published == []


@pytest.mark.asyncio
async def test_member_websocket_stream_transport_goes_to_member_origin(servers) -> None:
    member, _target, base_url, _ = servers

    blocks = await _collect(base_url, transport="websocket")

    assert member.requests[0][0] == "GET"
    assert member.requests[0][1] == "/backend-api/codex/responses"
    _assert_member_credentials(member.requests[0][2])
    assert any("response.completed" in block for block in blocks)


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.asyncio
async def test_member_redirect_is_refused_and_never_followed(servers, caplog, transport) -> None:
    member, target, base_url, _ = servers
    member.mode = "redirect"
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProxyResponseError) as excinfo:
        await _collect(base_url, transport=transport)

    assert target.requests == []
    assert excinfo.value.status_code == 502
    assert excinfo.value.payload["error"]["code"] == MEMBER_REDIRECT_REFUSED_CODE
    assert MEMBER_KEY not in json.dumps(excinfo.value.payload)
    assert MEMBER_KEY not in caplog.text


@pytest.mark.asyncio
async def test_member_401_is_normalized_with_raw_code_and_redacted_key(servers, caplog) -> None:
    member, _target, base_url, _ = servers
    member.mode = "401"
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProxyResponseError) as excinfo:
        await _collect(base_url)

    exc = excinfo.value
    assert exc.status_code == 502  # never the 401 a forced-refresh branch acts on
    assert exc.payload["error"]["code"] == MEMBER_AUTH_REJECTED_CODE
    assert exc.upstream_status_code == 401
    assert exc.upstream_error_code == "invalid_api_key"
    assert MEMBER_KEY not in json.dumps(exc.payload)
    assert MEMBER_KEY not in str(exc)
    assert MEMBER_KEY not in caplog.text


@pytest.mark.asyncio
async def test_member_compact_goes_to_member_origin_without_redirects(servers) -> None:
    member, target, base_url, _ = servers
    payload = ResponsesCompactRequest.model_validate({"model": "gpt-5.4", "instructions": "hi", "input": "x"})

    member.mode = "redirect"
    with pytest.raises(ProxyResponseError) as excinfo:
        await compact_responses(
            payload, {}, MEMBER_KEY, None, base_url=base_url, codex_lb_member=True, allow_direct_egress=True
        )
    assert target.requests == []
    assert excinfo.value.payload["error"]["code"] == MEMBER_REDIRECT_REFUSED_CODE
    assert member.requests[0][1] == "/backend-api/codex/responses"
    _assert_member_credentials(member.requests[0][2])


@pytest.mark.asyncio
async def test_member_websocket_connect_uses_member_origin_and_refuses_redirect(servers) -> None:
    member, target, base_url, _ = servers

    upstream = await connect_responses_websocket(
        {"chatgpt-account-id": "spoofed"},
        MEMBER_KEY,
        None,
        base_url=base_url,
        codex_lb_member=True,
        allow_direct_egress=True,
    )
    await upstream.close()
    assert member.requests[0][1] == "/backend-api/codex/responses"
    _assert_member_credentials(member.requests[0][2])

    member.mode = "redirect"
    with pytest.raises(ProxyResponseError) as excinfo:
        await connect_responses_websocket(
            {}, MEMBER_KEY, None, base_url=base_url, codex_lb_member=True, allow_direct_egress=True
        )
    assert target.requests == []
    assert excinfo.value.payload["error"]["code"] == MEMBER_REDIRECT_REFUSED_CODE
    assert excinfo.value.failure_detail != proxy_websocket_module.UPSTREAM_WEBSOCKET_TRANSPORT_FAILURE_DETAIL


@pytest.mark.asyncio
async def test_member_transport_fails_closed_without_origin() -> None:
    with pytest.raises(ValueError):
        await connect_responses_websocket({}, MEMBER_KEY, None, base_url=None, codex_lb_member=True)


# --- one test per normalization row (plan R3.3 + operator answers) ---------------------------


@pytest.mark.parametrize(
    ("status", "code", "message", "expected", "hold"),
    [
        (401, "invalid_api_key", "bad key", MEMBER_AUTH_REJECTED_CODE, MemberHoldReason.AUTH),
        (None, "invalid_api_key", "bad key", MEMBER_AUTH_REJECTED_CODE, MemberHoldReason.AUTH),
        (403, None, "forbidden", MEMBER_FORBIDDEN_CODE, MemberHoldReason.AUTH),
        (503, "no_accounts", "none", MEMBER_NO_ACCOUNTS_CODE, MemberHoldReason.NO_CAPACITY),
        (None, "no_accounts", "none", MEMBER_NO_ACCOUNTS_CODE, MemberHoldReason.NO_CAPACITY),
        (
            429,
            "rate_limit_exceeded",
            "API key credits daily limit exceeded",
            MEMBER_KEY_LIMIT_CODE,
            MemberHoldReason.KEY_LIMIT,
        ),
        (503, "no_plan_support_for_model", "x", MEMBER_MODEL_UNAVAILABLE_CODE, None),
        (503, "quota_exhausted", "x", MEMBER_MODEL_UNAVAILABLE_CODE, None),
        (503, "proxy_overloaded", "x", "server_is_overloaded", None),
        (502, "previous_response_owner_unavailable", "x", "previous_response_owner_unavailable", None),
        (
            502,
            "upstream_unavailable",
            "Previous response owner account is unavailable; retry later.",
            "previous_response_owner_unavailable",
            None,
        ),
        (429, "usage_limit_reached", "x", "usage_limit_reached", None),
        (502, "server_error", "x", "server_error", None),
        (None, "token_revoked", "x", "upstream_error", None),
        (None, "account_deactivated", "x", "upstream_error", None),
        (302, None, None, MEMBER_REDIRECT_REFUSED_CODE, None),
    ],
)
def test_member_failure_classification(status, code, message, expected, hold) -> None:
    failure = classify_member_failure(code=code, status=status, message=message)

    assert failure.code == expected
    assert failure.raw_code == code
    assert failure.hold_reason is hold
    if hold is MemberHoldReason.KEY_LIMIT:
        assert failure.hold_until is None  # no reset from the member: the hold write uses a short fallback
    assert failure.fails_over is (
        expected
        in {
            MEMBER_AUTH_REJECTED_CODE,
            MEMBER_FORBIDDEN_CODE,
            MEMBER_NO_ACCOUNTS_CODE,
            MEMBER_KEY_LIMIT_CODE,
            MEMBER_MODEL_UNAVAILABLE_CODE,
            MEMBER_REDIRECT_REFUSED_CODE,
        }
    )


@pytest.fixture
def written_holds(monkeypatch) -> list[dict[str, Any]]:
    written: list[dict[str, Any]] = []

    async def fake_apply(account_id: str, **kwargs: Any) -> None:
        written.append({"account_id": account_id, **kwargs})

    monkeypatch.setattr(codex_lb_errors_module, "apply_member_hold", fake_apply)
    return written


def _member_account(account_id: str = "m") -> Any:
    return cast(
        Any,
        SimpleNamespace(id=account_id, kind="codex_lb", upstream_key_generation=3, member_hold_version=7),
    )


def _key_limit_error(message: str, **extra: Any) -> ProxyResponseError:
    return ProxyResponseError(
        429,
        {"error": {"code": "rate_limit_exceeded", "message": message, "type": "rate_limit_error", **extra}},
    )


def _health_record(exc: ProxyResponseError, account: Any) -> Any:
    """What a member branch hands the health path: the normalized envelope plus the attempt's own deadline."""
    return member_health_error({"message": exc.payload["error"]["message"]}, member_failure_of(exc), account)


async def _hold_from(exc: ProxyResponseError, account: Any, now: float) -> None:
    record = _health_record(exc, account)
    await record_member_failure(account, member_failure_for_code(MEMBER_KEY_LIMIT_CODE, record, None), now=now)


@pytest.mark.asyncio
async def test_key_limit_structured_reset_stays_internal_and_holds_to_it(written_holds) -> None:
    exc = normalize_member_proxy_error(
        _key_limit_error("API key credits weekly limit exceeded", resets_at=1_000_500), MEMBER_KEY
    )
    assert exc.status_code == 502
    assert exc.payload["error"]["code"] == MEMBER_KEY_LIMIT_CODE
    assert "resets_at" not in exc.payload["error"]  # never in the client envelope
    assert exc.retry_after_header is None

    await _hold_from(exc, _member_account(), now=1_000_000)
    assert [(w["until"], w["generation"], w["hold_version"]) for w in written_holds] == [(1_000_500, 3, 7)]


@pytest.mark.asyncio
async def test_key_limit_reset_parsed_from_this_forks_message(written_holds) -> None:
    message = "API key credits daily limit exceeded. Usage resets at 2026-12-16T00:00:00.250000Z."
    exc = normalize_member_proxy_error(_key_limit_error(message), MEMBER_KEY)

    await _hold_from(exc, _member_account(), now=1_797_300_000)
    assert written_holds[0]["until"] == 1_797_379_200  # 2026-12-16T00:00:00Z


@pytest.mark.asyncio
async def test_key_limit_retry_after_is_absolute_at_receipt(written_holds) -> None:
    error = ProxyResponseError(
        429,
        {"error": {"code": "rate_limit_exceeded", "message": "API key credits daily limit exceeded"}},
        retry_after_seconds=900,
    )
    exc = normalize_member_proxy_error(error, MEMBER_KEY, received_at=1000)

    # The hold is written later (after settlement); the deadline was fixed at receipt.
    await _hold_from(exc, _member_account(), now=1300)
    assert written_holds[0]["until"] == 1900


@pytest.mark.asyncio
async def test_key_limit_deadlines_belong_to_their_own_attempt(written_holds) -> None:
    first = normalize_member_proxy_error(
        _key_limit_error("API key credits daily limit exceeded", resets_at=5000), MEMBER_KEY
    )
    second = normalize_member_proxy_error(
        _key_limit_error("API key credits daily limit exceeded", resets_at=9000), MEMBER_KEY
    )
    old_key, new_key = (
        _member_account(),
        cast(Any, SimpleNamespace(**{**vars(_member_account()), "upstream_key_generation": 4})),
    )
    first_record = _health_record(first, old_key)
    second_record = _health_record(second, new_key)

    # Settled in the opposite order; neither consumes the other's deadline.
    await record_member_failure(new_key, member_failure_for_code(MEMBER_KEY_LIMIT_CODE, second_record, None), now=1000)
    await record_member_failure(old_key, member_failure_for_code(MEMBER_KEY_LIMIT_CODE, first_record, None), now=1000)
    # After a key rotation, the old generation's deadline never applies to the new key.
    await record_member_failure(new_key, member_failure_for_code(MEMBER_KEY_LIMIT_CODE, first_record, None), now=1000)
    assert [(w["until"], w["generation"]) for w in written_holds] == [(9000, 4), (5000, 3)]


@pytest.mark.asyncio
async def test_key_rotation_discards_a_failure_even_without_a_deadline(written_holds) -> None:
    old_key = _member_account()
    error = normalize_member_proxy_error(_key_limit_error("API key credits daily limit exceeded"), MEMBER_KEY)
    failure = member_failure_for_code(MEMBER_KEY_LIMIT_CODE, _health_record(error, old_key), None)
    new_key = _member_account()
    new_key.upstream_key_generation += 1
    await record_member_failure(new_key, failure, now=1000)
    assert written_holds == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resets_at", [999, float("inf"), float("nan"), 1e309, "5000", True, 10**20, 10**400, -(10**400)]
)
async def test_key_limit_deadline_out_of_range_falls_back(written_holds, resets_at) -> None:
    exc = normalize_member_proxy_error(
        _key_limit_error("API key credits daily limit exceeded", resets_at=resets_at), MEMBER_KEY
    )
    await _hold_from(exc, _member_account(), now=1000)
    assert written_holds[0]["until"] == 1060


def test_non_finite_or_huge_int_reset_in_a_frame_never_raises_and_falls_through() -> None:
    for raw_reset in ("1e309", str(10**400)):
        frame = (
            '{"type":"error","status":429,"error":{"code":"rate_limit_exceeded",'
            '"message":"API key credits daily limit exceeded. Usage resets at 2026-12-16T00:00:00Z.",'
            f'"resets_at":{raw_reset}}}}}'
        )
        inspected = inspect_member_websocket_frame(frame)
        assert inspected.failure is not None and inspected.failure.code == MEMBER_KEY_LIMIT_CODE
        assert inspected.failure.hold_until == 1_797_379_200  # fell through to message reset

    frame_no_fallback = (
        '{"type":"error","status":429,"error":{"code":"rate_limit_exceeded",'
        f'"message":"API key credits daily limit exceeded","resets_at":{10**400}}}}}'
    )
    inspected = inspect_member_websocket_frame(frame_no_fallback)
    assert inspected.failure is not None and inspected.failure.code == MEMBER_KEY_LIMIT_CODE
    assert inspected.failure.hold_until is None


@pytest.mark.parametrize(
    ("raw", "health"), [("token_revoked", "upstream_error"), ("proxy_overloaded", "server_is_overloaded")]
)
def test_member_pool_verdicts_never_reach_the_permanent_failure_path(raw, health) -> None:
    assert member_health_code(raw) == health


def test_status_less_no_accounts_websocket_frame_is_normalized() -> None:
    frame = json.dumps(
        {"type": "response.failed", "response": {"id": "r", "error": {"code": "no_accounts", "message": "No accounts"}}}
    )
    inspected = inspect_member_websocket_frame(frame)
    assert inspected.failure is not None and inspected.failure.raw_code == "no_accounts"
    assert inspected.text is not None
    assert json.loads(inspected.text)["response"]["error"]["code"] == MEMBER_NO_ACCOUNTS_CODE

    error_frame = json.dumps({"type": "error", "status": 401, "error": {"code": "invalid_api_key", "message": "x"}})
    inspected = inspect_member_websocket_frame(error_frame)
    assert inspected.failure is not None and inspected.failure.raw_code == "invalid_api_key"
    assert inspected.text is not None and json.loads(inspected.text)["error"]["code"] == MEMBER_AUTH_REJECTED_CODE


def test_codeless_401_error_frame_is_normalized_without_raw_code() -> None:
    inspected = inspect_member_websocket_frame(json.dumps({"type": "error", "status": 401, "error": {"message": "no"}}))
    assert inspected.failure is not None
    assert inspected.failure.code == MEMBER_AUTH_REJECTED_CODE
    assert inspected.failure.raw_code is None
    assert inspected.text is not None and json.loads(inspected.text)["error"]["code"] == MEMBER_AUTH_REJECTED_CODE


@pytest.mark.parametrize(
    "encode",
    [
        lambda payload: json.dumps(payload),
        lambda payload: json.dumps(payload, indent=2),  # pretty-printed, multi-line
        lambda payload: json.dumps(payload).replace("codex.rate_limits", "codex\\u002erate_limits"),  # escaped
    ],
)
def test_member_rate_limit_frames_never_pass_raw(encode) -> None:
    default_family = inspect_member_websocket_frame(encode(_RATE_LIMITS | {"plan_type": "pro", "credits": {"x": 1}}))
    assert default_family.rate_limits
    assert default_family.text is not None
    assert json.loads(default_family.text) == {"type": "codex.rate_limits", "rate_limits": {}}

    other_family = inspect_member_websocket_frame(encode(_RATE_LIMITS | {"limit_id": "gpt-5-codex-spark"}))
    assert other_family.rate_limits and other_family.text is None

    untouched = json.dumps(_COMPLETED)
    assert inspect_member_websocket_frame(untouched).text == untouched


@pytest.fixture
def archived(monkeypatch) -> list[str]:
    captured: list[str] = []

    def capture(**kwargs: Any) -> None:
        # The peer-authored part; request headers are redacted by the archive itself.
        if kwargs.get("direction") == "server_to_codex":
            captured.append(json.dumps({"text": kwargs.get("text"), "payload": kwargs.get("payload")}, default=str))

    monkeypatch.setattr(proxy_module, "archive_text", capture)
    monkeypatch.setattr(proxy_module, "archive_json", capture)
    monkeypatch.setattr(proxy_websocket_module, "archive_text", capture)
    return captured


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.asyncio
async def test_member_echoed_key_never_reaches_output_archive_or_logs(servers, archived, caplog, transport) -> None:
    member, _target, base_url, _ = servers
    member.mode = "echo_key"
    caplog.set_level(logging.DEBUG)

    blocks = await _collect(base_url, transport=transport)

    assert any("response.failed" in block for block in blocks)
    assert MEMBER_KEY not in "".join(blocks)
    assert archived and all(MEMBER_KEY not in entry for entry in archived)
    assert MEMBER_KEY not in caplog.text


@pytest.mark.asyncio
async def test_member_echoed_key_in_http_error_body_is_redacted_before_archive(servers, archived, caplog) -> None:
    member, _target, base_url, _ = servers
    member.mode = "echo_key_500"
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProxyResponseError) as excinfo:
        await _collect(base_url)
    with pytest.raises(ProxyResponseError) as compact_excinfo:
        await compact_responses(
            ResponsesCompactRequest.model_validate({"model": "gpt-5.4", "instructions": "hi", "input": "x"}),
            {},
            MEMBER_KEY,
            None,
            base_url=base_url,
            codex_lb_member=True,
            allow_direct_egress=True,
        )

    for exc in (excinfo.value, compact_excinfo.value):
        assert MEMBER_KEY not in json.dumps(exc.payload)
        assert MEMBER_KEY not in (exc.upstream_error_code or "")
        assert MEMBER_KEY not in (exc.failure_detail or "")
    assert archived and all(MEMBER_KEY not in entry for entry in archived)
    assert MEMBER_KEY not in caplog.text


@pytest.mark.asyncio
async def test_member_echoed_key_on_direct_websocket_is_redacted_before_archive(servers, archived) -> None:
    member, _target, base_url, _ = servers
    member.mode = "echo_key"
    upstream = await connect_responses_websocket(
        {}, MEMBER_KEY, None, base_url=base_url, codex_lb_member=True, allow_direct_egress=True
    )
    try:
        await upstream.send_text(json.dumps({"type": "response.create"}))
        message = await upstream.receive()
        archive_received = getattr(upstream, "archive_received", None)
        if archive_received is not None:
            archive_received(message)
    finally:
        await upstream.close()

    assert message.text is not None and "inner refresh failed" in message.text
    assert MEMBER_KEY not in message.text
    assert archived and all(MEMBER_KEY not in entry for entry in archived)


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.asyncio
async def test_pretty_printed_member_rate_limit_frames_are_dropped(servers, transport) -> None:
    member, _target, base_url, _ = servers
    member.mode = "pretty"

    blocks = await _collect(base_url, transport=transport)

    assert any("response.completed" in block for block in blocks)
    assert not any("rate_limits" in block for block in blocks)


@pytest.mark.asyncio
async def test_member_probe_401_places_the_hold_before_returning(servers, written_holds) -> None:
    from app.modules.accounts.codex_lb_member import ACCOUNT_KIND_CODEX_LB
    from app.modules.accounts.probe_sender import send_completion_probe

    member, _target, base_url, _ = servers
    member.mode = "401"
    account = cast(
        Any,
        SimpleNamespace(
            id="codex_lb_probe",
            kind=ACCOUNT_KIND_CODEX_LB,
            upstream_base_url=base_url.removesuffix("/backend-api"),
            chatgpt_account_id=None,
            codex_installation_id=None,
            member_hold_reason=None,
            member_hold_until=None,
            member_hold_level=0,
            member_hold_version=4,
            upstream_key_generation=2,
        ),
    )

    result = await send_completion_probe(account, access_token=MEMBER_KEY, model="gpt-5.4", encryptor=cast(Any, None))

    assert result.outcome == "failed"
    assert result.error_code == MEMBER_AUTH_REJECTED_CODE
    assert MEMBER_KEY not in (result.error_message or "")
    assert [(w["account_id"], w["reason"], w["generation"], w["hold_version"]) for w in written_holds] == [
        ("codex_lb_probe", MemberHoldReason.AUTH, 2, 4)
    ]
    _assert_member_credentials(member.requests[0][2])


# A key hidden behind JSON escapes: ``\u0073`` decodes to "s", so the text never contains the key itself.
_ESCAPED_KEY = "\\u0073" + MEMBER_KEY[1:]
_ESCAPED_ECHO = (
    '{"type":"response.failed","response":{"id":"resp_escaped","status":"failed",'
    '"error":{"code":"server_error","message":"inner refresh failed for ' + _ESCAPED_KEY + '"}}}'
)


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.asyncio
async def test_member_escaped_key_echo_is_redacted_after_decoding(servers, archived, transport) -> None:
    member, _target, base_url, _ = servers
    member.raw_frames = [("response.failed", _ESCAPED_ECHO)]
    assert MEMBER_KEY not in _ESCAPED_ECHO and MEMBER_KEY in json.loads(_ESCAPED_ECHO)["response"]["error"]["message"]

    blocks = await _collect(base_url, transport=transport)

    for text in [*blocks, *archived]:
        assert MEMBER_KEY not in text
        assert _ESCAPED_KEY not in text
    assert any("inner refresh failed for [REDACTED]" in block for block in blocks)


@pytest.mark.asyncio
async def test_member_escaped_key_echo_on_direct_websocket_is_redacted(servers, archived) -> None:
    member, _target, base_url, _ = servers
    member.raw_frames = [("response.failed", _ESCAPED_ECHO)]
    upstream = await connect_responses_websocket(
        {}, MEMBER_KEY, None, base_url=base_url, codex_lb_member=True, allow_direct_egress=True
    )
    try:
        await upstream.send_text(json.dumps({"type": "response.create"}))
        message = await upstream.receive()
    finally:
        await upstream.close()

    assert message.text is not None
    decoded = json.loads(message.text)["response"]["error"]["message"]
    assert decoded == "inner refresh failed for [REDACTED]"


@pytest.mark.asyncio
async def test_member_binary_frame_is_rejected_not_relayed(servers, archived) -> None:
    member, _target, base_url, _ = servers
    member.binary_frame = b"\x00" + MEMBER_KEY.encode()
    upstream = await connect_responses_websocket(
        {}, MEMBER_KEY, None, base_url=base_url, codex_lb_member=True, allow_direct_egress=True
    )
    try:
        await upstream.send_text(json.dumps({"type": "response.create"}))
        message = await upstream.receive()
    finally:
        await upstream.close()

    assert message.kind == "error"
    assert message.data is None
    assert all(MEMBER_KEY not in entry for entry in archived)


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.asyncio
async def test_member_rate_limits_are_dropped_by_json_type_not_event_label(servers, transport) -> None:
    member, _target, base_url, _ = servers
    member.raw_frames = [("response.output_text.delta", json.dumps(_RATE_LIMITS))]

    blocks = await _collect(base_url, transport=transport)

    assert any("response.completed" in block for block in blocks)
    assert not any("rate_limits" in block for block in blocks)


@pytest.mark.asyncio
async def test_member_probe_status_only_error_frame_places_the_hold(servers, written_holds) -> None:
    from app.modules.accounts.codex_lb_member import ACCOUNT_KIND_CODEX_LB
    from app.modules.accounts.probe_sender import send_completion_probe

    member, _target, base_url, _ = servers
    member.mode = "frames_only"
    member.raw_frames = [("error", json.dumps({"type": "error", "status": 401, "error": {"message": "denied"}}))]
    account = cast(
        Any,
        SimpleNamespace(
            id="codex_lb_probe_frame",
            kind=ACCOUNT_KIND_CODEX_LB,
            upstream_base_url=base_url.removesuffix("/backend-api"),
            chatgpt_account_id=None,
            codex_installation_id=None,
            member_hold_reason=None,
            member_hold_until=None,
            member_hold_level=0,
            member_hold_version=1,
            upstream_key_generation=1,
        ),
    )

    result = await send_completion_probe(account, access_token=MEMBER_KEY, model="gpt-5.4", encryptor=cast(Any, None))

    assert result.outcome == "failed"
    assert result.error_code == MEMBER_AUTH_REJECTED_CODE
    assert [(w["account_id"], w["reason"]) for w in written_holds] == [("codex_lb_probe_frame", MemberHoldReason.AUTH)]


# --- R3 regression tests ---------------------------------------------------------------------


def test_normalize_member_proxy_error_redacts_peer_code_and_type_in_client_envelope() -> None:
    raw = ProxyResponseError(
        500,
        {
            "error": {
                "code": f"peer_code_{MEMBER_KEY}",
                "type": f"peer_type_{MEMBER_KEY}",
                "message": f"peer_msg_{MEMBER_KEY}",
            }
        },
        failure_detail=f"detail_{MEMBER_KEY}",
    )
    normalized = normalize_member_proxy_error(raw, MEMBER_KEY)

    assert MEMBER_KEY not in json.dumps(normalized.payload)
    assert normalized.payload["error"]["code"] == "peer_code_[REDACTED]"
    assert normalized.payload["error"]["type"] == "peer_type_[REDACTED]"
    assert normalized.payload["error"]["message"] == "peer_msg_[REDACTED]"
    assert normalized.upstream_error_code == "peer_code_[REDACTED]"
    assert normalized.failure_detail == "detail_[REDACTED]"


@pytest.mark.asyncio
async def test_member_websocket_handshake_error_redacts_escaped_code_type_and_message(servers) -> None:
    member, _target, base_url, _ = servers
    member.mode = "ws_handshake_escaped_key_500"

    with pytest.raises(ProxyResponseError) as excinfo:
        await connect_responses_websocket(
            {}, MEMBER_KEY, None, base_url=base_url, codex_lb_member=True, allow_direct_egress=True
        )

    exc = excinfo.value
    serialized = json.dumps(exc.payload)
    assert MEMBER_KEY not in serialized
    assert _ESCAPED_KEY not in serialized
    assert exc.payload["error"]["code"] == "err_[REDACTED]"
    assert exc.payload["error"]["type"] == "type_[REDACTED]"
    assert exc.payload["error"]["message"] == "msg_[REDACTED]"
    assert exc.upstream_error_code == "err_[REDACTED]"
    assert MEMBER_KEY not in (exc.failure_detail or "")


@pytest.mark.asyncio
async def test_member_compact_retry_after_becomes_absolute_key_limit_deadline(
    servers, written_holds, monkeypatch
) -> None:
    member, _target, base_url, _ = servers
    member.mode = "key_limit_retry_after"
    monkeypatch.setattr(proxy_module.time, "time", lambda: 1000.0)

    with pytest.raises(ProxyResponseError) as excinfo:
        await compact_responses(
            ResponsesCompactRequest.model_validate({"model": "gpt-5.4", "instructions": "hi", "input": "x"}),
            {},
            MEMBER_KEY,
            None,
            base_url=base_url,
            codex_lb_member=True,
            allow_direct_egress=True,
        )

    exc = excinfo.value
    failure = member_failure_of(exc)
    assert exc.payload["error"]["code"] == MEMBER_KEY_LIMIT_CODE
    assert exc.retry_after_header is None and exc.retry_after_seconds is None
    assert failure is not None and failure.hold_until == 1900

    await _hold_from(exc, _member_account(), now=1300)
    assert written_holds[0]["until"] == 1900


@pytest.mark.asyncio
async def test_member_websocket_handshake_retry_after_becomes_absolute_key_limit_deadline(
    servers, written_holds, monkeypatch
) -> None:
    member, _target, base_url, _ = servers
    member.mode = "key_limit_retry_after"
    monkeypatch.setattr(proxy_module.time, "time", lambda: 1000.0)

    with pytest.raises(ProxyResponseError) as excinfo:
        await connect_responses_websocket(
            {}, MEMBER_KEY, None, base_url=base_url, codex_lb_member=True, allow_direct_egress=True
        )

    exc = excinfo.value
    failure = member_failure_of(exc)
    assert exc.payload["error"]["code"] == MEMBER_KEY_LIMIT_CODE
    assert exc.retry_after_header is None and exc.retry_after_seconds is None
    assert failure is not None and failure.hold_until == 1900

    await _hold_from(exc, _member_account(), now=1300)
    assert written_holds[0]["until"] == 1900


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.asyncio
async def test_member_stream_429_key_limit_error_frame_preserves_raw_code_and_deadline(servers, transport) -> None:
    from app.modules.proxy._service.streaming.helpers import _member_stream

    member, _target, base_url, _ = servers
    member.mode = "frames_only"
    member.raw_frames = [
        (
            "error",
            json.dumps(
                {
                    "type": "error",
                    "status": 429,
                    "error": {
                        "code": "rate_limit_exceeded",
                        "message": "API key credits daily limit exceeded",
                        "resets_at": 1_797_379_200,
                    },
                }
            ),
        )
    ]

    settlement = SimpleNamespace(member_upstream_error_code=None, member_failure=None)
    raw_stream = stream_responses(
        _request(),
        {"originator": "codex_cli_rs"},
        MEMBER_KEY,
        None,
        base_url=base_url,
        raise_for_status=True,
        upstream_stream_transport_override=transport,
        codex_lb_member=True,
    )
    blocks = [block async for block in _member_stream(_member_account(), raw_stream, settlement)]

    assert len(blocks) == 1
    assert MEMBER_KEY_LIMIT_CODE in blocks[0]
    assert "resets_at" not in blocks[0]
    carried = member_failure_of(blocks[0])
    assert carried is not None
    assert carried.code == MEMBER_KEY_LIMIT_CODE
    assert carried.raw_code == "rate_limit_exceeded"
    assert carried.hold_until == 1_797_379_200
    assert settlement.member_upstream_error_code == "rate_limit_exceeded"
    assert settlement.member_failure is not None
    assert settlement.member_failure.hold_until == 1_797_379_200
    assert settlement.member_failure.hold_generation == 3


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.parametrize(
    "frame_payload",
    [
        {"type": "error", "status": 401, "error": {"message": "denied"}},
        {"type": "error", "status": 401, "message": "denied"},
    ],
)
@pytest.mark.asyncio
async def test_member_stream_status_only_401_error_frame_classifies_before_sdk_rewrite(
    servers, transport, frame_payload
) -> None:
    member, _target, base_url, _ = servers
    member.mode = "frames_only"
    member.raw_frames = [("error", json.dumps(frame_payload))]

    blocks = await _collect(base_url, transport=transport)

    assert len(blocks) == 1
    assert "response.failed" in blocks[0]
    assert MEMBER_AUTH_REJECTED_CODE in blocks[0]
    carried = member_failure_of(blocks[0])
    assert carried is not None
    assert carried.code == MEMBER_AUTH_REJECTED_CODE
    assert carried.hold_reason is MemberHoldReason.AUTH
    assert carried.status == 401


def test_peer_supplied_member_code_cannot_override_http_status_or_forge_hold() -> None:
    # Real HTTP 401 with peer code: member_no_accounts -> auth hold, never capacity hold.
    auth_from_401 = classify_member_failure(code=MEMBER_NO_ACCOUNTS_CODE, status=401, message="spoofed")
    assert auth_from_401.code == MEMBER_AUTH_REJECTED_CODE
    assert auth_from_401.hold_reason is MemberHoldReason.AUTH
    assert auth_from_401.raw_code == MEMBER_NO_ACCOUNTS_CODE

    normalized_401 = normalize_member_proxy_error(
        ProxyResponseError(401, {"error": {"code": MEMBER_NO_ACCOUNTS_CODE, "message": "spoofed"}}),
        MEMBER_KEY,
    )
    assert normalized_401.payload["error"]["code"] == MEMBER_AUTH_REJECTED_CODE
    assert normalized_401.upstream_error_code == MEMBER_NO_ACCOUNTS_CODE
    # Idempotency applies only when locally tagged by our normalizer.
    assert normalize_member_proxy_error(normalized_401, MEMBER_KEY) is normalized_401

    # Real HTTP 403 and 302 govern over peer member_* codes too.
    assert classify_member_failure(code=MEMBER_NO_ACCOUNTS_CODE, status=403, message="x").code == MEMBER_FORBIDDEN_CODE
    assert (
        classify_member_failure(code=MEMBER_NO_ACCOUNTS_CODE, status=302, message="x").code
        == MEMBER_REDIRECT_REFUSED_CODE
    )

    # Fresh peer HTTP 500 or status-less WS frame with our internal member_* code never forges a hold/failover.
    spoof_500 = classify_member_failure(code=MEMBER_AUTH_REJECTED_CODE, status=500, message="spoof")
    assert spoof_500.code == "upstream_error"
    assert spoof_500.raw_code == MEMBER_AUTH_REJECTED_CODE
    assert spoof_500.hold_reason is None
    assert not spoof_500.fails_over

    inspected = inspect_member_websocket_frame(
        json.dumps(
            {
                "type": "response.failed",
                "response": {"id": "r", "error": {"code": MEMBER_NO_ACCOUNTS_CODE, "message": "spoof"}},
            }
        )
    )
    assert inspected.failure is not None
    assert inspected.failure.code == "upstream_error"
    assert inspected.failure.hold_reason is None
    assert not inspected.failure.fails_over
    assert inspected.text is not None
    assert json.loads(inspected.text)["response"]["error"]["code"] == "upstream_error"
