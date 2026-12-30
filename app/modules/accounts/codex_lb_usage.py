"""Usage poll for codex-lb upstream members: ``GET <origin>/v1/usage`` with the member key.

``UsageUpdater._refresh_account`` sends every member here, so every refresh
entry point (scheduler, ``request_refresh``, forced and fleet refreshes) polls
the member origin and never calls the ChatGPT usage client with a member key.

The poll also drives the member hold: it is the recovery check of an expired
``auth`` hold (success clears it, 401/403 escalates it), and an exhausted own
key limit places a ``key_limit`` hold until its bounded reset. A hold the poll
placed is rechecked every ``KEY_LIMIT_RECHECK_SECONDS``, so a limit raised by the
member's operator frees the member before that reset.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Final

import aiohttp
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clients.codex_version import get_codex_version_cache
from app.core.clients.http import lease_http_session
from app.core.clients.proxy import build_codex_user_agent
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import get_background_session, sqlite_writer_section
from app.modules.accounts.codex_lb_member import (
    ACCOUNT_KIND_CODEX_LB,
    MemberHoldReason,
    _invalidate_member_routing,
    _next_hold,
    apply_member_hold,
    key_limit_deadline,
    lock_member_key_generation,
    member_hold,
    member_http_kwargs,
)
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.usage.repository import UsageWindowWrite, _account_snapshot_entries

logger = logging.getLogger(__name__)

# limit_window -> usage_history window; monthly is out of v1.
_WINDOWS: Final = {"5h": "primary", "7d": "secondary", "weekly": "secondary"}
_WINDOW_MINUTES: Final = {"primary": 300, "secondary": 10080}
_OWN_SOURCE: Final = "api_key_limit"
_AGGREGATE_SOURCE: Final = "aggregate"
_POLL_WINDOWS: Final = ("primary", "secondary")
KEY_LIMIT_RECHECK_SECONDS: Final = 1800

# Monotonic start of each member's last poll in this process; a restart allows one immediate recheck.
_last_poll_started: dict[str, float] = {}


# A member the poll may contact: not paused, deactivated or being deleted (a delete wipes the key first).
_POLLABLE: Final = (
    Account.kind == ACCOUNT_KIND_CODEX_LB,
    Account.status.not_in((AccountStatus.PAUSED, AccountStatus.DEACTIVATED)),
    Account.delete_requested_at.is_(None),
)


class _Stored(Enum):
    ACCEPTED = "accepted"
    ACCEPTED_UNKNOWN = "accepted_unknown"  # accepted, every window omitted
    SUPERSEDED = "superseded"  # a snapshot that started no earlier is already stored
    KEY_REPLACED = "key_replaced"


@dataclass(frozen=True, slots=True)
class MemberPollResult:
    usage_written: bool
    fetch_succeeded: bool


@dataclass(frozen=True, slots=True)
class _CreditLimit:
    window: str
    used_percent: float
    reset_at: int
    max_value: float


async def refresh_member_usage(account_id: str) -> MemberPollResult:
    """Poll one member and store its windows; see the module docstring."""
    async with get_background_session() as session:
        member = await session.scalar(select(Account).where(Account.id == account_id, *_POLLABLE))
        if member is None or not member.upstream_base_url:
            return MemberPollResult(usage_written=False, fetch_succeeded=False)
        origin = member.upstream_base_url
        generation = member.upstream_key_generation
        hold_version = member.member_hold_version
        hold = member_hold(member)
        poll_wrote_hold = hold is not None and hold.version == member.member_hold_poll_version
        key = TokenEncryptor().decrypt(member.access_token_encrypted)

    now = time.time()
    key_limit_recheck = hold is not None and hold.is_active(now) and not hold.awaiting_check(now)
    if hold is not None and key_limit_recheck:
        # No request to a held member before its deadline, with two exceptions: an expired credential
        # hold is admitted to exactly this poll as its recovery check, and a key limit an earlier poll
        # wrote is rechecked at a slow cadence (only such a hold may be cleared by a positive poll).
        last_poll = _last_poll_started.get(account_id)
        recheck_due = last_poll is None or time.monotonic() - last_poll >= KEY_LIMIT_RECHECK_SECONDS
        if not (hold.reason is MemberHoldReason.KEY_LIMIT and poll_wrote_hold and recheck_due):
            return MemberPollResult(usage_written=False, fetch_succeeded=False)
    # Claimed before the request, so concurrent refreshes and failed polls share one attempt.
    _last_poll_started[account_id] = time.monotonic()
    recovery_check = hold is not None and hold.awaiting_check(now)

    fetch_started_at = utcnow()
    status, payload = await _fetch_usage(origin, key)
    if status in (401, 403):
        await apply_member_hold(
            account_id,
            generation=generation,
            hold_version=hold_version,
            reason=MemberHoldReason.AUTH,
            recovery=recovery_check,
        )
        logger.warning("codex-lb member usage poll rejected the key account_id=%s status=%s", account_id, status)
        return MemberPollResult(usage_written=False, fetch_succeeded=False)
    if payload is None:
        logger.warning("codex-lb member usage poll failed account_id=%s status=%s", account_id, status)
        return MemberPollResult(usage_written=False, fetch_succeeded=False)

    now = time.time()
    stored = await _store_windows(
        account_id,
        generation=generation,
        windows=member_usage_windows(payload, now=now),
        recorded_at=fetch_started_at,
        hold_effect=_snapshot_hold_effect(payload, now=now, hold_version=hold_version, recovery=recovery_check),
    )
    if key_limit_recheck:
        logger.info("codex-lb member key limit rechecked account_id=%s stored=%s", account_id, stored.value)
    if stored is _Stored.KEY_REPLACED:
        # The key was replaced while the poll ran: its result belongs to the old key.
        return MemberPollResult(usage_written=False, fetch_succeeded=False)
    return MemberPollResult(usage_written=stored is _Stored.ACCEPTED, fetch_succeeded=True)


def member_usage_windows(payload: Mapping[str, object], *, now: float) -> list[UsageWindowWrite]:
    """Usage rows from a member ``/v1/usage`` payload.

    Per window, the key's own ``api_key_limit`` entry wins over the peer's
    ``aggregate``; only credit limits without a model filter count, and an
    entry with no capacity or no future reset is skipped.
    """
    own = _credit_limits(payload.get("limits"), source=_OWN_SOURCE, now=now)
    aggregate = _credit_limits(payload.get("upstream_limits"), source=_AGGREGATE_SOURCE, now=now)
    received_at = utcnow()
    rows: list[UsageWindowWrite] = []
    for window in _POLL_WINDOWS:
        limit = own.get(window) or aggregate.get(window)
        if limit is None:
            continue
        rows.append(
            UsageWindowWrite(
                window=window,
                used_percent=limit.used_percent,
                reset_at=limit.reset_at,
                reset_at_is_absolute=True,
                window_minutes=_WINDOW_MINUTES[window],
                response_received_at=received_at,
                capacity_credits=limit.max_value,
            )
        )
    return rows


def _credit_limits(raw: object, *, source: str, now: float) -> dict[str, _CreditLimit]:
    limits: dict[str, _CreditLimit] = {}
    for entry in _entries(raw):
        window = _WINDOWS.get(str(entry.get("limit_window")))
        if window is None or entry.get("source") != source:
            continue
        limit = _valid_credit_limit(entry, window=window, now=now)
        if limit is not None:
            limits.setdefault(limit.window, limit)
    return limits


def _entries(raw: object) -> Iterable[Mapping[str, object]]:
    if not isinstance(raw, list):
        return ()
    return [entry for entry in raw if isinstance(entry, Mapping)]


def _valid_credit_limit(entry: Mapping[str, object], *, window: str, now: float) -> _CreditLimit | None:
    if entry.get("limit_type") != "credits" or entry.get("model_filter") is not None:
        return None
    max_value = _number(entry.get("max_value"))
    current = _number(entry.get("current_value"))
    reset_at = _epoch(entry.get("reset_at"))
    if max_value is None or max_value <= 0 or current is None or reset_at is None or reset_at <= now:
        return None
    current = min(max(current, 0.0), max_value)
    return _CreditLimit(
        window=window,
        used_percent=current / max_value * 100.0,
        reset_at=reset_at,
        max_value=max_value,
    )


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _epoch(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        epoch = parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    if parsed.tzinfo is None:
        return None
    return int(epoch)


async def _fetch_usage(origin: str, key: str) -> tuple[int, Mapping[str, object] | None]:
    """(status, JSON object) of ``GET <origin>/v1/usage``; the body of a failure is never read."""
    version = await get_codex_version_cache().get_version()
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "originator": "codex_cli_rs",
        "User-Agent": build_codex_user_agent(version),
    }
    try:
        async with lease_http_session() as session:
            async with session.get(f"{origin}/v1/usage", headers=headers, **member_http_kwargs()) as response:
                if response.status != 200:
                    return response.status, None
                data = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as exc:
        logger.warning("codex-lb member usage poll transport error origin=%s error=%s", origin, type(exc).__name__)
        return 0, None
    return 200, data if isinstance(data, Mapping) else None


@dataclass(frozen=True, slots=True)
class _SnapshotHoldEffect:
    hold_version: int
    recovery: bool
    key_limit_until: int | None
    positive: bool


def _snapshot_hold_effect(
    payload: Mapping[str, object], *, now: float, hold_version: int, recovery: bool
) -> _SnapshotHoldEffect:
    deadlines = []
    seen = unknown = False
    for entry in _entries(payload.get("limits")):
        if entry.get("source") != _OWN_SOURCE or entry.get("model_filter") is not None:
            continue
        seen = True
        remaining = _number(entry.get("remaining_value"))
        if remaining is None:
            unknown = True
        elif remaining <= 0:
            deadlines.append(key_limit_deadline(_epoch(entry.get("reset_at")), now=now))
    return _SnapshotHoldEffect(
        hold_version=hold_version,
        recovery=recovery,
        key_limit_until=max(deadlines, default=None),
        positive=seen and not unknown and not deadlines,
    )


async def _store_windows(
    account_id: str,
    *,
    generation: int,
    windows: list[UsageWindowWrite],
    recorded_at: datetime,
    hold_effect: _SnapshotHoldEffect | None = None,
) -> _Stored:
    """Store one poll snapshot unless the key generation moved on or a newer snapshot is stored.

    Every snapshot writes one row per poll window, all stamped with the poll's
    start: a reported window as usual, an omitted one as an *unknown* marker
    (no ``capacity_credits``), so it reads as unknown at once while history
    stays. Under the generation lock a snapshot that started no later than the
    stored one is dropped, so concurrent polls on two replicas cannot reverse
    each other.
    """
    reported = {row.window for row in windows}
    rows = [
        *windows,
        *(
            UsageWindowWrite(window=window, used_percent=0.0, window_minutes=_WINDOW_MINUTES[window])
            for window in _POLL_WINDOWS
            if window not in reported
        ),
    ]
    async with sqlite_writer_section(), get_background_session() as session:
        if await lock_member_key_generation(session, account_id) != generation:
            await session.rollback()
            return _Stored.KEY_REPLACED
        latest = await session.scalar(
            select(func.max(UsageHistory.recorded_at)).where(UsageHistory.account_id == account_id)
        )
        if latest is not None and latest >= recorded_at:
            await session.rollback()
            return _Stored.SUPERSEDED
        session.add_all(_account_snapshot_entries(account_id, rows, recorded_at=recorded_at))
        hold_changed = hold_effect is not None and await _apply_snapshot_hold(session, account_id, hold_effect)
        await session.commit()
    if hold_changed:
        await _invalidate_member_routing(account_id)
    else:
        get_account_selection_cache().invalidate()
    return _Stored.ACCEPTED if windows else _Stored.ACCEPTED_UNKNOWN


async def _apply_snapshot_hold(session: AsyncSession, account_id: str, effect: _SnapshotHoldEffect) -> bool:
    """Reconcile the accepted poll under the generation lock, after the snapshot ordering check."""
    member = await session.scalar(
        select(Account).where(Account.id == account_id).execution_options(populate_existing=True)
    )
    if member is None:
        return False
    now = int(time.time())
    current = member_hold(member)
    # The snapshot ordering check proves this poll is the newest poll and the age of poll holds only.
    from_poll = current is not None and current.version == member.member_hold_poll_version
    remaining = current
    # Only clearing the auth hold this recovery check was admitted for needs that exact hold.
    if (
        current is not None
        and effect.recovery
        and member.member_hold_version == effect.hold_version
        and current.awaiting_check(now)
    ):
        remaining = None
    elif current is not None and current.reason is MemberHoldReason.KEY_LIMIT and from_poll and effect.positive:
        remaining = None
    target: tuple[str, int | None, int] | None = (
        None if remaining is None else (remaining.reason.value, remaining.until, remaining.level)
    )
    if effect.key_limit_until is not None:
        computed = _next_hold(
            remaining, reason=MemberHoldReason.KEY_LIMIT, until=effect.key_limit_until, now=now, recovery=False
        )
        if computed is not None:
            target = (MemberHoldReason.KEY_LIMIT.value, *computed)
    stored = None if current is None else (current.reason.value, current.until, current.level)
    if target == stored:
        return False
    member.member_hold_reason, member.member_hold_until, member.member_hold_level = target or (None, None, 0)
    member.member_hold_version += 1
    # Provenance follows the resulting key limit: this poll's, unless a request/catalog key limit is still active.
    other_limit = (
        remaining is not None
        and remaining.reason is MemberHoldReason.KEY_LIMIT
        and remaining.is_active(now)
        and not from_poll
    )
    poll_limit = target is not None and target[0] == MemberHoldReason.KEY_LIMIT.value and not other_limit
    member.member_hold_poll_version = member.member_hold_version if poll_limit else None
    return True


def is_unknown_member_window(entry: UsageHistory) -> bool:
    """A member row the poll wrote for an omitted window: usage unknown, never 0 %."""
    return entry.capacity_credits is None


def without_unknown_member_windows(usage: dict[str, UsageHistory], member_ids: set[str]) -> dict[str, UsageHistory]:
    """Latest-row map minus members whose latest row for this window is an unknown marker."""
    return {
        account_id: entry
        for account_id, entry in usage.items()
        if account_id not in member_ids or not is_unknown_member_window(entry)
    }
