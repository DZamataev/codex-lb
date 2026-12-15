"""Failure normalization for codex-lb upstream pool members.

A member is another codex-lb instance. Its error codes speak about *its* pool
(``no_accounts``, ``proxy_overloaded``) or *its* API key (401, key limits), and
several collide with this instance's own local codes. Every transport that
builds an error from a member response (HTTP status, SSE ``response.failed``,
WebSocket terminal frames, including status-less ones) passes it through
:func:`classify_member_failure` before any retry, replay or health decision.

The normalized code is what clients and ``request_logs.error_code`` see; the
member's own code is kept as ``upstream_error_code``. A credential failure is a
hold (cooldown), never a deactivation, and member quota is never reported to
clients as pool quota. Spec: ``openspec/changes/add-codex-lb-upstream-members``.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Final, cast

from app.core.balancer import PERMANENT_FAILURE_CODES
from app.core.balancer.types import UpstreamError
from app.core.clients.proxy import ProxyResponseError, member_redacted_decoded
from app.core.errors import (
    PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE,
    PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_MESSAGE,
    OpenAIErrorEnvelope,
    openai_error,
)
from app.core.types import JsonValue
from app.core.utils.sse import ParsedSseBlock, sse_block_with_payload
from app.db.models import Account
from app.modules.accounts.codex_lb_member import (
    ACCOUNT_KIND_CODEX_LB,
    MemberHold,
    MemberHoldReason,
    apply_member_hold,
    redact_member_secret,
)

logger = logging.getLogger(__name__)

MEMBER_AUTH_REJECTED_CODE: Final = "member_auth_rejected"
MEMBER_FORBIDDEN_CODE: Final = "member_forbidden"
MEMBER_NO_ACCOUNTS_CODE: Final = "member_no_accounts"
MEMBER_KEY_LIMIT_CODE: Final = "member_key_limit"
MEMBER_MODEL_UNAVAILABLE_CODE: Final = "member_model_unavailable"
MEMBER_REDIRECT_REFUSED_CODE: Final = "member_redirect_refused"
_OVERLOADED_CODE: Final = "server_is_overloaded"

# Without a reset time from the member, a key-limit hold lasts this long.
_KEY_LIMIT_FALLBACK_HOLD_SECONDS: Final = 60

_AUTH_CODES: Final = frozenset({"invalid_api_key", "authentication_error"})
_MODEL_UNAVAILABLE_CODES: Final = frozenset(
    {
        "no_plan_support_for_model",
        "quota_exhausted",
        "no_additional_quota_eligible_accounts",
        "additional_quota_data_unavailable",
    }
)
# codex-lb's own API-key limit rejection: ``API key <type> <window> limit exceeded``, and the reset this fork
# appends to it (``... Usage resets at 2026-12-16T00:00:00Z.``, proxy/api.py ``_enforce_request_limits``).
_KEY_LIMIT_MESSAGE_RE: Final = re.compile(r"^API key \S+ \S+ limit exceeded")
_KEY_LIMIT_RESET_RE: Final = re.compile(r"Usage resets at (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z")
# A key-limit deadline further out than this is not trusted; the short fallback hold applies instead.
_KEY_LIMIT_MAX_HOLD_SECONDS: Final = 35 * 24 * 3600
# Upper bound for any epoch value read from a peer before it is converted (year ~2100).
_MAX_EPOCH_SECONDS: Final = 4_102_444_800
# Internal keys on an attempt's health record (``UpstreamError``): the key-limit deadline and the key
# generation it was observed under. Health records never reach a client envelope.
_HOLD_UNTIL_KEY: Final = "codex_lb_hold_until"
_HOLD_GENERATION_KEY: Final = "codex_lb_hold_generation"
_FAILURE_ATTR: Final = "codex_lb_member_failure"

# Codes whose attempt moves to another account when the request may move.
MEMBER_FAILOVER_CODES: Final = frozenset(
    {
        MEMBER_AUTH_REJECTED_CODE,
        MEMBER_FORBIDDEN_CODE,
        MEMBER_NO_ACCOUNTS_CODE,
        MEMBER_KEY_LIMIT_CODE,
        MEMBER_MODEL_UNAVAILABLE_CODE,
        MEMBER_REDIRECT_REFUSED_CODE,
    }
)
# Codes that never write account health for the member.
_NO_PENALTY_CODES: Final = frozenset({MEMBER_MODEL_UNAVAILABLE_CODE, PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE})
# Normalized codes that owe the member a health write (a hold, or an error count for a redirect).
MEMBER_HEALTH_CODES: Final = MEMBER_FAILOVER_CODES - {MEMBER_MODEL_UNAVAILABLE_CODE}
_HOLD_REASON_BY_CODE: Final[Mapping[str, MemberHoldReason]] = {
    MEMBER_AUTH_REJECTED_CODE: MemberHoldReason.AUTH,
    MEMBER_FORBIDDEN_CODE: MemberHoldReason.AUTH,
    MEMBER_NO_ACCOUNTS_CODE: MemberHoldReason.NO_CAPACITY,
    MEMBER_KEY_LIMIT_CODE: MemberHoldReason.KEY_LIMIT,
}


def is_member_account(account: object) -> bool:
    """``is_codex_lb`` for any account-like object, including test doubles that carry no ``kind``."""
    return getattr(account, "kind", None) == ACCOUNT_KIND_CODEX_LB


@dataclass(frozen=True, slots=True)
class MemberFailure:
    code: str
    """Normalized code: shown to clients and stored as ``error_code``."""
    raw_code: str | None
    """The member's own code: stored as ``upstream_error_code``."""
    status: int | None
    hold_reason: MemberHoldReason | None = None
    hold_until: int | None = None
    """Key limit: the absolute deadline (member reset, or Retry-After converted at receipt)."""
    hold_generation: int | None = None
    """Key generation the deadline was observed under, when known (set on the attempt's health record)."""

    @property
    def fails_over(self) -> bool:
        return self.code in MEMBER_FAILOVER_CODES

    @property
    def penalizes(self) -> bool:
        """Whether the existing account-health path (error count, overload, rate limit) applies."""
        return self.hold_reason is None and self.code not in _NO_PENALTY_CODES


