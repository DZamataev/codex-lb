from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import cast

import aiohttp
import pytest
from sqlalchemy import delete, update

from app.core.audit.service import AuditService
from app.core.auth.refresh import RefreshError
from app.core.config.settings import get_settings
from app.core.utils.time import naive_utc_to_epoch
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts.auth_manager import AuthManager

pytestmark = pytest.mark.integration

_KEY = "share-key-for-tests"


def _encode_jwt(payload: Mapping[str, object]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


def _auth_json(account_id: str, email: str, *, access_exp: int | float = 4_000_000_000) -> dict[str, object]:
    return {
        "tokens": {
            "idToken": _encode_jwt(
                {
                    "email": email,
                    "chatgpt_account_id": account_id,
                    "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                }
            ),
            "accessToken": _encode_jwt(
                {"exp": access_exp, "https://api.openai.com/auth": {"chatgpt_account_id": account_id}}
            ),
            "refreshToken": "pool-only-refresh-token",
            "accountId": account_id,
        },
    }


async def _import(async_client, account_id: str, email: str, *, access_exp: int | float = 4_000_000_000) -> str:
    payload = json.dumps(_auth_json(account_id, email, access_exp=access_exp))
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", payload, "application/json")},
    )
    assert response.status_code == 200
    return str(response.json()["accountId"])


async def _set_status(account_id: str, status: AccountStatus) -> None:
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == account_id).values(status=status))
        await session.commit()


def _spy_audit(monkeypatch) -> list[str]:
    events: list[str] = []

    def fake_log(action: str, **_: object) -> None:
        events.append(action)

    monkeypatch.setattr(AuditService, "log_async", fake_log)
    return events


