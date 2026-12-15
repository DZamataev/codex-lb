from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import insert, text
from sqlalchemy.dialects import sqlite

import app.core.auth.dependencies as auth_dependencies
from app.core.auth.dashboard_access import (
    DashboardPrincipal,
    DashboardRole,
    Permission,
    Scope,
    guest_principal,
    legacy_permissions,
)
from app.core.auth.dashboard_mode import DashboardAuthMode
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, RequestLog
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.request_logs.error_summary import account_error_groups_stmt

pytestmark = pytest.mark.integration

_ORIGINAL_VALIDATE_DASHBOARD_SESSION = auth_dependencies.validate_dashboard_session


def _make_account(
    account_id: str,
    email: str,
    *,
    status: AccountStatus = AccountStatus.ACTIVE,
    delete_requested_at: datetime | None = None,
) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        email=email,
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=status,
        deactivation_reason=None,
        delete_requested_at=delete_requested_at,
    )


async def _seed_accounts(*accounts: Account) -> None:
    async with SessionLocal() as session:
        repo = AccountsRepository(session)
        for account in accounts:
            await repo.upsert(account)


async def _insert_logs(rows: list[dict[str, object]]) -> None:
    if not rows:
        return
    async with SessionLocal() as session:
        await session.execute(insert(RequestLog), rows)
        await session.commit()


def _log_row(
    account_id: str | None,
    request_id: str,
    status: str,
    *,
    requested_at: datetime,
    error_code: str | None = None,
    error_message: str | None = None,
    upstream_error_code: str | None = None,
    upstream_status_code: int | None = None,
    deleted_at: datetime | None = None,
) -> dict[str, object]:
    return {
        "account_id": account_id,
        "request_id": request_id,
        "model": "gpt-5.1",
        "request_kind": "normal",
        "requested_at": requested_at,
        "status": status,
        "error_code": error_code,
        "error_message": error_message,
        "upstream_error_code": upstream_error_code,
        "upstream_status_code": upstream_status_code,
        "deleted_at": deleted_at,
    }


def _summary_for(payload: dict, account_id: str) -> dict:
    return next(account for account in payload["accounts"] if account["accountId"] == account_id)


async def _seed_incident_pattern() -> datetime:
    now = utcnow()
    account_sw1 = _make_account("acc_sw1", "soon-deleted@example.com")
    account_healthy = _make_account("acc_healthy", "team@example.com")
    account_empty = _make_account("acc_empty", "empty@example.com")
    await _seed_accounts(account_sw1, account_healthy, account_empty)

    rows: list[dict[str, object]] = []
    latest_error_at = now - timedelta(minutes=5)
    # 1303 attempts, 243 errors: overloaded 174, auth 48, continuity 11,
    # server_error 7, stream_broken 3; plus 1060 successes.
    errors: list[tuple[str, str | None, str | None]] = (
        [("server_is_overloaded", None, None)] * 174
        + [("invalid_api_key", None, None)] * 48
        + [
            (
                "previous_response_owner_unavailable",
                "upstream_unavailable",
                "Previous response owner account is unavailable; retry later.",
            )
        ]
        * 11
        + [("server_error", "server_error", None)] * 7
        + [("stream_incomplete", None, None)] * 3
    )
    for index in range(1060):
        rows.append(
            _log_row(
                "acc_sw1",
                f"sw1-ok-{index}",
                "success",
                requested_at=now - timedelta(minutes=1 + (index % 1200)),
            )
        )
    for index, (code, upstream_code, message) in enumerate(errors):
        rows.append(
            _log_row(
                "acc_sw1",
                f"sw1-error-{index}",
                "error",
                requested_at=latest_error_at if index == 0 else latest_error_at - timedelta(minutes=1 + (index % 600)),
                error_code=code,
                error_message=message,
                upstream_error_code=upstream_code,
                upstream_status_code=503 if code == "server_is_overloaded" else None,
            )
        )
    for index in range(1303 - 29):
        rows.append(
            _log_row(
                "acc_healthy",
                f"healthy-ok-{index}",
                "success",
                requested_at=now - timedelta(minutes=1 + (index % 1200)),
            )
        )
    for index in range(29):
        rows.append(
            _log_row(
                "acc_healthy",
                f"healthy-error-{index}",
                "error",
                requested_at=now - timedelta(minutes=1 + index),
                error_code="server_error",
                upstream_error_code="server_error",
            )
        )
    await _insert_logs(rows)
    return latest_error_at


