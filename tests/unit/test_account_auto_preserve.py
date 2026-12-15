from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

import app.modules.accounts.auto_preserve_scheduler as auto_preserve_scheduler
from app.modules.accounts.auto_preserve import (
    AUTO_PRESERVE_FAULT_CLASSES,
    AUTO_PRESERVE_MIN_FAULT_RATE_PERCENT,
    AUTO_PRESERVE_MIN_FAULTS,
    auto_preserve_window_start,
    evaluate_auto_preserve,
)
from app.modules.accounts.auto_preserve_scheduler import AccountAutoPreserveScheduler
from app.modules.request_logs.error_summary import (
    ERROR_ALERT_MIN_COUNT,
    ERROR_ALERT_MIN_RATE_PERCENT,
    AccountErrorSummaryData,
    ErrorClassCount,
)

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 17, 12, 0, 0)


def _class(error_class: str, *codes: tuple[str, int]) -> ErrorClassCount:
    ordered = tuple(sorted(codes, key=lambda item: (-item[1], item[0])))
    return ErrorClassCount(
        error_class=error_class,
        count=sum(count for _code, count in codes),
        top_codes=tuple(code for code, _count in ordered[:3]),
        code_counts=ordered,
    )


def _summary(request_count: int, *classes: ErrorClassCount) -> AccountErrorSummaryData:
    error_count = sum(item.count for item in classes)
    return AccountErrorSummaryData(
        account_id="acc",
        kind="codex_lb",
        request_count=request_count,
        error_count=error_count,
        cancelled_count=0,
        error_rate=error_count / request_count if request_count else 0.0,
        last_error_at=None,
        last_error_code=None,
        classes=classes,
    )


def test_thresholds_share_the_chip_alert_floor() -> None:
    assert AUTO_PRESERVE_MIN_FAULTS == ERROR_ALERT_MIN_COUNT == 20
    assert AUTO_PRESERVE_MIN_FAULT_RATE_PERCENT == ERROR_ALERT_MIN_RATE_PERCENT == 10
    assert AUTO_PRESERVE_FAULT_CLASSES == {"auth", "overloaded", "server_error", "stream_broken"}


@pytest.mark.parametrize(
    ("faults", "attempts", "triggered"),
    [
        (19, 100, False),  # 19 faults, 19%: below the count floor
        (20, 100, True),  # 20 faults, 20%
        (20, 200, True),  # exactly 10%
        (20, 201, False),  # 9.95%
        (20, 202, False),  # 9.9%
        (21, 210, True),  # exactly 10% again
        (0, 0, False),
    ],
)
def test_threshold_boundaries(faults: int, attempts: int, triggered: bool) -> None:
    classes = (_class("overloaded", ("server_is_overloaded", faults)),) if faults else ()
    verdict = evaluate_auto_preserve(_summary(attempts, *classes))
    assert verdict.fault_count == faults
    assert verdict.attempt_count == attempts
    assert verdict.triggered is triggered


@pytest.mark.parametrize(
    "excluded_class",
    ["rate_limit", "quota", "member_capacity", "continuity", "policy", "other"],
)
def test_non_fault_classes_do_not_count(excluded_class: str) -> None:
    summary = _summary(
        100,
        _class(excluded_class, ("some_code", 60)),
        _class("server_error", ("server_error", 19)),
    )
    verdict = evaluate_auto_preserve(summary)
    assert verdict.fault_count == 19
    # Excluded errors stay in the attempt denominator.
    assert verdict.attempt_count == 100
    assert verdict.triggered is False


def test_all_fault_classes_sum_and_top_codes_merge_across_classes() -> None:
    summary = _summary(
        200,
        _class("overloaded", ("server_is_overloaded", 9)),
        _class("auth", ("invalid_api_key", 5), ("member_auth_rejected", 1)),
        _class("server_error", ("server_error", 3)),
        _class("stream_broken", ("stream_incomplete", 2)),
        _class("rate_limit", ("usage_limit_reached", 50)),
    )
    verdict = evaluate_auto_preserve(summary)
    assert verdict.fault_count == 20
    assert verdict.triggered is True
    assert verdict.top_codes == ("server_is_overloaded", "invalid_api_key", "server_error")


def test_window_starts_at_the_later_of_24h_and_armed_at() -> None:
    assert auto_preserve_window_start(_NOW, None) == _NOW - timedelta(hours=24)
    old_arm = _NOW - timedelta(days=3)
    assert auto_preserve_window_start(_NOW, old_arm) == _NOW - timedelta(hours=24)
    recent_arm = _NOW - timedelta(minutes=5)
    assert auto_preserve_window_start(_NOW, recent_arm) == recent_arm


class _GateLeader:
    def __init__(self, *, leader: bool) -> None:
        self.leader = leader
        self.calls = 0

    async def run_if_leader(self, fn: Callable[[], Awaitable[object]]) -> object | None:
        self.calls += 1
        if not self.leader:
            return None
        return await fn()


def test_builder_uses_constant_interval() -> None:
    scheduler = auto_preserve_scheduler.build_account_auto_preserve_scheduler()
    assert scheduler.interval_seconds == auto_preserve_scheduler.AUTO_PRESERVE_INTERVAL_SECONDS == 60


@pytest.mark.asyncio
async def test_pass_runs_only_on_the_leader(monkeypatch) -> None:
    run_pass = AsyncMock(return_value=0)
    monkeypatch.setattr(auto_preserve_scheduler, "run_auto_preserve_pass", run_pass)

    follower = _GateLeader(leader=False)
    monkeypatch.setattr(auto_preserve_scheduler, "_get_leader_election", lambda: follower)
    await AccountAutoPreserveScheduler(interval_seconds=1)._evaluate_once()
    run_pass.assert_not_awaited()
    assert follower.calls == 1

    leader = _GateLeader(leader=True)
    monkeypatch.setattr(auto_preserve_scheduler, "_get_leader_election", lambda: leader)
    await AccountAutoPreserveScheduler(interval_seconds=1)._evaluate_once()
    run_pass.assert_awaited_once()


@pytest.mark.asyncio
async def test_pass_errors_are_swallowed(monkeypatch) -> None:
    monkeypatch.setattr(auto_preserve_scheduler, "_get_leader_election", lambda: _GateLeader(leader=True))
    run_pass = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(auto_preserve_scheduler, "run_auto_preserve_pass", run_pass)

    await AccountAutoPreserveScheduler(interval_seconds=1)._evaluate_once()

    run_pass.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_evaluates_immediately_and_stop_cancels(monkeypatch) -> None:
    monkeypatch.setattr(auto_preserve_scheduler, "_get_leader_election", lambda: _GateLeader(leader=True))
    evaluated = asyncio.Event()

    async def _run_pass() -> int:
        evaluated.set()
        return 0

    monkeypatch.setattr(auto_preserve_scheduler, "run_auto_preserve_pass", _run_pass)
    scheduler = AccountAutoPreserveScheduler(interval_seconds=3600)
    await scheduler.start()
    await asyncio.wait_for(evaluated.wait(), timeout=5)
    await scheduler.stop()
    assert scheduler._task is None
