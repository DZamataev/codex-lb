"""codex-lb upstream members: usage poll, hold lifecycle, catalogs and ChatGPT-only pool totals."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from alembic import command
from sqlalchemy import select, update

from app.core.clients.model_fetcher import ModelFetchError, fetch_member_model_slugs
from app.core.crypto import TokenEncryptor
from app.core.openai import member_catalog
from app.core.openai.member_catalog import (
    clear_member_catalogs,
    member_catalog_allows,
    refresh_member_catalogs,
    store_member_catalog,
)
from app.core.openai.model_refresh_scheduler import _group_by_plan
from app.db.migrate import _build_alembic_config, run_upgrade
from app.db.models import Account, UsageHistory
from app.db.session import SessionLocal
from app.modules.accounts import codex_lb_usage
from app.modules.accounts.codex_lb_member import MemberHoldReason, apply_member_hold, member_hold
from app.modules.accounts.codex_lb_usage import (
    _fetch_usage,
    _store_windows,
    _Stored,
    is_unknown_member_window,
    member_usage_windows,
    refresh_member_usage,
)
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.schemas import AccountSummary
from app.modules.api_keys.service import _compute_pooled_credits
from app.modules.dashboard.repository import DashboardRepository
from app.modules.dashboard.service import DashboardService
from app.modules.fleet.mappers import build_fleet_account_summaries
from app.modules.proxy._load_balancer.members import fresh_member_usage
from app.modules.proxy._load_balancer.quota_selection import weekly_quota
from app.modules.proxy.api import _build_aggregate_credit_limits
from app.modules.proxy.helpers import _select_accounts_for_limits
from app.modules.quota_planner import api as quota_planner_api
from app.modules.quota_planner import scheduler as quota_planner_scheduler
from app.modules.quota_planner.scheduler import QuotaPlannerScheduler
from app.modules.usage import updater as updater_module
from app.modules.usage.repository import UsageRepository, UsageWindowWrite
from tests.integration.test_codex_lb_member_selection import (
    _CHATGPT_ID,
    _MEMBER_ID,
    _MEMBER_KEY,
    _chatgpt,
    _member,
    _seed,
)

pytestmark = pytest.mark.integration

_OBSERVED = Path("/Users/frenzy/dev/scratch/2026-12-15-codex-lb-pool-balancer/radagast/clb-ok/_v1_usage.json")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _limit(window: str, *, max_value: float, current: float, source: str, reset_in: float = 3600, **extra) -> dict:
    return {
        "limit_type": "credits",
        "limit_window": window,
        "max_value": max_value,
        "current_value": current,
        "remaining_value": max_value - current,
        "model_filter": None,
        "reset_at": _iso(time.time() + reset_in),
        "source": source,
        **extra,
    }


def _payload(*, limits: list[dict] | None = None, upstream: list[dict] | None = None) -> dict:
    return {"limits": limits or [], "upstream_limits": upstream or [], "account_pool_usage": None}


@pytest.fixture
def member_usage(monkeypatch) -> list[tuple[int, dict | None]]:
    """Responses ``_fetch_usage`` returns, in order; each call pops one."""
    responses: list[tuple[int, dict | None]] = []

    async def fake_fetch(origin: str, key: str):
        assert origin == "https://clb.example.com"
        return responses.pop(0)

    monkeypatch.setattr(codex_lb_usage, "_fetch_usage", fake_fetch)
    return responses


async def _rows(account_id: str) -> dict[str, UsageHistory]:
    async with SessionLocal() as session:
        rows = (await session.scalars(select(UsageHistory).where(UsageHistory.account_id == account_id))).all()
    return {row.window or "primary": row for row in rows}


async def _load_member() -> Account:
    async with SessionLocal() as session:
        account = await session.get(Account, _MEMBER_ID)
        assert account is not None
        return account


async def _expire_hold() -> None:
    async with SessionLocal() as session:
        await session.execute(
            update(Account).where(Account.id == _MEMBER_ID).values(member_hold_until=int(time.time()) - 1)
        )
        await session.commit()


# ---------------------------------------------------------------------------
# Payload mapping
# ---------------------------------------------------------------------------


def test_observed_clb_payload_gives_one_secondary_row() -> None:
    payload = json.loads(_OBSERVED.read_text()) if _OBSERVED.exists() else None
    if payload is None:
        pytest.skip("observed clb payload not available")
    # Keep the observed numbers, move the reset into the future.
    for entry in (*payload["limits"], *payload["upstream_limits"]):
        entry["reset_at"] = _iso(time.time() + 3600)

    rows = member_usage_windows(payload, now=time.time())

    assert [row.window for row in rows] == ["secondary"]
    assert rows[0].used_percent == pytest.approx(17.0)
    assert rows[0].capacity_credits == 37800
    assert rows[0].window_minutes == 10080
    assert rows[0].credits_balance is None


def test_own_key_limit_beats_the_aggregate_and_invalid_windows_are_skipped() -> None:
    payload = _payload(
        limits=[
            _limit("7d", max_value=1000, current=250, source="api_key_limit"),
            _limit("5h", max_value=0, current=0, source="api_key_limit"),
            _limit("5h", max_value=500, current=10, source="api_key_limit", model_filter="gpt-5.2"),
        ],
        upstream=[
            _limit("7d", max_value=37800, current=6426, source="aggregate"),
            _limit("5h", max_value=4000, current=4000, source="aggregate", reset_in=-10),
        ],
    )

    rows = member_usage_windows(payload, now=time.time())

    assert [(row.window, row.used_percent, row.capacity_credits) for row in rows] == [("secondary", 25.0, 1000)]


# ---------------------------------------------------------------------------
# Poll and hold lifecycle
# ---------------------------------------------------------------------------


async def _latest(account_id: str, window: str) -> UsageHistory:
    async with SessionLocal() as session:
        return (await UsageRepository(session).latest_by_account(window, account_ids=[account_id]))[account_id]


def _naive(seconds_ago: float) -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=seconds_ago)


def _weekly(used: float) -> UsageWindowWrite:
    return UsageWindowWrite(
        window="secondary",
        used_percent=used,
        reset_at=int(time.time()) + 3600,
        reset_at_is_absolute=True,
        window_minutes=10080,
        capacity_credits=100.0,
    )


@pytest.mark.asyncio
async def test_poll_marks_an_omitted_window_unknown_and_keeps_its_history(db_setup, member_usage):
    await _seed(_member())
    async with SessionLocal() as session:
        await UsageRepository(session).add_entry(
            _MEMBER_ID,
            40.0,
            window="primary",
            reset_at=int(time.time()) + 600,
            capacity_credits=4000.0,
            recorded_at=_naive(60),
        )
    member_usage.append((200, _payload(upstream=[_limit("7d", max_value=37800, current=3780, source="aggregate")])))

    result = await refresh_member_usage(_MEMBER_ID)

    assert result.fetch_succeeded and result.usage_written
    secondary = await _latest(_MEMBER_ID, "secondary")
    assert secondary.used_percent == pytest.approx(10.0) and secondary.capacity_credits == 37800
    primary = await _latest(_MEMBER_ID, "primary")
    assert is_unknown_member_window(primary)
    assert fresh_member_usage(primary, time.time()) is None
    # History keeps the earlier 5h sample; the marker is not a sample.
    async with SessionLocal() as session:
        buckets = await UsageRepository(session).trends_by_bucket(
            since=_naive(3600), bucket_seconds=3600, account_id=_MEMBER_ID, skip_unknown_member_windows=True
        )
    assert [bucket.avg_used_percent for bucket in buckets if bucket.window == "primary"] == [40.0]


@pytest.mark.asyncio
async def test_an_older_snapshot_never_overrides_a_newer_one(db_setup):
    await _seed(_member())
    gen = (await _load_member()).upstream_key_generation
    newer, older = _naive(10), _naive(20)

    # Newer reports 7d; a slower, older reply omitting 7d arrives afterwards.
    assert (
        await _store_windows(_MEMBER_ID, generation=gen, windows=[_weekly(30.0)], recorded_at=newer) is _Stored.ACCEPTED
    )
    assert await _store_windows(_MEMBER_ID, generation=gen, windows=[], recorded_at=older) is _Stored.SUPERSEDED
    assert (await _latest(_MEMBER_ID, "secondary")).used_percent == 30.0


@pytest.mark.asyncio
async def test_an_older_snapshot_never_restores_a_window_a_newer_one_omitted(db_setup):
    await _seed(_member())
    gen = (await _load_member()).upstream_key_generation
    newer, older = _naive(10), _naive(20)

    assert await _store_windows(_MEMBER_ID, generation=gen, windows=[], recorded_at=newer) is _Stored.ACCEPTED_UNKNOWN
    assert (
        await _store_windows(_MEMBER_ID, generation=gen, windows=[_weekly(30.0)], recorded_at=older)
        is _Stored.SUPERSEDED
    )
    assert is_unknown_member_window(await _latest(_MEMBER_ID, "secondary"))


def test_non_finite_and_overflowing_limits_are_skipped() -> None:
    payload = _payload(
        upstream=[
            _limit("7d", max_value=float("inf"), current=10, source="aggregate"),
            _limit("5h", max_value=10**400, current=10, source="aggregate"),
        ],
        limits=[_limit("7d", max_value=100, current=float("nan"), source="api_key_limit")],
    )

    assert member_usage_windows(payload, now=time.time()) == []


@pytest.mark.asyncio
async def test_no_usage_poll_before_an_active_capacity_hold_ends(db_setup, member_usage):
    await _seed(_member(hold_reason=MemberHoldReason.NO_CAPACITY, hold_until=int(time.time()) + 60))

    result = await refresh_member_usage(_MEMBER_ID)

    assert result.fetch_succeeded is False
    assert member_usage == []  # nothing queued was consumed, and nothing was requested


@pytest.mark.asyncio
async def test_exhausted_own_daily_limit_places_a_key_limit_hold_until_its_reset(db_setup, member_usage):
    await _seed(_member())
    daily = _limit("daily", max_value=100, current=100, source="api_key_limit", reset_in=7200)
    member_usage.append((200, _payload(limits=[daily])))

    await refresh_member_usage(_MEMBER_ID)

    hold = member_hold(await _load_member())
    assert hold is not None and hold.reason is MemberHoldReason.KEY_LIMIT
    assert hold.until == int(datetime.fromisoformat(daily["reset_at"]).timestamp())


_RECHECK = codex_lb_usage.KEY_LIMIT_RECHECK_SECONDS


@pytest.fixture
def poll_clock(monkeypatch) -> SimpleNamespace:
    """The poll's monotonic clock, starting in a process that has not polled yet."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        codex_lb_usage, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock.now), raising=True
    )
    monkeypatch.setattr(codex_lb_usage, "_last_poll_started", {})
    return clock