@pytest.mark.asyncio
async def test_account_error_summary_matches_incident_pattern(async_client, db_setup):
    latest_error_at = await _seed_incident_pattern()

    response = await async_client.get("/api/accounts/error-summary")
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["fleetErrorRate"] == pytest.approx(272 / 2606)
    assert payload["fleetErrorCount"] == 272
    assert payload["fleetRequestCount"] == 2606
    assert payload["generatedAt"].endswith("Z")
    assert [account["accountId"] for account in payload["accounts"]] == [
        "acc_empty",
        "acc_sw1",
        "acc_healthy",
    ]

    sw1 = _summary_for(payload, "acc_sw1")
    assert sw1["kind"] == "chatgpt"
    assert sw1["requestCount"] == 1303
    assert sw1["errorCount"] == 243
    assert sw1["cancelledCount"] == 0
    assert sw1["errorRate"] == pytest.approx(243 / 1303)
    assert sw1["lastErrorCode"] == "server_is_overloaded"
    assert datetime.fromisoformat(sw1["lastErrorAt"]).replace(tzinfo=None) == latest_error_at
    assert sw1["classes"] == [
        {"class": "overloaded", "count": 174, "topCodes": ["server_is_overloaded"]},
        {"class": "auth", "count": 48, "topCodes": ["invalid_api_key"]},
        {"class": "continuity", "count": 11, "topCodes": ["previous_response_owner_unavailable"]},
        {"class": "server_error", "count": 7, "topCodes": ["server_error"]},
        {"class": "stream_broken", "count": 3, "topCodes": ["stream_incomplete"]},
    ]

    healthy = _summary_for(payload, "acc_healthy")
    assert healthy["requestCount"] == 1303
    assert healthy["errorCount"] == 29
    assert healthy["errorRate"] == pytest.approx(29 / 1303)
    assert healthy["classes"] == [{"class": "server_error", "count": 29, "topCodes": ["server_error"]}]

    empty = _summary_for(payload, "acc_empty")
    assert empty["requestCount"] == 0
    assert empty["errorCount"] == 0
    assert empty["cancelledCount"] == 0
    assert empty["errorRate"] == 0.0
    assert empty["lastErrorAt"] is None
    assert empty["lastErrorCode"] is None
    assert empty["classes"] == []


@pytest.mark.asyncio
async def test_account_error_summary_excludes_cancelled_and_legacy_interruptions_from_denominator(
    async_client, db_setup
):
    now = utcnow()
    await _seed_accounts(_make_account("acc_cancelled", "cancel@example.com"))
    await _insert_logs(
        [
            _log_row("acc_cancelled", "r-success", "success", requested_at=now - timedelta(minutes=10)),
            _log_row(
                "acc_cancelled",
                "r-cancel-1",
                "cancelled",
                requested_at=now - timedelta(minutes=9),
                error_code="client_disconnected",
            ),
            _log_row(
                "acc_cancelled",
                "r-cancel-2",
                "cancelled",
                requested_at=now - timedelta(minutes=8),
                error_code="client_disconnected",
            ),
            _log_row(
                "acc_cancelled",
                "r-legacy-interrupted",
                "error",
                requested_at=now - timedelta(minutes=7),
                error_code="interrupted",
            ),
            _log_row(
                "acc_cancelled",
                "r-error",
                "error",
                requested_at=now - timedelta(minutes=6),
                error_code="invalid_api_key",
                upstream_status_code=401,
            ),
        ]
    )

    response = await async_client.get("/api/accounts/error-summary")
    assert response.status_code == 200, response.text
    summary = _summary_for(response.json(), "acc_cancelled")

    assert summary["requestCount"] == 2
    assert summary["errorCount"] == 1
    assert summary["cancelledCount"] == 3
    assert summary["errorRate"] == 0.5
    assert summary["classes"] == [{"class": "auth", "count": 1, "topCodes": ["invalid_api_key"]}]
    assert summary["lastErrorCode"] == "invalid_api_key"