def classify_member_failure(
    *,
    code: str | None,
    status: int | None,
    message: str | None,
    resets_at: object = None,
    retry_after_seconds: float | None = None,
    retry_after_header: str | None = None,
    received_at: float | None = None,
) -> MemberFailure:
    """Map one fresh peer member failure (HTTP status and/or terminal-frame code) to its normalized form.

    Actual HTTP status governs before any peer-supplied code, and peer-supplied strings matching our
    internal ``member_*`` codes are never trusted as local normalizations.
    A key-limit deadline comes from the structured reset, else the reset this fork writes into the
    message, else Retry-After converted to an absolute deadline at ``received_at``; anything
    non-finite or out of range is ignored (the hold write then uses its short fallback).
    """
    if status is not None and 300 <= status < 400:
        return MemberFailure(MEMBER_REDIRECT_REFUSED_CODE, code, status)
    if status == 401 or (status is None and code in _AUTH_CODES):
        return MemberFailure(MEMBER_AUTH_REJECTED_CODE, code, status, MemberHoldReason.AUTH)
    if status == 403:
        return MemberFailure(MEMBER_FORBIDDEN_CODE, code, status, MemberHoldReason.AUTH)
    if code == "no_accounts":
        return MemberFailure(MEMBER_NO_ACCOUNTS_CODE, code, status, MemberHoldReason.NO_CAPACITY)
    if code == "rate_limit_exceeded" and message and _KEY_LIMIT_MESSAGE_RE.match(message):
        return MemberFailure(
            MEMBER_KEY_LIMIT_CODE,
            code,
            status,
            MemberHoldReason.KEY_LIMIT,
            hold_until=(
                _valid_epoch(resets_at)
                or _reset_from_key_limit_message(message)
                or _retry_after_deadline(retry_after_seconds, received_at, retry_after_header)
            ),
        )
    if code in _MODEL_UNAVAILABLE_CODES:
        return MemberFailure(MEMBER_MODEL_UNAVAILABLE_CODE, code, status)
    if code == "proxy_overloaded":
        return MemberFailure(_OVERLOADED_CODE, code, status)
    if code == "upstream_unavailable" and message == PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_MESSAGE:
        return MemberFailure(PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE, code, status)
    if code in PERMANENT_FAILURE_CODES or code in MEMBER_FAILOVER_CODES:
        # A verdict about an account inside the member's pool or a peer echoing our internal
        # member_* codes must never retire the member or forge a local failover/hold.
        return MemberFailure("upstream_error", code, status)
    return MemberFailure(code or "upstream_error", code, status)