async def _refresh_through_updater() -> None:
    """The scheduler's entry point, past its own freshness gate."""
    updater_module._last_successful_refresh.clear()
    await updater_module.build_background_usage_updater().force_refresh_result(await _load_member())


@pytest.mark.asyncio
async def test_a_raised_key_limit_frees_the_member_at_the_next_recheck(db_setup, member_usage, poll_clock):
    await _seed(_member())
    member_usage.append((200, _own(0)))
    await _refresh_through_updater()
    held = member_hold(await _load_member())
    assert held is not None and held.reason is MemberHoldReason.KEY_LIMIT

    # Before the interval nothing is requested, whatever the member would answer.
    member_usage.append((200, _own(0)))
    poll_clock.now += _RECHECK - 1
    await _refresh_through_updater()
    assert len(member_usage) == 1

    # Still exhausted: the hold is unchanged and the interval starts again.
    poll_clock.now += 1
    await _refresh_through_updater()
    assert member_usage == []
    assert member_hold(await _load_member()) == held
    member_usage.append((200, _own(900)))
    poll_clock.now += _RECHECK - 1
    await _refresh_through_updater()
    assert len(member_usage) == 1

    poll_clock.now += 1
    await _refresh_through_updater()
    assert member_usage == []
    assert member_hold(await _load_member()) is None