@pytest.mark.asyncio
async def test_account_error_summary_excludes_deleted_rows_and_keeps_paused_accounts(async_client, db_setup):
    now = utcnow()
    await _seed_accounts(
        _make_account("acc_active", "active@example.com"),
        _make_account("acc_paused", "paused@example.com", status=AccountStatus.PAUSED),
        _make_account("acc_deleting", "deleting@example.com", delete_requested_at=now),
    )
    await _insert_logs(
        [
            _log_row("acc_active", "active-live", "success", requested_at=now - timedelta(minutes=10)),
            _log_row(
                "acc_active",
                "active-soft-deleted",
                "error",
                requested_at=now - timedelta(minutes=9),
                error_code="server_error",
                deleted_at=now,
            ),
            _log_row(
                "acc_paused",
                "paused-live",
                "error",
                requested_at=now - timedelta(minutes=8),
                error_code="rate_limit_exceeded",
            ),
            _log_row(
                "acc_deleting",
                "deleting-live",
                "error",
                requested_at=now - timedelta(minutes=7),
                error_code="server_error",
            ),
            _log_row(None, "no-account", "error", requested_at=now - timedelta(minutes=6), error_code="server_error"),
            _log_row("acc_active", "old-outside-window", "success", requested_at=now - timedelta(hours=25)),
            _log_row("acc_active", "future-outside-window", "success", requested_at=now + timedelta(minutes=5)),
        ]
    )

    response = await async_client.get("/api/accounts/error-summary")
    assert response.status_code == 200, response.text
    payload = response.json()

    account_ids = {account["accountId"] for account in payload["accounts"]}
    assert account_ids == {"acc_active", "acc_paused"}
    assert _summary_for(payload, "acc_active")["requestCount"] == 1
    assert _summary_for(payload, "acc_active")["errorCount"] == 0
    paused = _summary_for(payload, "acc_paused")
    assert paused["requestCount"] == 1
    assert paused["errorCount"] == 1
    assert paused["classes"] == [{"class": "rate_limit", "count": 1, "topCodes": ["rate_limit_exceeded"]}]
    assert payload["fleetErrorRate"] == pytest.approx(1 / 2)
    assert payload["fleetErrorCount"] == 1
    assert payload["fleetRequestCount"] == 2


@pytest.mark.asyncio
async def test_account_error_summary_uses_requested_at_index_on_sqlite(db_setup):
    now = utcnow()
    since = now - timedelta(hours=24)
    stmt = account_error_groups_stmt("acc_index", since, now)
    compiled = stmt.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
    async with SessionLocal() as session:
        rows = (await session.execute(text("EXPLAIN QUERY PLAN " + str(compiled)))).all()
    details = " ".join(str(row[-1]) for row in rows)
    assert "idx_logs_account_time" in details, details


@pytest.mark.asyncio
async def test_account_error_summary_requires_accounts_read(
    app_instance: FastAPI, async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = DashboardPrincipal(
        role=DashboardRole.ADMIN,
        permissions=legacy_permissions({Permission.DASHBOARD_READ: Scope.ALL}),
        auth_mode=DashboardAuthMode.STANDARD,
        grants={Permission.DASHBOARD_READ: Scope.ALL},
    )
    monkeypatch.setattr(auth_dependencies, "validate_dashboard_session", AsyncMock(return_value=principal))
    monkeypatch.setitem(app_instance.dependency_overrides, _ORIGINAL_VALIDATE_DASHBOARD_SESSION, lambda: principal)

    response = await async_client.get("/api/accounts/error-summary")
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "permission_required"
    assert response.json()["error"]["param"] == Permission.ACCOUNTS_READ.value


@pytest.mark.asyncio
async def test_account_error_summary_active_for_guest_principal(async_client, db_setup, monkeypatch):
    monkeypatch.setattr(auth_dependencies, "validate_dashboard_session", AsyncMock(return_value=guest_principal()))
    response = await async_client.get("/api/accounts/error-summary")
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_account_error_summary_limits_top_codes_to_three(async_client, db_setup):
    now = utcnow()
    await _seed_accounts(_make_account("acc_top_codes", "top-codes@example.com"))
    counts = [
        ("invalid_api_key", 5),
        ("member_auth_rejected", 4),
        ("token_expired", 3),
        ("refresh_token_reused", 2),
    ]
    rows = [
        _log_row(
            "acc_top_codes",
            f"top-{code}-{index}",
            "error",
            requested_at=now - timedelta(minutes=index + 1),
            error_code=code,
        )
        for code, count in counts
        for index in range(count)
    ]
    await _insert_logs(rows)

    response = await async_client.get("/api/accounts/error-summary")
    assert response.status_code == 200, response.text
    summary = _summary_for(response.json(), "acc_top_codes")

    assert summary["classes"] == [
        {"class": "auth", "count": 14, "topCodes": ["invalid_api_key", "member_auth_rejected", "token_expired"]}
    ]