def member_failure_from_envelope(
    status: int | None,
    payload: Mapping[str, JsonValue] | None,
    *,
    retry_after_seconds: float | None = None,
    retry_after_header: str | None = None,
    received_at: float | None = None,
) -> MemberFailure:
    """Classify an OpenAI-style error envelope (HTTP body, ``error`` frame or ``response.error``)."""
    error = payload.get("error") if isinstance(payload, Mapping) else None
    if not isinstance(error, Mapping):
        error = payload if isinstance(payload, Mapping) else {}
    code = error.get("code")
    error_type = error.get("type")
    message = error.get("message")
    return classify_member_failure(
        code=code if isinstance(code, str) else (error_type if isinstance(error_type, str) else None),
        status=status,
        message=message if isinstance(message, str) else None,
        resets_at=error.get("resets_at"),
        retry_after_seconds=retry_after_seconds,
        retry_after_header=retry_after_header,
        received_at=received_at,
    )


def _valid_epoch(value: object) -> int | None:
    """A peer-supplied epoch only when it is a finite number in range (``1e309`` is ``inf``, ``10**400`` too)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value < _MAX_EPOCH_SECONDS else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and 0 < value < _MAX_EPOCH_SECONDS else None
    return None


def _retry_after_deadline(
    retry_after_seconds: float | None,
    received_at: float | None,
    retry_after_header: str | None = None,
) -> int | None:
    if retry_after_seconds is not None:
        if (
            received_at is None
            or isinstance(retry_after_seconds, bool)
            or not isinstance(retry_after_seconds, (int, float))
            or (isinstance(retry_after_seconds, float) and not math.isfinite(retry_after_seconds))
            or not 0 < retry_after_seconds <= _KEY_LIMIT_MAX_HOLD_SECONDS
            or isinstance(received_at, bool)
            or not isinstance(received_at, (int, float))
            or (isinstance(received_at, float) and not math.isfinite(received_at))
        ):
            return None
        return _valid_epoch(received_at + retry_after_seconds)
    if retry_after_header:
        try:
            parsed = parsedate_to_datetime(retry_after_header)
        except (TypeError, ValueError, OverflowError):
            return None
        if parsed.tzinfo is not None:
            return _valid_epoch(parsed.timestamp())
    return None


def _reset_from_key_limit_message(message: str) -> int | None:
    match = _KEY_LIMIT_RESET_RE.search(message)
    if match is None:
        return None
    try:
        return _valid_epoch(datetime.fromisoformat(match.group(1)).replace(tzinfo=UTC).timestamp())
    except (ValueError, OverflowError):
        return None


def member_failure_of(obj: object) -> MemberFailure | None:
    """The classification a normalized member ``ProxyResponseError`` or SSE block carries (deadline included)."""
    failure = getattr(obj, _FAILURE_ATTR, None)
    return failure if isinstance(failure, MemberFailure) else None


def attach_member_failure(
    block: str,
    payload: dict[str, JsonValue] | None,
    failure: MemberFailure,
) -> ParsedSseBlock:
    """Attach the typed ``MemberFailure`` to a sanitized SSE block so downstream settles it without re-classifying."""
    wrapped = sse_block_with_payload(block, payload)
    setattr(wrapped, _FAILURE_ATTR, failure)
    return wrapped


def member_health_error(error: Mapping[str, object], failure: object, account: object = None) -> UpstreamError:
    """The attempt's own health record: a key-limit deadline and the key generation it was seen under.

    ``account`` is the snapshot the attempt ran with (None when ``failure`` already names its
    generation). Without a member key-limit failure the record is returned as given.
    """
    if not (
        isinstance(failure, MemberFailure)
        and failure.hold_reason is MemberHoldReason.KEY_LIMIT
        and failure.hold_until is not None
        and (account is None or is_member_account(account))
    ):
        return cast(UpstreamError, error)
    record: dict[str, object] = dict(error)
    record[_HOLD_UNTIL_KEY] = failure.hold_until
    record[_HOLD_GENERATION_KEY] = (
        failure.hold_generation
        if failure.hold_generation is not None
        else getattr(account, "upstream_key_generation", None)
    )
    return cast(UpstreamError, record)


def member_error_envelope(failure: MemberFailure, message: str | None) -> OpenAIErrorEnvelope:
    """The client-facing envelope for a normalized member failure: no member quota or reset metadata."""
    return openai_error(failure.code, message or _default_message(failure), error_type="server_error")


def member_failure_for_code(code: str, error: Mapping[str, object], http_status: int | None) -> MemberFailure:
    """Classification for a health write: ``code`` is either already normalized or the member's raw code."""
    hold_reason = _HOLD_REASON_BY_CODE.get(code)
    if code in MEMBER_FAILOVER_CODES:
        generation = error.get(_HOLD_GENERATION_KEY)
        return MemberFailure(
            code,
            None,
            http_status,
            hold_reason,
            hold_until=_valid_epoch(error.get(_HOLD_UNTIL_KEY)) if hold_reason is MemberHoldReason.KEY_LIMIT else None,
            hold_generation=generation if isinstance(generation, int) else None,
        )
    if code == _OVERLOADED_CODE:
        return MemberFailure(code, None, http_status)
    message = error.get("message")
    return classify_member_failure(
        code=code,
        status=http_status if http_status is not None and http_status < 500 else None,
        message=message if isinstance(message, str) else None,
        resets_at=error.get("resets_at"),
    )