def _share_request(async_client):
    return async_client.get(
        "/api/codex/auth-share",
        params={"email": "shared@example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )


def _fail_refresh(monkeypatch, make_error: Callable[[], BaseException]) -> None:
    async def fake_ensure_fresh(self, account, *, force: bool = False):
        del self, account, force
        raise make_error()

    monkeypatch.setattr(AuthManager, "ensure_fresh", fake_ensure_fresh)


def _access_token(account_id: str, email: str, *, access_exp: int | float) -> str:
    tokens = cast(dict[str, object], _auth_json(account_id, email, access_exp=access_exp)["tokens"])
    return cast(str, tokens["accessToken"])


@pytest.fixture
def share_settings(monkeypatch):
    def configure(*, key: str | None = _KEY, emails: str = "shared@example.com") -> None:
        if key is None:
            monkeypatch.delenv("CODEX_LB_CODEX_AUTH_SHARE_KEY", raising=False)
        else:
            monkeypatch.setenv("CODEX_LB_CODEX_AUTH_SHARE_KEY", key)
        monkeypatch.setenv("CODEX_LB_CODEX_AUTH_SHARE_EMAILS", emails)
        get_settings.cache_clear()

    yield configure
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_auth_share_returns_auth_json_without_refresh_token(async_client, share_settings) -> None:
    share_settings()
    await _import(async_client, "acc_shared", "shared@example.com")

    response = await async_client.get(
        "/api/codex/auth-share",
        params={"email": "Shared@Example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )

    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    body = response.json()
    assert body["auth_mode"] == "chatgpt"
    assert body["tokens"]["refresh_token"] == ""
    assert body["tokens"]["account_id"] == "acc_shared"
    assert body["tokens"]["access_token"].startswith("header.")
    assert body["tokens"]["id_token"].startswith("header.")
    assert body["last_refresh"].endswith("Z")
    assert "pool-only-refresh-token" not in response.text


@pytest.mark.asyncio
async def test_auth_share_rejects_wrong_key(async_client, share_settings) -> None:
    share_settings()
    await _import(async_client, "acc_shared_key", "shared@example.com")

    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {_KEY}"}):
        response = await async_client.get(
            "/api/codex/auth-share", params={"email": "shared@example.com"}, headers=headers
        )
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_auth_share_hides_accounts_outside_the_list(async_client, share_settings) -> None:
    share_settings()
    await _import(async_client, "acc_private", "private@example.com")

    response = await async_client.get(
        "/api/codex/auth-share",
        params={"email": "private@example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_auth_share_is_off_without_a_key(async_client, share_settings) -> None:
    share_settings(key=None)
    await _import(async_client, "acc_shared_off", "shared@example.com")

    response = await async_client.get(
        "/api/codex/auth-share",
        params={"email": "shared@example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_auth_share_refreshes_a_token_due_within_a_day(async_client, share_settings, monkeypatch) -> None:
    share_settings()
    await _import(async_client, "acc_shared_due", "shared@example.com", access_exp=int(time.time()) + 3600)
    forced: list[bool] = []

    async def fake_ensure_fresh(self, account, *, force: bool = False):
        forced.append(force)
        return account

    monkeypatch.setattr(AuthManager, "ensure_fresh", fake_ensure_fresh)

    response = await async_client.get(
        "/api/codex/auth-share",
        params={"email": "shared@example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )

    assert response.status_code == 200
    assert forced == [True]


@pytest.mark.parametrize(
    ("make_error", "expected_code"),
    [
        (lambda: RefreshError("transport_error", "boom", False), "transport_error"),
        (lambda: aiohttp.ClientConnectionError("boom"), "ClientConnectionError"),
        (asyncio.TimeoutError, "TimeoutError"),
    ],
    ids=["refresh_error", "client_error", "timeout"],
)
@pytest.mark.asyncio
async def test_auth_share_falls_back_to_stored_token_when_refresh_fails_transiently(
    async_client, share_settings, monkeypatch, caplog, make_error, expected_code
) -> None:
    share_settings()
    access_exp = int(time.time()) + 3600
    await _import(async_client, "acc_share_transient", "shared@example.com", access_exp=access_exp)
    _fail_refresh(monkeypatch, make_error)
    caplog.set_level(logging.WARNING, logger="app.modules.accounts.service")

    response = await _share_request(async_client)

    assert response.status_code == 200
    access_token = _access_token("acc_share_transient", "shared@example.com", access_exp=access_exp)
    assert response.json()["tokens"]["access_token"] == access_token
    assert response.json()["tokens"]["refresh_token"] == ""
    warnings = [record for record in caplog.records if "auth_share_refresh_failed" in record.getMessage()]
    assert len(warnings) == 1
    assert "account_id=acc_share_transient_" in warnings[0].getMessage()
    assert f"code={expected_code}" in warnings[0].getMessage()
    assert access_token not in caplog.text


@pytest.mark.parametrize(
    "make_error",
    [
        lambda: RefreshError("transport_error", "boom", False),
        lambda: aiohttp.ClientConnectionError("boom"),
        asyncio.TimeoutError,
    ],
    ids=["refresh_error", "client_error", "timeout"],
)
@pytest.mark.asyncio
async def test_auth_share_returns_503_when_refresh_fails_and_stored_token_is_expired(
    async_client, share_settings, monkeypatch, make_error
) -> None:
    share_settings()
    await _import(async_client, "acc_share_expired", "shared@example.com", access_exp=int(time.time()) + 60)
    _fail_refresh(monkeypatch, make_error)

    response = await _share_request(async_client)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "auth_share_refresh_failed"


@pytest.mark.asyncio
async def test_auth_share_returns_503_when_refresh_fails_permanently(async_client, share_settings, monkeypatch) -> None:
    share_settings()
    await _import(async_client, "acc_share_revoked", "shared@example.com", access_exp=int(time.time()) + 3600)
    _fail_refresh(monkeypatch, lambda: RefreshError("invalid_grant", "revoked", True))
    events = _spy_audit(monkeypatch)

    response = await _share_request(async_client)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "account_reauth_required"
    assert events == []


@pytest.mark.parametrize("status", [AccountStatus.REAUTH_REQUIRED, AccountStatus.DEACTIVATED])
@pytest.mark.asyncio
async def test_auth_share_returns_503_for_unshareable_accounts(async_client, share_settings, status) -> None:
    share_settings()
    local_id = await _import(async_client, "acc_share_unshareable", "shared@example.com")
    await _set_status(local_id, status)

    response = await _share_request(async_client)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "account_reauth_required"


@pytest.mark.asyncio
async def test_auth_share_serves_a_paused_account(async_client, share_settings, monkeypatch) -> None:
    share_settings()
    local_id = await _import(async_client, "acc_share_paused", "shared@example.com")
    await _set_status(local_id, AccountStatus.PAUSED)
    events = _spy_audit(monkeypatch)

    response = await _share_request(async_client)

    assert response.status_code == 200
    assert response.json()["tokens"]["refresh_token"] == ""
    assert events == ["account_auth_shared"]


@pytest.mark.asyncio
async def test_auth_share_stops_when_account_disappears_during_refresh(
    async_client, share_settings, monkeypatch
) -> None:
    share_settings()
    access_exp = int(time.time()) + 3600
    local_id = await _import(async_client, "acc_share_deleted", "shared@example.com", access_exp=access_exp)
    events = _spy_audit(monkeypatch)

    async def fake_ensure_fresh(self, account, *, force: bool = False):
        del self, account, force
        async with SessionLocal() as session:
            await session.execute(delete(Account).where(Account.id == local_id))
            await session.commit()
        raise RefreshError("transport_error", "boom", False)

    monkeypatch.setattr(AuthManager, "ensure_fresh", fake_ensure_fresh)

    response = await _share_request(async_client)

    assert response.status_code == 404
    assert _access_token("acc_share_deleted", "shared@example.com", access_exp=access_exp) not in response.text
    assert events == []


@pytest.mark.asyncio
async def test_auth_share_stops_when_refresh_returns_a_reauth_account(
    async_client, share_settings, monkeypatch
) -> None:
    share_settings()
    access_exp = int(time.time()) + 3600
    local_id = await _import(async_client, "acc_share_turned_reauth", "shared@example.com", access_exp=access_exp)
    events = _spy_audit(monkeypatch)

    async def fake_ensure_fresh(self, account, *, force: bool = False):
        del self, force
        await _set_status(local_id, AccountStatus.REAUTH_REQUIRED)
        return account

    monkeypatch.setattr(AuthManager, "ensure_fresh", fake_ensure_fresh)

    response = await _share_request(async_client)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "account_reauth_required"
    assert _access_token("acc_share_turned_reauth", "shared@example.com", access_exp=access_exp) not in response.text
    assert events == []


@pytest.mark.asyncio
async def test_auth_share_stops_when_account_deactivates_during_fallback(
    async_client, share_settings, monkeypatch
) -> None:
    share_settings()
    access_exp = int(time.time()) + 3600
    local_id = await _import(async_client, "acc_share_turned_off", "shared@example.com", access_exp=access_exp)
    events = _spy_audit(monkeypatch)

    async def fake_ensure_fresh(self, account, *, force: bool = False):
        del self, account, force
        await _set_status(local_id, AccountStatus.DEACTIVATED)
        raise aiohttp.ClientConnectionError("boom")

    monkeypatch.setattr(AuthManager, "ensure_fresh", fake_ensure_fresh)

    response = await _share_request(async_client)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "account_reauth_required"
    assert _access_token("acc_share_turned_off", "shared@example.com", access_exp=access_exp) not in response.text
    assert events == []


@pytest.mark.asyncio
async def test_auth_share_sanitizes_unknown_upstream_refresh_error_codes(
    async_client, share_settings, monkeypatch, caplog
) -> None:
    share_settings()
    await _import(async_client, "acc_share_sentinel", "shared@example.com", access_exp=int(time.time()) + 3600)
    _fail_refresh(monkeypatch, lambda: RefreshError("sk-sentinel-SECRET123", "boom", False))
    caplog.set_level(logging.WARNING, logger="app.modules.accounts.service")

    response = await _share_request(async_client)

    assert response.status_code == 200
    assert "code=unrecognized" in caplog.text
    assert "sk-sentinel-SECRET123" not in caplog.text


@pytest.mark.parametrize(("remaining_ms", "expected_status"), [(300_000, 503), (300_001, 200)])
@pytest.mark.asyncio
async def test_auth_share_fallback_threshold_is_millisecond_exact(
    async_client, share_settings, monkeypatch, remaining_ms, expected_status
) -> None:
    share_settings()
    fixed_now = datetime(2026, 12, 12, 9, 0, 0, 750_000)
    monkeypatch.setattr("app.modules.accounts.service.utcnow", lambda: fixed_now)
    fixed_epoch = naive_utc_to_epoch(fixed_now) + fixed_now.microsecond / 1_000_000
    access_exp = fixed_epoch + remaining_ms / 1000
    await _import(
        async_client,
        f"acc_share_boundary_{remaining_ms}",
        "shared@example.com",
        access_exp=access_exp,
    )
    _fail_refresh(monkeypatch, lambda: RefreshError("transport_error", "boom", False))

    response = await _share_request(async_client)

    assert response.status_code == expected_status