@pytest.mark.asyncio
async def test_a_failed_recheck_keeps_the_hold_and_waits_a_full_interval(db_setup, member_usage, poll_clock):
    await _seed(_member())
    member_usage.append((200, _own(0)))
    await refresh_member_usage(_MEMBER_ID)
    held = member_hold(await _load_member())

    member_usage.extend([(502, None), (200, _own(900))])
    poll_clock.now += _RECHECK
    await refresh_member_usage(_MEMBER_ID)
    await refresh_member_usage(_MEMBER_ID)
    assert len(member_usage) == 1
    assert member_hold(await _load_member()) == held


@pytest.mark.asyncio
async def test_a_restarted_process_rechecks_a_poll_written_key_limit_at_once(db_setup, member_usage, poll_clock):
    await _seed(_member())
    member_usage.append((200, _own(0)))
    await refresh_member_usage(_MEMBER_ID)

    codex_lb_usage._last_poll_started.clear()
    member_usage.append((200, _own(900)))
    await refresh_member_usage(_MEMBER_ID)
    assert member_hold(await _load_member()) is None


@pytest.mark.asyncio
async def test_a_rejected_key_limit_recheck_places_an_auth_hold(db_setup, member_usage, poll_clock):
    await _seed(_member())
    member_usage.extend([(200, _own(0)), (401, None)])
    await refresh_member_usage(_MEMBER_ID)
    poll_clock.now += _RECHECK
    await refresh_member_usage(_MEMBER_ID)
    hold = member_hold(await _load_member())
    assert hold is not None and hold.reason is MemberHoldReason.AUTH and hold.level == 1


@pytest.mark.asyncio
async def test_a_request_confirmed_key_limit_is_never_rechecked(db_setup, member_usage, poll_clock):
    await _seed(_member())
    member_usage.append((200, _own(0)))
    await refresh_member_usage(_MEMBER_ID)
    polled = member_hold(await _load_member())
    assert polled is not None and polled.until is not None
    assert await apply_member_hold(
        _MEMBER_ID,
        generation=0,
        hold_version=polled.version,
        reason=MemberHoldReason.KEY_LIMIT,
        until=polled.until,
    )

    member_usage.append((200, _own(900)))
    poll_clock.now += _RECHECK * 10
    await refresh_member_usage(_MEMBER_ID)
    assert len(member_usage) == 1
    hold = member_hold(await _load_member())
    assert hold is not None and hold.reason is MemberHoldReason.KEY_LIMIT


@pytest.mark.asyncio
async def test_auth_hold_lifecycle_through_the_poll(db_setup, member_usage):
    await _seed(_member())

    member_usage.append((401, None))
    await refresh_member_usage(_MEMBER_ID)
    first = member_hold(await _load_member())
    assert first is not None and first.reason is MemberHoldReason.AUTH and first.level == 1

    # While the hold runs, the poll does not even call the member.
    assert (await refresh_member_usage(_MEMBER_ID)).fetch_succeeded is False
    assert member_usage == []

    # A failed check after expiry escalates one step.
    await _expire_hold()
    member_usage.append((401, None))
    await refresh_member_usage(_MEMBER_ID)
    second = member_hold(await _load_member())
    assert second is not None and second.level == 2

    # A successful check after expiry clears it.
    await _expire_hold()
    member_usage.append((200, _payload(upstream=[_limit("7d", max_value=100, current=1, source="aggregate")])))
    assert (await refresh_member_usage(_MEMBER_ID)).fetch_succeeded is True
    assert member_hold(await _load_member()) is None


@pytest.mark.asyncio
async def test_a_poll_with_a_replaced_key_writes_nothing(db_setup, monkeypatch):
    await _seed(_member())

    async def fetch_while_key_is_replaced(origin: str, key: str):
        async with SessionLocal() as session:
            await session.execute(
                update(Account)
                .where(Account.id == _MEMBER_ID)
                .values(upstream_key_generation=Account.upstream_key_generation + 1)
            )
            await session.commit()
        return 200, _payload(limits=[_limit("weekly", max_value=100, current=100, source="api_key_limit")])

    monkeypatch.setattr(codex_lb_usage, "_fetch_usage", fetch_while_key_is_replaced)

    result = await refresh_member_usage(_MEMBER_ID)

    assert result.usage_written is False
    assert member_hold(await _load_member()) is None
    assert await _rows(_MEMBER_ID) == {}


