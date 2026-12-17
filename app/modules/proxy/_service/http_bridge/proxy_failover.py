from __future__ import annotations

from dataclasses import dataclass

from app.core.balancer.types import UpstreamError
from app.core.clients.proxy import ProxyResponseError, is_confirmed_pre_dispatch_transport_error
from app.core.types import JsonValue
from app.db.models import Account
from app.modules.proxy._service.http_bridge.accepted_replay import _terminal_payload_reports_output
from app.modules.proxy._service.http_bridge.protocol import _HTTPBridgeServiceProtocol
from app.modules.proxy._service.support import (
    _DeferredAccountBackoffLifecycle,
    _DeferredKeyedStreamHealthPenalty,
    _WebSocketRequestState,
)
from app.modules.proxy.codex_lb_errors import (
    MemberFailure,
    is_member_account,
    is_member_failover_error,
    member_failure_of,
    member_health_error,
)
from app.modules.proxy.helpers import _normalize_error_code, _parse_openai_error, _upstream_error_from_openai
from app.modules.proxy.load_balancer import AccountLease

MEMBER_BASE_RETRY_CODES = frozenset({"server_is_overloaded", "rate_limit_exceeded"})
"""Member codes the upstream-member contract leaves to the retry handling every account has."""


def member_refusal_reports_output(failure: MemberFailure | None, payload: dict[str, JsonValue] | None) -> bool:
    """A member's fail-over refusal whose own terminal already shows output or billed tokens is never re-sent."""
    return failure is not None and failure.fails_over and _terminal_payload_reports_output(payload)


class MemberSendRefused(ProxyResponseError):
    """The final local eligibility check stopped this create before dispatch."""

    retry_text: str | None = None
    independent_lane: bool = False


async def drain_deferred_member_health(
    service: _HTTPBridgeServiceProtocol, lifecycle: _DeferredAccountBackoffLifecycle
) -> None:
    """Apply member handshake health deferred on ``lifecycle`` once its reservation has settled."""
    penalties = lifecycle.keyed_stream_health
    while penalties:
        # Claimed before the await, like the request-state drain that shares this list.
        penalty = penalties.pop(0)
        await service._handle_stream_error(penalty.account, penalty.error, penalty.code)


def _member_handshake_health(account: Account, exc: ProxyResponseError) -> tuple[UpstreamError, str]:
    error = _parse_openai_error(exc.payload)
    health_error = member_health_error(_upstream_error_from_openai(error), member_failure_of(exc), account)
    return health_error, _normalize_error_code(error.code if error else None, error.type if error else None)


async def record_member_handshake_failure(
    service: _HTTPBridgeServiceProtocol,
    account: Account,
    exc: ProxyResponseError,
    request_state: _WebSocketRequestState,
) -> None:
    """A member refusal on bridge reattach: keyed requests queue it until their reservation settles."""
    health_error, code = _member_handshake_health(account, exc)
    if request_state.api_key_reservation is not None:
        request_state.deferred_keyed_stream_health.append(
            _DeferredKeyedStreamHealthPenalty(account=account, error=health_error, code=code)
        )
        return
    await service._handle_stream_error(account, health_error, code)


@dataclass
class _HTTPBridgePreDispatchFailover:
    """Bridge-session startup failover for confirmed dead account proxy routes.

    Only a transport failure that proves the upstream request never dispatched
    may move a session to another account. The failed account's stream lease
    is released before the bounded transient backoff floor is recorded; keyed
    requests defer that write until their singular reservation settles. A
    hard-required account fails closed on the original sanitized failure. The
    preserved ``last_error`` keeps that failure authoritative when selection
    cannot produce a replacement, instead of a generated ``no_accounts``.
    """

    excluded_account_ids: set[str]
    preferred_account_id: str | None
    reallocate_sticky: bool
    last_error: ProxyResponseError | None = None

    async def handle(
        self,
        service: _HTTPBridgeServiceProtocol,
        account: Account,
        lease: AccountLease | None,
        exc: ProxyResponseError,
        *,
        required_account: bool,
        deferred_account_backoff_lifecycle: _DeferredAccountBackoffLifecycle | None = None,
        defer_account_health_write: bool = False,
    ) -> bool:
        # A member's refused handshake (key, capacity, redirect) never dispatched the request either.
        member_failure = is_member_account(account) and is_member_failover_error(exc)
        if not member_failure and not is_confirmed_pre_dispatch_transport_error(exc):
            return False
        await service._load_balancer.release_account_lease(lease)
        deferred = (
            defer_account_health_write
            and deferred_account_backoff_lifecycle is not None
            and not deferred_account_backoff_lifecycle.settlement_confirmed
        )
        if member_failure:
            health_error, code = _member_handshake_health(account, exc)
            if deferred:
                # Keyed: the member's hold (or redirect error count) waits for reservation settlement.
                assert deferred_account_backoff_lifecycle is not None
                deferred_account_backoff_lifecycle.keyed_stream_health.append(
                    _DeferredKeyedStreamHealthPenalty(account=account, error=health_error, code=code)
                )
            else:
                await service._handle_stream_error(account, health_error, code)
        elif deferred:
            assert deferred_account_backoff_lifecycle is not None
            deferred_account_backoff_lifecycle.pending_backoffs.setdefault(account.id, account)
        else:
            await service._load_balancer.record_error_backoff(account)
        if required_account:
            raise exc
        self.last_error = exc
        self.excluded_account_ids.add(account.id)
        self.preferred_account_id = None
        self.reallocate_sticky = True
        return True