def member_health_code(code: str) -> str:
    """The code the existing health path sees for a member failure it handles (overload, transient).

    A member's own pool verdicts (``token_revoked``, ``account_deactivated`` ...) arrive as ``upstream_error``,
    so the existing path can never deactivate or quarantine the member.
    """
    if code in MEMBER_FAILOVER_CODES or code == _OVERLOADED_CODE:
        return code
    return classify_member_failure(code=code, status=None, message=None).code


def normalize_member_terminal_payload(payload: dict[str, JsonValue]) -> MemberFailure | None:
    """Rewrite a member ``response.failed`` / ``error`` frame in place; return its classification.

    Status-less frames (WebSocket, SSE) carry the member's code only. Member
    quota fields (``resets_at``) are dropped so they never reach clients. The
    frame text has already had the member key redacted by the transport.
    """
    event_type = payload.get("type")
    if event_type == "response.failed":
        response = payload.get("response")
        error = response.get("error") if isinstance(response, dict) else None
    elif event_type == "error" or (event_type is None and isinstance(payload.get("error"), dict)):
        error = payload.get("error")
        if not isinstance(error, dict):
            error = payload
    else:
        return None
    if not isinstance(error, dict):
        return None
    raw_status = payload.get("status") if event_type != "response.failed" else None
    status = raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
    failure = member_failure_from_envelope(status, {"error": error})
    error["code"] = failure.code
    error.pop("resets_at", None)
    if failure.fails_over:
        clean_error = cast(dict[str, JsonValue], member_error_envelope(failure, None)["error"])
        if error is payload:
            payload.clear()
            payload["type"] = "error"
            payload["error"] = clean_error
        else:
            error.clear()
            error.update(clean_error)
    return failure