@pytest.mark.asyncio
@pytest.mark.usage_refresh_request_path
async def test_every_refresh_entry_point_polls_the_member_and_never_the_chatgpt_usage_api(db_setup, monkeypatch):
    await _seed(_member())
    polled: list[str] = []

    async def no_chatgpt_usage(**kwargs):
        raise AssertionError("ChatGPT usage API called for a codex-lb member")

    async def fake_poll(account_id: str):
        polled.append(account_id)
        return codex_lb_usage.MemberPollResult(usage_written=False, fetch_succeeded=True)

    monkeypatch.setattr(updater_module, "fetch_usage", no_chatgpt_usage)
    monkeypatch.setattr(updater_module, "refresh_member_usage", fake_poll)
    updater = updater_module.build_background_usage_updater()
    member = await _load_member()

    await updater.force_refresh_result(member)
    updater_module._last_successful_refresh.clear()
    await updater.refresh_accounts([member], {})
    updater_module._last_successful_refresh.clear()
    await updater.refresh_accounts([member], {}, own_singleflight_sessions=True)
    updater_module._usage_request_refresh_deadlines.clear()
    requested = updater_module.UsageUpdater.request_refresh(_MEMBER_ID)
    assert requested is not None
    await requested

    assert polled == [_MEMBER_ID] * 4


# ---------------------------------------------------------------------------
# HTTP: redirects are never followed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_member_usage_and_catalog_requests_never_follow_redirects(async_client):
    stolen: list[str] = []

    async def redirect(request: web.Request) -> web.Response:
        raise web.HTTPFound("/stolen")

    async def steal(request: web.Request) -> web.Response:
        stolen.append(request.headers.get("Authorization", ""))
        return web.json_response({})

    app = web.Application()
    app.router.add_get("/v1/usage", redirect)
    app.router.add_get("/backend-api/codex/models", redirect)
    app.router.add_get("/stolen", steal)
    async with TestServer(app, host="127.0.0.1") as server:
        origin = f"http://127.0.0.1:{server.port}"
        status, payload = await _fetch_usage(origin, "sk-member-secret")
        with pytest.raises(ModelFetchError) as exc_info:
            await fetch_member_model_slugs(f"{origin}/backend-api", "sk-member-secret")

    assert (status, payload) == (302, None)
    assert exc_info.value.status_code == 302
    assert "sk-member-secret" not in str(exc_info.value)
    assert stolen == []


# ---------------------------------------------------------------------------
# Catalogs
# ---------------------------------------------------------------------------


@pytest.fixture
def no_catalogs():
    clear_member_catalogs()
    yield
    clear_member_catalogs()


@pytest.mark.asyncio
async def test_each_member_gets_its_own_catalog_and_keeps_it_through_a_failed_refresh(
    db_setup, monkeypatch, no_catalogs
):
    second = _member()
    second.id = "codex_lb_second"
    second.upstream_base_url = "https://clb2.example.com"
    await _seed(_member(), second)
    catalogs: dict[str, list[str] | None] = {
        "https://clb.example.com/backend-api": ["gpt-5.2"],
        "https://clb2.example.com/backend-api": ["gpt-5.4"],
    }

    async def fake_fetch(base_url: str, api_key: str):
        slugs = catalogs.get(base_url)
        if slugs is None:
            raise ModelFetchError(503, "HTTP 503")
        return frozenset(slugs)

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", fake_fetch)

    await refresh_member_catalogs()
    assert member_catalog_allows(_MEMBER_ID, "gpt-5.2") and not member_catalog_allows(_MEMBER_ID, "gpt-5.4")
    assert member_catalog_allows("codex_lb_second", "gpt-5.4") and not member_catalog_allows(
        "codex_lb_second", "gpt-5.2"
    )

    catalogs["https://clb.example.com/backend-api"] = None
    await refresh_member_catalogs()
    assert member_catalog_allows(_MEMBER_ID, "gpt-5.2")
    assert not member_catalog_allows(_MEMBER_ID, "gpt-5.2", now=time.time() + 3601)


@pytest.mark.asyncio
async def test_held_member_gets_no_catalog_request(db_setup, monkeypatch, no_catalogs):
    await _seed(_member(hold_reason=MemberHoldReason.AUTH, hold_until=int(time.time()) - 5))
    store_member_catalog(_MEMBER_ID, {"gpt-5.2"})

    async def no_fetch(base_url: str, api_key: str):
        raise AssertionError("catalog requested from a held member")

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", no_fetch)

    await refresh_member_catalogs()

    assert member_catalog_allows(_MEMBER_ID, "gpt-5.2")


@pytest.mark.asyncio
async def test_member_catalog_takes_safe_slugs_only_and_never_logs_peer_values(async_client, caplog):
    key = "sk-clb-member-secret-0123456789"

    async def models(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "models": [
                    {"slug": "gpt-5.2", "context_window": "not-a-number", "priority": {"x": key}},
                    {"slug": f"has spaces {key}", "context_window": key},
                    {"slug": "x" * 200},
                    {"slug": 42},
                ]
            }
        )

    app = web.Application()
    app.router.add_get("/backend-api/codex/models", models)
    with caplog.at_level(logging.DEBUG):
        async with TestServer(app, host="127.0.0.1") as server:
            slugs = await fetch_member_model_slugs(f"http://127.0.0.1:{server.port}/backend-api", key)

    assert slugs == frozenset({"gpt-5.2"})
    assert key not in caplog.text


def test_members_never_join_the_plan_registry_refresh() -> None:
    assert _group_by_plan([_member()]) == {}
    assert list(_group_by_plan([_chatgpt(), _member()])) == ["plus"]


# ---------------------------------------------------------------------------
# Pool totals are ChatGPT-only (operator Q1)
# ---------------------------------------------------------------------------


