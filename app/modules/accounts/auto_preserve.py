"""Automatic ``preserve`` for accounts whose own faults stay high.

A leader-only pass (``AccountAutoPreserveScheduler``) evaluates every visible
account with ``auto_preserve_enabled`` whose routing policy is not already
``preserve``. It reads the account's raw request-log attempts in
``[max(now - 24h, auto_preserve_armed_at), now)`` through the shared 24h error
summary (same row, cancellation and classification rules as the dashboard) and
switches the account to ``preserve`` when its own faults reach the alert floor.

Return is manual only: the pass never restores a policy. Operator writes
(routing policy, toggle) clear the marker and re-arm, see
``AccountsRepository.update_routing_policy``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from app.core.utils.time import utcnow
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository, AutoPreserveCandidate
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.request_logs.error_summary import (
    ERROR_ALERT_MIN_COUNT,
    ERROR_ALERT_MIN_RATE_PERCENT,
    ERROR_SUMMARY_WINDOW,
    AccountErrorSummaryData,
    load_account_error_summary,
    ordered_code_counts,
)

logger = logging.getLogger(__name__)

# Faults of the account (or member) itself. Not counted: ``rate_limit``,
# ``quota`` and ``member_capacity`` (capacity, handled by holds and quota
# routing), ``continuity`` and ``policy`` (request-bound), ``other``
# (unclassified), and cancelled rows (never attempts).
AUTO_PRESERVE_FAULT_CLASSES = frozenset({"auth", "overloaded", "server_error", "stream_broken"})
AUTO_PRESERVE_MIN_FAULTS = ERROR_ALERT_MIN_COUNT
AUTO_PRESERVE_MIN_FAULT_RATE_PERCENT = ERROR_ALERT_MIN_RATE_PERCENT
AUTO_PRESERVE_TOP_CODES = 3


@dataclass(frozen=True, slots=True)
class AutoPreserveVerdict:
    fault_count: int
    attempt_count: int
    top_codes: tuple[str, ...]
    triggered: bool


def evaluate_auto_preserve(summary: AccountErrorSummaryData) -> AutoPreserveVerdict:
    """Count own faults over non-cancelled attempts and apply the exact-integer floor."""
    code_counts: dict[str, int] = {}
    fault_count = 0
    for item in summary.classes:
        if item.error_class not in AUTO_PRESERVE_FAULT_CLASSES:
            continue
        fault_count += item.count
        for code, count in item.code_counts:
            code_counts[code] = code_counts.get(code, 0) + count
    attempt_count = summary.request_count
    triggered = (
        fault_count >= AUTO_PRESERVE_MIN_FAULTS
        and attempt_count > 0
        and fault_count * 100 >= attempt_count * AUTO_PRESERVE_MIN_FAULT_RATE_PERCENT
    )
    top_codes = tuple(code for code, _count in ordered_code_counts(code_counts)[:AUTO_PRESERVE_TOP_CODES])
    return AutoPreserveVerdict(
        fault_count=fault_count,
        attempt_count=attempt_count,
        top_codes=top_codes,
        triggered=triggered,
    )


def auto_preserve_window_start(now: datetime, armed_at: datetime | None) -> datetime:
    since = now - ERROR_SUMMARY_WINDOW
    if armed_at is not None and armed_at > since:
        return armed_at
    return since


async def _evaluate_candidate(
    repo: AccountsRepository,
    candidate: AutoPreserveCandidate,
    now: datetime,
) -> bool:
    summary = await load_account_error_summary(
        repo.session,
        account_id=candidate.account_id,
        kind=candidate.kind,
        since=auto_preserve_window_start(now, candidate.armed_at),
        until=now,
    )
    verdict = evaluate_auto_preserve(summary)
    if not verdict.triggered:
        return False
    switched = await repo.mark_auto_preserved(
        candidate,
        preserved_at=now,
        fault_count=verdict.fault_count,
        attempt_count=verdict.attempt_count,
        top_codes=",".join(verdict.top_codes) or None,
    )
    if switched:
        logger.warning(
            "Auto-preserve: account switched to preserve account_id=%s kind=%s previous_policy=%s "
            "faults=%d attempts=%d top_codes=%s",
            candidate.account_id,
            candidate.kind,
            candidate.routing_policy,
            verdict.fault_count,
            verdict.attempt_count,
            ",".join(verdict.top_codes) or "-",
        )
    return switched


async def run_auto_preserve_pass(*, now: datetime | None = None) -> int:
    """Evaluate every candidate once; returns how many accounts were switched."""
    evaluated_at = now or utcnow()
    switched = 0
    async with get_background_session() as session:
        repo = AccountsRepository(session)
        candidates = await repo.list_auto_preserve_candidates()
        for candidate in candidates:
            try:
                if await _evaluate_candidate(repo, candidate, evaluated_at):
                    switched += 1
            except Exception:
                await session.rollback()
                logger.exception("Auto-preserve evaluation failed account_id=%s", candidate.account_id)
    if switched:
        get_account_selection_cache().invalidate()
    return switched