async def record_member_failure(account: Account, failure: MemberFailure, *, now: float) -> MemberHold | None:
    """Place the hold a member failure calls for (compare-and-set on the generation observed at selection).

    ``account`` is the row snapshot the request selected, so its key generation
    and hold version are the ones observed when the request started.
    """
    if failure.hold_reason is None:
        return None
    until = None
    if failure.hold_reason is MemberHoldReason.KEY_LIMIT:
        hold_until = failure.hold_until
        same_key = failure.hold_generation is None or failure.hold_generation == account.upstream_key_generation
        if same_key and hold_until is not None and now < hold_until <= now + _KEY_LIMIT_MAX_HOLD_SECONDS:
            until = hold_until
        else:
            until = int(now) + _KEY_LIMIT_FALLBACK_HOLD_SECONDS
    try:
        hold = await apply_member_hold(
            account.id,
            generation=account.upstream_key_generation,
            hold_version=account.member_hold_version,
            reason=failure.hold_reason,
            until=until,
        )
    except Exception:
        logger.warning(
            "codex-lb member hold write failed account_id=%s code=%s", account.id, failure.code, exc_info=True
        )
        return None
    if hold is not None:
        # Lazy: account_cache imports the balancer, which this module must not pull in at import time.
        from app.modules.proxy.account_cache import get_routing_availability_cache

        get_routing_availability_cache().note_member_hold(account.id, hold.reason.value, hold.until)
        logger.info(
            "codex-lb member held account_id=%s reason=%s level=%s until=%s code=%s",
            account.id,
            hold.reason.value,
            hold.level,
            hold.until,
            failure.raw_code,
        )
    return hold


def _default_message(failure: MemberFailure) -> str:
    return _DEFAULT_MESSAGES.get(failure.code, "codex-lb upstream member failed the request")


_DEFAULT_MESSAGES: Final[Mapping[str, str]] = {
    MEMBER_AUTH_REJECTED_CODE: "codex-lb upstream member rejected its API key",
    MEMBER_FORBIDDEN_CODE: "codex-lb upstream member refused the request",
    MEMBER_NO_ACCOUNTS_CODE: "codex-lb upstream member has no available accounts",
    MEMBER_KEY_LIMIT_CODE: "codex-lb upstream member API key limit is exhausted",
    MEMBER_MODEL_UNAVAILABLE_CODE: "codex-lb upstream member cannot serve this model",
    MEMBER_REDIRECT_REFUSED_CODE: "codex-lb upstream member answered with a redirect; redirects are not followed",
}


_NORMALIZED_ATTR: Final = "_codex_lb_member_normalized"