async def _seed_pool_usage() -> None:
    """ChatGPT at 50 % with a late reset; the member at 0 % with an earlier one and its own capacity."""
    now = int(time.time())
    await _seed(_chatgpt(), _member())
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        for window, minutes in (("primary", 300), ("secondary", 10080)):
            await usage.add_entry(_CHATGPT_ID, 50.0, window=window, reset_at=now + 7200, window_minutes=minutes)
            await usage.add_entry(
                _MEMBER_ID, 0.0, window=window, reset_at=now + 600, window_minutes=minutes, capacity_credits=37800.0
            )


def test_rate_limit_and_wham_usage_pool_selects_only_chatgpt_accounts() -> None:
    assert [account.id for account in _select_accounts_for_limits([_chatgpt(), _member()])] == [_CHATGPT_ID]
    assert _select_accounts_for_limits([_member()]) == []


@pytest.mark.asyncio
async def test_aggregate_limits_and_pooled_credits_ignore_members(db_setup):
    await _seed_pool_usage()
    async with SessionLocal() as session:
        limits = await _build_aggregate_credit_limits(session)
        usage = UsageRepository(session)
        pooled = _compute_pooled_credits(
            assigned_account_ids=[],
            all_accounts=[_chatgpt(), _member()],
            primary_usage=await usage.latest_by_account("primary"),
            secondary_usage=await usage.latest_by_account("secondary"),
        )
        member_only = _compute_pooled_credits(
            assigned_account_ids=[_MEMBER_ID],
            all_accounts=[_chatgpt(), _member()],
            primary_usage=await usage.latest_by_account("primary"),
            secondary_usage=await usage.latest_by_account("secondary"),
            account_assignment_scope_enabled=True,
        )

    late_reset = _iso(time.time() + 7200)[:16]
    assert limits["7d"].current_value * 2 == limits["7d"].max_value
    assert limits["7d"].reset_at[:16] == late_reset
    assert pooled.remaining_percent_secondary == pytest.approx(50.0)
    assert member_only.remaining_percent_secondary is None or member_only.remaining_percent_secondary == 0


@pytest.mark.asyncio
async def test_dashboard_totals_ignore_members_but_keep_their_cards(db_setup):
    await _seed_pool_usage()
    async with SessionLocal() as session:
        service = DashboardService(DashboardRepository(session))
        overview = await service.get_overview()
        projections = await service.get_projections()

    assert {account.account_id for account in overview.accounts} == {_CHATGPT_ID, _MEMBER_ID}
    assert overview.summary.secondary_window is not None and overview.windows.secondary is not None
    assert overview.summary.secondary_window.remaining_percent == pytest.approx(50.0)
    assert {row.account_id for row in overview.windows.secondary.accounts} == {_CHATGPT_ID}
    if projections.weekly_credit_pace is not None and overview.weekly_credit_pace is not None:
        # Pace totals count the ChatGPT account's credits only, never the member's 37 800.
        assert projections.weekly_credit_pace.total_full_credits < 37800
        assert overview.weekly_credit_pace.total_full_credits < 37800


@pytest.mark.asyncio
async def test_sqlite_latest_by_account_carries_capacity_credits(db_setup):
    await _seed(_member())
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        await usage.add_entry(
            _MEMBER_ID, 95.0, window="secondary", reset_at=int(time.time()) + 3600, capacity_credits=100.0
        )
        latest = await usage.latest_by_account("secondary")

    assert latest[_MEMBER_ID].capacity_credits == 100.0


# ---------------------------------------------------------------------------
# Quota planner: members are no ChatGPT window capacity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_quota_planner_forecast_and_tick_never_count_members(async_client, monkeypatch):
    await _seed_pool_usage()
    captured: list[list[str]] = []

    def recording(original):
        def build_states(**kwargs):
            captured.append([account.id for account in kwargs["accounts"]])
            return original(**kwargs)

        return build_states

    monkeypatch.setattr(quota_planner_api, "_build_states", recording(quota_planner_api._build_states))
    monkeypatch.setattr(quota_planner_scheduler, "_build_states", recording(quota_planner_scheduler._build_states))

    response = await async_client.get("/api/quota-planner/forecast?horizonHours=6")
    assert response.status_code == 200
    assert await QuotaPlannerScheduler()._run_once_as_leader() is True

    assert captured == [[_CHATGPT_ID], [_CHATGPT_ID]]


def test_fleet_summary_never_projects_member_quota() -> None:
    def summary(kind: str) -> AccountSummary:
        return cast(
            AccountSummary,
            SimpleNamespace(
                account_id=f"{kind}-1",
                display_name=kind,
                email=f"{kind}@example.com",
                status="active",
                plan_type="plus",
                kind=kind,
                usage=SimpleNamespace(primary_remaining_percent=80.0, secondary_remaining_percent=60.0),
                reset_at_primary=datetime.now(timezone.utc),
                reset_at_secondary=datetime.now(timezone.utc),
                window_minutes_primary=300,
                window_minutes_secondary=10080,
                last_refresh_at=None,
                usage_refreshed_at=datetime.now(timezone.utc),
            ),
        )

    chatgpt, member = build_fleet_account_summaries([summary("chatgpt"), summary("codex_lb")])

    assert chatgpt.secondary.remaining_percent == 60.0
    assert member.status == "active"
    assert (member.primary.remaining_percent, member.primary.reset_at, member.primary.window_minutes) == (
        None,
        None,
        None,
    )
    assert (member.secondary.remaining_percent, member.secondary.reset_at, member.usage_refreshed_at) == (
        None,
        None,
        None,
    )


