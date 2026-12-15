"""Per-account 24h error summary over raw request-log attempts.

The dashboard chip and the account Errors panel read one indexed view of raw
``request_logs`` rows in ``[now - 24h, now)``. Each row is one attempt: a failed
attempt followed by a successful failover counts as two rows. Deleted accounts
and soft-deleted rows are excluded; paused accounts and members are kept.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.core.usage.logs import CANCELLED_STATUS, CONTROLLED_INTERRUPTION_ERROR_CODE
from app.core.utils.time import utcnow
from app.db.models import Account, RequestLog

ERROR_SUMMARY_WINDOW = timedelta(hours=24)
# Alert floor shared by the dashboard chip (frontend ``CHIP_MIN_ERRORS`` and its
# 10% rule in error-summary-api.ts) and the automatic preserve rule
# (app/modules/accounts/auto_preserve.py): at least this many counted errors and
# at least this share of the attempts, compared as exact integers.
ERROR_ALERT_MIN_COUNT = 20
ERROR_ALERT_MIN_RATE_PERCENT = 10

AUTH_CODES = frozenset(
    {
        "invalid_api_key",
        "member_auth_rejected",
        "member_forbidden",
        "account_auth_invalidated",
        "account_deactivated",
        "deactivated_workspace",
        # Permanent refresh/credential failures logged from the auth manager.
        "invalid_refresh_token",
        "invalid_grant",
        "app_session_terminated",
        "account_session_expired",
        "account_suspended",
        "account_deleted",
    }
)
AUTH_CODE_PREFIXES = ("token_", "refresh_token_")
RATE_LIMIT_CODES = frozenset({"usage_limit_reached", "rate_limit_exceeded"})
QUOTA_CODES = frozenset({"insufficient_quota", "quota_exceeded", "usage_not_included"})
OVERLOADED_CODES = frozenset({"server_is_overloaded", "overloaded_error"})
SERVER_ERROR_CODES = frozenset(
    {"server_error", "upstream_error", "upstream_request_timeout", "member_redirect_refused"}
)
STREAM_BROKEN_CODES = frozenset({"stream_incomplete", "upstream_unavailable"})
CONTINUITY_CODES = frozenset(
    {
        "previous_response_owner_unavailable",
        "previous_response_not_found",
        "continuity_owner_unavailable",
    }
)
MEMBER_CAPACITY_CODES = frozenset({"member_no_accounts", "member_model_unavailable"})
POLICY_CODES = frozenset(
    {
        "cyber_policy",
        "cyber_policy_violation",
        "content_policy_violation",
        "misalignment_policy_violation",
        "safety_policy_violation",
    }
)
# ``_normalize_error_code`` falls back to ``upstream_error`` when neither a code
# nor a type is present; these generic placeholders must yield to a concrete
# upstream code when one was recorded.
_GENERIC_CODES = frozenset({"upstream_error", "server_error"})


@dataclass(frozen=True, slots=True)
class ErrorClassCount:
    error_class: str
    count: int
    top_codes: tuple[str, ...] = ()
    # Every effective code of the class with its row count, most frequent first.
    code_counts: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class AccountErrorSummaryData:
    account_id: str
    kind: str
    request_count: int
    error_count: int
    cancelled_count: int
    error_rate: float
    last_error_at: datetime | None
    last_error_code: str | None
    classes: tuple[ErrorClassCount, ...] = ()


@dataclass(frozen=True, slots=True)
class FleetErrorSummaryData:
    accounts: tuple[AccountErrorSummaryData, ...]
    fleet_error_rate: float
    fleet_error_count: int
    fleet_request_count: int
    generated_at: datetime


@dataclass(slots=True)
class _AccountErrorAccumulator:
    request_count: int = 0
    error_count: int = 0
    cancelled_count: int = 0
    last_error_at: datetime | None = None
    last_error_code: str | None = None
    class_counts: dict[str, int] = field(default_factory=dict)
    class_code_counts: dict[str, dict[str, int]] = field(default_factory=dict)


def is_cancelled_row(status: str, error_code: str | None) -> bool:
    """Reuse the Request Logs cancellation rule, including legacy interruptions."""
    if status == CANCELLED_STATUS:
        return True
    return status == "error" and error_code == CONTROLLED_INTERRUPTION_ERROR_CODE


def effective_error_code(
    error_code: str | None,
    upstream_error_code: str | None,
    upstream_status_code: int | None,
) -> str:
    primary = (error_code or "").strip() or None
    upstream = (upstream_error_code or "").strip() or None
    if primary and primary not in _GENERIC_CODES:
        return primary
    if upstream:
        return upstream
    if primary:
        return primary
    if upstream_status_code is not None:
        return f"http_{upstream_status_code}"
    return "unknown"


def is_owner_unavailable_message(message: str | None) -> bool:
    if not message:
        return False
    normalized = " ".join(message.lower().split())
    return "owner" in normalized and "unavailable" in normalized


def _classify_code(code: str, *, message: str | None) -> str | None:
    if code in AUTH_CODES or code.startswith(AUTH_CODE_PREFIXES):
        return "auth"
    if code in RATE_LIMIT_CODES:
        return "rate_limit"
    if code in QUOTA_CODES:
        return "quota"
    if code in OVERLOADED_CODES:
        return "overloaded"
    if code in CONTINUITY_CODES:
        return "continuity"
    if code == "upstream_unavailable":
        return "continuity" if is_owner_unavailable_message(message) else "stream_broken"
    if code in STREAM_BROKEN_CODES:
        return "stream_broken"
    if code in SERVER_ERROR_CODES:
        return "server_error"
    if code in MEMBER_CAPACITY_CODES:
        return "member_capacity"
    if code in POLICY_CODES or "policy" in code or "safety" in code:
        return "policy"
    return None


def _classify_status(status_code: int | None) -> str | None:
    if status_code in (401, 403):
        return "auth"
    if status_code == 429:
        return "rate_limit"
    if status_code is not None and 500 <= status_code <= 599:
        return "server_error"
    return None


def classify_error_class(
    error_code: str | None,
    upstream_error_code: str | None,
    upstream_status_code: int | None,
    error_message: str | None = None,
) -> str:
    """Classify one failed attempt: specific codes, then HTTP status, then generic codes."""
    primary = (error_code or "").strip() or None
    upstream = (upstream_error_code or "").strip() or None
    for code in (primary, upstream):
        if code is None or code in _GENERIC_CODES:
            continue
        error_class = _classify_code(code, message=error_message)
        if error_class is not None:
            return error_class
    status_class = _classify_status(upstream_status_code)
    if status_class is not None:
        return status_class
    if primary in _GENERIC_CODES or upstream in _GENERIC_CODES:
        return "server_error"
    return "other"


def ordered_code_counts(code_counts: dict[str, int]) -> tuple[tuple[str, int], ...]:
    """Codes by descending count, ties by code, so top-code lists are deterministic."""
    return tuple(sorted(code_counts.items(), key=lambda item: (-item[1], item[0])))


def _ordered_classes(accumulator: _AccountErrorAccumulator) -> tuple[ErrorClassCount, ...]:
    ordered = sorted(accumulator.class_counts.items(), key=lambda item: (-item[1], item[0]))
    classes: list[ErrorClassCount] = []
    for error_class, count in ordered:
        code_counts = ordered_code_counts(accumulator.class_code_counts.get(error_class, {}))
        classes.append(
            ErrorClassCount(
                error_class=error_class,
                count=count,
                top_codes=tuple(code for code, _count in code_counts[:3]),
                code_counts=code_counts,
            )
        )
    return tuple(classes)


@dataclass(frozen=True, slots=True)
class _ErrorGroup:
    status: str
    error_code: str | None
    upstream_error_code: str | None
    upstream_status_code: int | None
    error_message: str | None
    row_count: int
    last_at: datetime | None


def _accumulate_groups(accumulator: _AccountErrorAccumulator, groups: list[_ErrorGroup]) -> None:
    for group in groups:
        count = int(group.row_count)
        if is_cancelled_row(group.status, group.error_code):
            accumulator.cancelled_count += count
            continue
        if group.status == "success":
            accumulator.request_count += count
            continue
        if group.status != "error":
            continue
        accumulator.request_count += count
        accumulator.error_count += count
        error_class = classify_error_class(
            group.error_code,
            group.upstream_error_code,
            group.upstream_status_code,
            group.error_message,
        )
        accumulator.class_counts[error_class] = accumulator.class_counts.get(error_class, 0) + count
        code_counts = accumulator.class_code_counts.setdefault(error_class, {})
        code = effective_error_code(group.error_code, group.upstream_error_code, group.upstream_status_code)
        code_counts[code] = code_counts.get(code, 0) + count
        last_at = group.last_at
        if last_at is not None and (
            accumulator.last_error_at is None
            or last_at > accumulator.last_error_at
            or (last_at == accumulator.last_error_at and (accumulator.last_error_code or "") < code)
        ):
            accumulator.last_error_at = last_at
            accumulator.last_error_code = code


def _account_to_summary(account_id: str, kind: str, accumulator: _AccountErrorAccumulator) -> AccountErrorSummaryData:
    error_rate = accumulator.error_count / accumulator.request_count if accumulator.request_count else 0.0
    return AccountErrorSummaryData(
        account_id=account_id,
        kind=kind,
        request_count=accumulator.request_count,
        error_count=accumulator.error_count,
        cancelled_count=accumulator.cancelled_count,
        error_rate=error_rate,
        last_error_at=accumulator.last_error_at,
        last_error_code=accumulator.last_error_code,
        classes=_ordered_classes(accumulator),
    )


def _account_kind_column():
    return Account.__table__.columns.get("kind")


def account_error_groups_stmt(account_id: str, since: datetime, until: datetime) -> Select:
    message_key = case(
        (
            or_(
                RequestLog.error_code == "upstream_unavailable",
                RequestLog.upstream_error_code == "upstream_unavailable",
            ),
            RequestLog.error_message,
        ),
        else_=None,
    ).label("error_message")
    return (
        select(
            RequestLog.status.label("status"),
            RequestLog.error_code.label("error_code"),
            RequestLog.upstream_error_code.label("upstream_error_code"),
            RequestLog.upstream_status_code.label("upstream_status_code"),
            message_key,
            func.count().label("row_count"),
            func.max(RequestLog.requested_at).label("last_at"),
        )
        .where(
            RequestLog.account_id == account_id,
            RequestLog.requested_at >= since,
            RequestLog.requested_at < until,
            RequestLog.deleted_at.is_(None),
        )
        .group_by(
            RequestLog.status,
            RequestLog.error_code,
            RequestLog.upstream_error_code,
            RequestLog.upstream_status_code,
            message_key,
        )
    )


async def _list_summary_accounts(session: AsyncSession) -> list[tuple[str, str]]:
    kind_column = _account_kind_column()
    kind_expr = kind_column.label("kind") if kind_column is not None else literal("chatgpt").label("kind")
    stmt = (
        select(Account.id.label("id"), kind_expr)
        .where(Account.delete_requested_at.is_(None))
        .order_by(Account.email, Account.id)
    )
    rows = (await session.execute(stmt)).all()
    return [(str(row.id), str(row.kind or "chatgpt")) for row in rows]


async def load_account_error_summary(
    session: AsyncSession,
    *,
    account_id: str,
    kind: str,
    since: datetime,
    until: datetime,
) -> AccountErrorSummaryData:
    """Summarize one account's raw attempts in ``[since, until)`` (same rules as the 24h view)."""
    stmt = account_error_groups_stmt(account_id, since, until)
    rows = (await session.execute(stmt)).all()
    groups = [
        _ErrorGroup(
            status=str(row.status),
            error_code=row.error_code,
            upstream_error_code=row.upstream_error_code,
            upstream_status_code=row.upstream_status_code,
            error_message=row.error_message,
            row_count=int(row.row_count),
            last_at=row.last_at,
        )
        for row in rows
    ]
    accumulator = _AccountErrorAccumulator()
    _accumulate_groups(accumulator, groups)
    return _account_to_summary(account_id, kind, accumulator)


async def load_error_summary(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    window: timedelta = ERROR_SUMMARY_WINDOW,
) -> FleetErrorSummaryData:
    generated_at = now or utcnow()
    since = generated_at - window
    accounts = await _list_summary_accounts(session)
    summaries: list[AccountErrorSummaryData] = []
    total_errors = 0
    total_requests = 0
    for account_id, kind in accounts:
        summary = await load_account_error_summary(
            session, account_id=account_id, kind=kind, since=since, until=generated_at
        )
        summaries.append(summary)
        total_errors += summary.error_count
        total_requests += summary.request_count
    fleet_error_rate = total_errors / total_requests if total_requests else 0.0
    return FleetErrorSummaryData(
        accounts=tuple(summaries),
        fleet_error_rate=fleet_error_rate,
        fleet_error_count=total_errors,
        fleet_request_count=total_requests,
        generated_at=generated_at,
    )