def normalize_member_proxy_error(
    exc: ProxyResponseError, api_key: str | None, *, received_at: float | None = None
) -> ProxyResponseError:
    """Rebuild a member ``ProxyResponseError`` with the normalized code (idempotent).

    Failover codes become 502 so no 401 forced-refresh or 429 burst branch can
    act on them; the member's own status and code stay as upstream evidence.
    The member key is redacted from the message and member quota fields
    (``resets_at``, ``Retry-After``) never travel on a failover error.
    """
    if getattr(exc, _NORMALIZED_ATTR, False):
        return exc
    redacted_payload = member_redacted_decoded(exc.payload, api_key)[0] if api_key else exc.payload
    failure = member_failure_from_envelope(
        exc.status_code,
        cast(Mapping[str, JsonValue], redacted_payload),
        retry_after_seconds=exc.retry_after_seconds,
        retry_after_header=exc.retry_after_header,
        received_at=received_at,
    )
    error = redacted_payload.get("error") if isinstance(redacted_payload, Mapping) else None
    raw_message = error.get("message") if isinstance(error, Mapping) else None
    message = redact_member_secret(raw_message, api_key) if isinstance(raw_message, str) else None
    if failure.fails_over:
        envelope = member_error_envelope(failure, None)
        status = 502
    else:
        raw_type = error.get("type") if isinstance(error, Mapping) else None
        error_type = redact_member_secret(str(raw_type), api_key) if raw_type else "server_error"
        client_code = redact_member_secret(failure.code, api_key) if failure.code else "upstream_error"
        envelope = openai_error(
            client_code,
            message or "Upstream error",
            error_type=error_type,
        )
        resets_at = _valid_epoch(error.get("resets_at")) if isinstance(error, Mapping) else None
        if failure.code == failure.raw_code and resets_at is not None:
            # Kept for the existing rate-limit health write; never a failover payload.
            envelope["error"]["resets_at"] = resets_at
        status = exc.status_code if exc.status_code >= 400 else 502
    normalized = ProxyResponseError(
        status,
        envelope,
        failure_phase=exc.failure_phase or "upstream",
        retryable_same_contract=exc.retryable_same_contract,
        failure_detail=redact_member_secret(exc.failure_detail, api_key) if exc.failure_detail else None,
        failure_exception_type=exc.failure_exception_type,
        upstream_status_code=exc.upstream_status_code or exc.status_code,
        upstream_error_code=redact_member_secret(failure.raw_code, api_key) if failure.raw_code else None,
        failed_session=exc.failed_session,
        retry_after_seconds=None if failure.fails_over else exc.retry_after_seconds,
        retry_after_header=(
            None
            if failure.fails_over
            else (redact_member_secret(exc.retry_after_header, api_key) if exc.retry_after_header else None)
        ),
        reservation_released=exc.reservation_released,
        local_pre_dispatch_refusal=exc.local_pre_dispatch_refusal,
    )
    setattr(normalized, _NORMALIZED_ATTR, True)
    # The classification (with any key-limit deadline) stays on the exception, never in its envelope.
    setattr(normalized, _FAILURE_ATTR, failure)
    return normalized


def is_member_failover_error(exc: ProxyResponseError) -> bool:
    """A normalized member failure (key, capacity, model, redirect) that moves the request elsewhere."""
    error = exc.payload.get("error") if isinstance(exc.payload, Mapping) else None
    return isinstance(error, Mapping) and error.get("code") in MEMBER_FAILOVER_CODES


_POOL_RATE_LIMIT_FRAME: Final = '{"type":"codex.rate_limits","rate_limits":{}}'
_DEFAULT_LIMIT_FAMILY_KEYS: Final = ("limit_id", "metered_limit_name", "limit_name")


@dataclass(frozen=True, slots=True)
class MemberFrame:
    text: str | None
    """The frame to process; None drops it."""
    failure: MemberFailure | None
    """Classification of a terminal failure frame; its ``raw_code`` is the member's own code (may be None)."""
    rate_limits: bool


def inspect_member_websocket_frame(text: str) -> MemberFrame:
    """Prepare one member WebSocket frame, decided on the parsed JSON document (never on a text pattern).

    A member's ``codex.rate_limits`` frame never reaches the client raw: the default family becomes an
    empty frame the direct-WS relay fills with this pool's quota; other families are dropped (the bridge
    drops all of them). Terminal ``response.failed`` / ``error`` frames, status-less ones included, get
    the normalized code.
    """
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return MemberFrame(text, None, False)
    if not isinstance(payload, dict):
        return MemberFrame(text, None, False)
    if payload.get("type") == "codex.rate_limits":
        default_family = all(payload.get(key) in (None, "codex") for key in _DEFAULT_LIMIT_FAMILY_KEYS)
        return MemberFrame(_POOL_RATE_LIMIT_FRAME if default_family else None, None, True)
    failure = normalize_member_terminal_payload(payload)
    if failure is None:
        return MemberFrame(text, None, False)
    return MemberFrame(json.dumps(payload, ensure_ascii=True, separators=(",", ":")), failure, False)