# ---------------------------------------------------------------------------
# R3
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_superseded_reply_places_no_hold(db_setup, member_usage):
    await _seed(_member())
    gen = (await _load_member()).upstream_key_generation
    # A newer poll (here: stamped in the future) already stored its snapshot.
    newer = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=60)
    assert (
        await _store_windows(_MEMBER_ID, generation=gen, windows=[_weekly(5.0)], recorded_at=newer) is _Stored.ACCEPTED
    )
    daily = _limit("daily", max_value=100, current=100, source="api_key_limit", reset_in=7200)
    member_usage.append((200, _payload(limits=[daily])))

    result = await refresh_member_usage(_MEMBER_ID)

    assert result.fetch_succeeded and not result.usage_written
    assert member_hold(await _load_member()) is None


@pytest.mark.asyncio
async def test_a_hold_placed_mid_batch_stops_that_members_catalog_request(db_setup, monkeypatch, no_catalogs):
    second = _member()
    second.id = "codex_lb_second"
    second.upstream_base_url = "https://clb2.example.com"
    await _seed(_member(), second)
    requested: list[str] = []

    async def fetch_and_hold_the_other(base_url: str, api_key: str):
        requested.append(base_url)
        other = "codex_lb_second" if "clb.example.com" in base_url else _MEMBER_ID
        async with SessionLocal() as session:
            await session.execute(
                update(Account)
                .where(Account.id == other)
                .values(member_hold_reason=MemberHoldReason.NO_CAPACITY.value, member_hold_until=int(time.time()) + 60)
            )
            await session.commit()
        return frozenset({"gpt-5.2"})

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", fetch_and_hold_the_other)

    await refresh_member_catalogs()

    assert len(requested) == 1


@pytest.mark.asyncio
async def test_general_usage_endpoints_ignore_members(async_client):
    await _seed_pool_usage()
    async with SessionLocal() as session:
        # The member's latest 5h row is an omitted-window marker (0 % used, no capacity).
        await UsageRepository(session).add_entry(_MEMBER_ID, 0.0, window="primary", window_minutes=300)

    summary = (await async_client.get("/api/usage/summary")).json()
    history = (await async_client.get("/api/usage/history?hours=24")).json()
    window = (await async_client.get("/api/usage/window?window=primary")).json()

    assert summary["primaryWindow"]["remainingPercent"] == pytest.approx(50.0)
    assert {row["accountId"] for row in history["accounts"]} == {_CHATGPT_ID}
    assert {row["accountId"] for row in window["accounts"]} == {_CHATGPT_ID}


def test_weekly_first_reads_member_rows_with_the_member_freshness_horizon() -> None:
    now = int(time.time())

    def weekly_row(account_id: str) -> UsageHistory:
        return UsageHistory(
            account_id=account_id,
            window="secondary",
            used_percent=10.0,
            reset_at=now + 3600,
            window_minutes=10080,
            capacity_credits=100.0 if account_id == _MEMBER_ID else None,
            recorded_at=_naive(240),
        )

    member = weekly_quota(_member(), None, weekly_row(_MEMBER_ID), now_epoch=now)
    chatgpt = weekly_quota(_chatgpt(), None, weekly_row(_CHATGPT_ID), now_epoch=now)

    assert member.used == pytest.approx(10.0)
    assert chatgpt.used is None  # the generic horizon still applies to ChatGPT rows


# ---------------------------------------------------------------------------
# R4
# ---------------------------------------------------------------------------


async def _seed_two_members() -> None:
    second = _member()
    second.id = "codex_lb_second"
    second.upstream_base_url = "https://clb2.example.com"
    await _seed(_member(), second)


@pytest.mark.asyncio
async def test_a_member_deleted_mid_batch_gets_no_catalog_request(db_setup, monkeypatch, no_catalogs):
    await _seed_two_members()
    requested: list[str] = []

    async def fetch_and_delete_the_other(base_url: str, api_key: str):
        requested.append(base_url)
        other = "codex_lb_second" if "clb.example.com" in base_url else _MEMBER_ID
        async with SessionLocal() as session:
            assert await AccountsRepository(session).begin_delete(other)
        return frozenset({"gpt-5.2"})

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", fetch_and_delete_the_other)

    await refresh_member_catalogs()

    assert len(requested) == 1


@pytest.mark.asyncio
async def test_a_member_rotated_mid_batch_is_called_with_its_new_key_only(db_setup, monkeypatch, no_catalogs):
    await _seed_two_members()
    keys: dict[str, str] = {}
    encryptor = TokenEncryptor()

    async def fetch_and_rotate_the_other(base_url: str, api_key: str):
        keys[base_url] = api_key
        if len(keys) == 1:
            other = "codex_lb_second" if "clb.example.com" in base_url else _MEMBER_ID
            async with SessionLocal() as session:
                await session.execute(
                    update(Account)
                    .where(Account.id == other)
                    .values(
                        access_token_encrypted=encryptor.encrypt("sk-rotated-key"),
                        upstream_key_generation=Account.upstream_key_generation + 1,
                    )
                )
                await session.commit()
        return frozenset({"gpt-5.2"})

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", fetch_and_rotate_the_other)

    await refresh_member_catalogs()

    first, second = keys.values()
    assert first == _MEMBER_KEY
    assert second == "sk-rotated-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("older_commits_first", [True, False])
async def test_an_older_exhausted_reply_never_holds_a_member_a_newer_poll_saw_with_quota(
    db_setup, monkeypatch, older_commits_first
):
    await _seed(_member())
    exhausted = _payload(
        limits=[_limit("daily", max_value=100, current=100, source="api_key_limit", reset_in=7200)],
        upstream=[_limit("7d", max_value=100, current=10, source="aggregate")],
    )
    available = _payload(
        limits=[_limit("daily", max_value=100, current=40, source="api_key_limit", reset_in=7200)],
        upstream=[_limit("7d", max_value=100, current=11, source="aggregate")],
    )
    gates = [asyncio.Event(), asyncio.Event()]
    replies = [exhausted, available]
    started: list[int] = []

    async def gated_fetch(origin: str, key: str):
        call = len(started)
        started.append(call)
        await gates[call].wait()
        return 200, replies[call]

    monkeypatch.setattr(codex_lb_usage, "_fetch_usage", gated_fetch)

    older = asyncio.create_task(refresh_member_usage(_MEMBER_ID))
    while not started:
        await asyncio.sleep(0)
    await asyncio.sleep(0.01)  # the newer poll starts strictly later
    newer = asyncio.create_task(refresh_member_usage(_MEMBER_ID))
    while len(started) < 2:
        await asyncio.sleep(0)

    first, second = (0, 1) if older_commits_first else (1, 0)
    gates[first].set()
    await (older if first == 0 else newer)
    gates[second].set()
    await asyncio.gather(older, newer)

    assert member_hold(await _load_member()) is None
    assert (await _latest(_MEMBER_ID, "secondary")).used_percent == pytest.approx(11.0)


@pytest.mark.asyncio
async def test_weekly_cost_limit_holds_member_without_displacing_aggregate_credits(db_setup, member_usage):
    await _seed(_member())
    reset = int(time.time()) + 604800
    cost = {
        "source": "api_key_limit",
        "limit_type": "cost_usd",
        "limit_window": "weekly",
        "remaining_value": 0,
        "reset_at": _iso(reset),
    }
    limits = [
        _limit("daily", max_value=10, current=10, source="api_key_limit"),
        cost,
        {**cost, "remaining_value": -1, "reset_at": _iso(reset + 86400)},
        {**cost, "reset_at": _iso(reset + 40 * 86400)},
        {**cost, "model_filter": "gpt-5", "reset_at": _iso(reset + 100000)},
        {**cost, "remaining_value": None},
        {**cost, "remaining_value": 1},
    ]
    member_usage.append(
        (200, _payload(limits=limits, upstream=[_limit("7d", max_value=37800, current=756, source="aggregate")]))
    )
    await refresh_member_usage(_MEMBER_ID)
    hold = member_hold(await _load_member())
    assert hold and hold.reason is MemberHoldReason.KEY_LIMIT and hold.until == reset + 86400
    row = (await _rows(_MEMBER_ID))["secondary"]
    assert row.capacity_credits == 37800 and row.used_percent == pytest.approx(2)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [MemberHoldReason.KEY_LIMIT, MemberHoldReason.AUTH])
async def test_positive_poll_preserves_new_request_hold(db_setup, monkeypatch, reason):
    await _seed(_member())

    async def during_poll(origin, key):
        assert await apply_member_hold(
            _MEMBER_ID, generation=0, hold_version=0, reason=reason, until=int(time.time()) + 600
        )
        return 200, _payload(limits=[_limit("daily", max_value=10, current=1, source="api_key_limit")])

    monkeypatch.setattr(codex_lb_usage, "_fetch_usage", during_poll)
    await refresh_member_usage(_MEMBER_ID)
    hold = member_hold(await _load_member())
    assert hold and hold.reason is reason and hold.version == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", ["empty", "missing", None, True, "0", float("inf"), float("nan")])
async def test_unknown_limits_neither_place_nor_clear_a_hold(db_setup, member_usage, unknown):
    await _seed(_member())
    daily = _limit("daily", max_value=10, current=10, source="api_key_limit")
    malformed = {**daily, "remaining_value": unknown}
    if unknown == "missing":
        del malformed["remaining_value"]
    limits = [] if unknown == "empty" else [malformed, {**daily, "remaining_value": 1}]
    member_usage.append((200, _payload(limits=limits)))
    await refresh_member_usage(_MEMBER_ID)
    assert member_hold(await _load_member()) is None
    member_usage.append((200, _payload(limits=[daily])))
    await refresh_member_usage(_MEMBER_ID)
    await _expire_hold()
    before = member_hold(await _load_member())
    assert before is not None
    member_usage.append((200, _payload(limits=limits)))
    await refresh_member_usage(_MEMBER_ID)
    assert member_hold(await _load_member()) == before


@pytest.mark.asyncio
async def test_auth_recovery_can_transition_directly_to_key_limit(db_setup, member_usage):
    await _seed(_member(hold_reason=MemberHoldReason.AUTH, hold_until=int(time.time()) - 1))
    member_usage.append((200, _payload(limits=[{"source": "api_key_limit", "remaining_value": 0}])))
    now = int(time.time())
    await refresh_member_usage(_MEMBER_ID)
    hold = member_hold(await _load_member())
    assert hold and hold.reason is MemberHoldReason.KEY_LIMIT
    assert hold.until and now + 60 <= hold.until <= int(time.time()) + 60


def test_member_hold_poll_version_migration(tmp_path):
    path = tmp_path / "hold.sqlite"
    url = f"sqlite+aiosqlite:///{path}"
    parent = "20261217_000000_add_account_auto_preserve"
    revision = "20261217_010000_add_member_hold_poll_version"
    run_upgrade(url, parent, bootstrap_legacy=False)
    with closing(sqlite3.connect(path)) as db:
        db.execute("""INSERT INTO accounts
            (id, email, plan_type, codex_installation_id, routing_policy, kind, access_token_encrypted,
            refresh_token_encrypted, id_token_encrypted, last_refresh, created_at, status, limit_warmup_enabled,
            security_work_authorized, delete_history_requested, member_hold_reason, member_hold_version)
            VALUES ('m','member@example.com','codex_lb','uuid','normal','codex_lb',X'00',X'00',X'00',
            CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,'active',0,0,0,'key_limit',7)""")
        db.commit()
        for attempt in range(2):
            run_upgrade(url, revision, bootstrap_legacy=False)
            assert db.execute(
                "SELECT member_hold_reason, member_hold_version, member_hold_poll_version FROM accounts"
            ).fetchone() == ("key_limit", 7, None)
            if attempt == 0:
                command.downgrade(_build_alembic_config(url), parent)
                assert "member_hold_poll_version" not in {row[1] for row in db.execute("PRAGMA table_info(accounts)")}


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_first", [False, True])
async def test_poll_and_request_both_confirm_a_limit_before_a_positive_poll_finishes(db_setup, monkeypatch, poll_first):
    await _seed(_member())
    deadline = int(time.time()) + 600
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(origin, key):
        if not started.is_set():
            started.set()
            await release.wait()
            return 200, _payload(limits=[{"source": "api_key_limit", "remaining_value": 0, "reset_at": _iso(deadline)}])
        if poll_first:
            release.set()
            await older
        assert await apply_member_hold(
            _MEMBER_ID, generation=0, hold_version=0, reason=MemberHoldReason.KEY_LIMIT, until=deadline - 100
        )
        release.set()
        await older
        return 200, _payload(limits=[{"source": "api_key_limit", "remaining_value": 1}])

    monkeypatch.setattr(codex_lb_usage, "_fetch_usage", fetch)
    async with asyncio.TaskGroup() as group:
        older = group.create_task(refresh_member_usage(_MEMBER_ID))
        await started.wait()
        await refresh_member_usage(_MEMBER_ID)
    hold = member_hold(await _load_member())
    assert hold and hold.until == deadline


async def _poll_race(monkeypatch, replies: list[dict], commit_order: list[int], before_commits=None) -> None:
    """Start one poll per reply in order (strictly later each), then let them commit in ``commit_order``."""
    gates = [asyncio.Event() for _ in replies]
    started: list[int] = []

    async def gated_fetch(origin: str, key: str):
        call = len(started)
        started.append(call)
        await gates[call].wait()
        return 200, replies[call]

    monkeypatch.setattr(codex_lb_usage, "_fetch_usage", gated_fetch)
    polls = []
    for index in range(len(replies)):
        polls.append(asyncio.create_task(refresh_member_usage(_MEMBER_ID)))
        while len(started) <= index:
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)
    if before_commits is not None:
        await before_commits()
    for index in commit_order:
        gates[index].set()
        await polls[index]


def _own(remaining: float, reset_in: float = 7 * 86400) -> dict:
    return _payload(
        limits=[{"source": "api_key_limit", "remaining_value": remaining, "reset_at": _iso(time.time() + reset_in)}]
    )


@pytest.mark.asyncio
async def test_the_newest_exhausted_poll_holds_after_an_older_poll_cleared_a_hold(db_setup, monkeypatch):
    await _seed(_member())
    await _poll_race(monkeypatch, [_own(0), _own(5), _own(0, reset_in=86400)], commit_order=[0, 1, 2])
    hold = member_hold(await _load_member())
    assert hold and hold.reason is MemberHoldReason.KEY_LIMIT
    assert hold.until and hold.until <= int(time.time()) + 86400


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [MemberHoldReason.NO_CAPACITY, MemberHoldReason.KEY_LIMIT])
async def test_a_newer_positive_poll_clears_only_a_poll_written_limit(db_setup, monkeypatch, concurrent):
    await _seed(_member())

    async def concurrent_hold():
        assert await apply_member_hold(
            _MEMBER_ID, generation=0, hold_version=0, reason=concurrent, until=int(time.time()) + 600
        )

    await _poll_race(monkeypatch, [_own(0), _own(10)], commit_order=[0, 1], before_commits=concurrent_hold)
    hold = member_hold(await _load_member())
    if concurrent is MemberHoldReason.NO_CAPACITY:
        # The older poll's week-long limit replaced a 60 s capacity hold; it is still the poll's to clear.
        assert hold is None
    else:
        # A request confirmed a key limit: no poll may lift it.
        assert hold and hold.reason is MemberHoldReason.KEY_LIMIT


def _awaiting_auth_check():
    return _member(hold_reason=MemberHoldReason.AUTH, hold_until=int(time.time()) - 1)


@pytest.mark.asyncio
async def test_a_newer_positive_recovery_poll_clears_an_older_recovery_polls_limit(db_setup, monkeypatch):
    await _seed(_awaiting_auth_check())
    await _poll_race(monkeypatch, [_own(0), _own(5)], commit_order=[0, 1])
    assert member_hold(await _load_member()) is None


@pytest.mark.asyncio
async def test_a_newer_exhausted_recovery_poll_holds_after_an_older_one_cleared_the_auth_hold(db_setup, monkeypatch):
    await _seed(_awaiting_auth_check())
    await _poll_race(monkeypatch, [_own(5), _own(0, reset_in=86400)], commit_order=[0, 1])
    hold = member_hold(await _load_member())
    assert hold and hold.reason is MemberHoldReason.KEY_LIMIT
    assert hold.until and hold.until <= int(time.time()) + 86400


@pytest.mark.asyncio
async def test_a_recovery_poll_never_clears_an_auth_hold_placed_after_it_started(db_setup, monkeypatch):
    await _seed(_awaiting_auth_check())

    async def escalate():
        assert await apply_member_hold(
            _MEMBER_ID, generation=0, hold_version=0, reason=MemberHoldReason.AUTH, recovery=True
        )
        # The newer hold is also awaiting its own check: only its version tells it apart.
        await _expire_hold()

    await _poll_race(monkeypatch, [_own(5)], commit_order=[0], before_commits=escalate)
    hold = member_hold(await _load_member())
    assert hold and hold.reason is MemberHoldReason.AUTH and hold.level == 2
