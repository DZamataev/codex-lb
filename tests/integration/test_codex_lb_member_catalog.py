"""Member model discovery through the HTTP client, selection and the Accounts API."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from sqlalchemy import delete

from app.core.clients import model_fetcher
from app.core.clients.model_fetcher import MemberModelFetchError, ModelFetchError, fetch_member_model_slugs
from app.core.crypto import TokenEncryptor
from app.core.openai import member_catalog
from app.core.openai.member_catalog import (
    clear_member_catalogs,
    member_catalog_allows,
    refresh_member_catalogs,
    store_member_catalog,
)
from app.db.models import Account
from app.db.session import SessionLocal
from app.modules.accounts import codex_lb_usage
from app.modules.accounts.codex_lb_member import member_hold
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.load_balancer import LoadBalancer
from tests.integration.test_codex_lb_member_selection import (
    _MEMBER_ID,
    _MEMBER_KEY,
    _member,
    _registry_with,
    _repo_factory,
    _seed,
)
from tests.integration.test_codex_lb_member_usage import _load_member

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# A reset a week after the test run, so the message reset always falls inside the 35-day bound.
_RESET = int(time.time()) + 7 * 86400
_WEEKLY = (
    "API key cost_usd weekly limit exceeded. Usage resets at "
    f"{datetime.fromtimestamp(_RESET, tz=timezone.utc):%Y-%m-%dT%H:%M:%S}.710063Z."
)
_MODEL = "gpt-5.2"


@pytest.fixture(autouse=True)
def _clear_catalogs():
    clear_member_catalogs()
    yield
    clear_member_catalogs()


def _body(message: str = _WEEKLY, code: str = "rate_limit_exceeded") -> bytes:
    return json.dumps({"error": {"message": message, "type": "rate_limit_error", "code": code}}).encode()


async def _summary(client):
    response = await client.get("/api/accounts")
    assert response.status_code == 200 and _MEMBER_KEY not in response.text
    return next(row for row in response.json()["accounts"] if row["accountId"] == _MEMBER_ID)


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (429, _body(), "key_limit"),
        (429, _body("API key credits daily limit exceeded"), "key_limit"),
        (429, _body("slow down"), "rate_limit"),
        (429, _body(_WEEKLY, _MEMBER_KEY), "rate_limit"),
        (429, _body(_WEEKLY + _MEMBER_KEY), "key_limit"),
        (429, b"{bad", "rate_limit"),
        (429, _body() + b" " * 16384, "rate_limit"),
        (429, _body() + b" " * (16384 - len(_body())), "key_limit"),
        (429, _body() + b" " * (16384 - len(_body())) + b"x", "rate_limit"),
        (401, _body(), "auth"),
        (403, _body(), "auth"),
        (302, _body(), "other"),
        (503, _body(), "server"),
    ],
)
async def test_catalog_http_failure(async_client, caplog, monkeypatch, status, body, kind):
    async def handler(request):
        response = web.StreamResponse(status=status, headers={"Retry-After": "900"})
        await response.prepare(request)
        await response.write(body[:9])
        await asyncio.sleep(0)
        await response.write(body[9:])
        await asyncio.sleep(0.05)  # the terminating chunk arrives after the whole body
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_get("/backend-api/codex/models", handler)
    async with TestServer(app, host="127.0.0.1") as server:
        origin = f"http://127.0.0.1:{server.port}"
        member = _member()
        member.upstream_base_url = origin
        await _seed(member)
        reset = _RESET
        received = reset - 7 * 86400
        with monkeypatch.context() as patch, pytest.raises(MemberModelFetchError) as caught:
            patch.setattr(model_fetcher, "time", SimpleNamespace(time=lambda: received))
            await fetch_member_model_slugs(f"{origin}/backend-api", _MEMBER_KEY)
        error = caught.value
        assert error.status_code == status
        if kind == "key_limit":
            assert error.failure and error.failure.code == "member_key_limit"
            assert error.failure.hold_until == (reset if _WEEKLY.encode() in body else received + 900)
        else:
            assert error.failure is None
        assert _MEMBER_KEY not in repr(error) + repr(vars(error))
        assert _WEEKLY not in repr(error) + repr(vars(error))
        now = int(time.time())
        await refresh_member_catalogs()
    summary = await _summary(async_client)
    catalog = summary["catalog"]
    assert catalog["state"] == "missing" and catalog["fetchedAt"] is None and catalog["modelCount"] == 0
    error_at = catalog["lastError"]["at"]
    assert datetime.fromisoformat(error_at).tzinfo == timezone.utc
    assert catalog["lastError"] == {"status": status, "kind": kind, "at": error_at}
    assert _MEMBER_KEY not in caplog.text and _WEEKLY not in caplog.text
    hold = member_hold(await _load_member())
    if kind in {"key_limit", "auth"}:
        assert hold and hold.reason.value == kind and summary["memberHold"]["reason"] == kind
        if kind == "key_limit":
            if _WEEKLY.encode() in body:
                assert hold.until == reset
            else:
                assert hold.until and now + 900 <= hold.until <= int(time.time()) + 900
    else:
        assert hold is None


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("remove", [False, True])
async def test_catalog_drops_rotated_and_deleted_results(async_client, monkeypatch, fail, remove):
    await _seed(_member())
    store_member_catalog(_MEMBER_ID, {_MODEL})

    async def fetch(url, key):
        async with SessionLocal() as session:
            if remove:
                await session.execute(delete(Account).where(Account.id == _MEMBER_ID))
                await session.commit()
            else:
                await AccountsRepository(session).update_codex_lb_member(
                    _MEMBER_ID, alias=None, access_token_encrypted=TokenEncryptor().encrypt("replacement")
                )
        if fail:
            raise ModelFetchError(403, "HTTP 403")
        return frozenset({_MODEL})

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", fetch)
    await refresh_member_catalogs()
    assert not member_catalog_allows(_MEMBER_ID, _MODEL)
    if not remove:
        summary = await _summary(async_client)
        assert summary["memberHold"] is None
        assert summary["catalog"] == {"state": "missing", "lastError": None, "modelCount": 0, "fetchedAt": None}


async def test_catalog_ttl_and_last_error(async_client, monkeypatch):
    await _seed(_member())
    await _registry_with(_MODEL)

    async def fail(url, key):
        raise ModelFetchError(0, "offline", transport_error=True)

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", fail)
    fetched = time.time()
    store_member_catalog(_MEMBER_ID, {_MODEL}, fetched_at=fetched)
    await refresh_member_catalogs()
    catalog = (await _summary(async_client))["catalog"]
    assert catalog["state"] == "ok" and catalog["lastError"]["kind"] == "network"
    assert catalog["modelCount"] == 1 and datetime.fromisoformat(catalog["fetchedAt"]).tzinfo == timezone.utc
    assert member_catalog_allows(_MEMBER_ID, _MODEL, now=fetched + 3600)
    assert not member_catalog_allows(_MEMBER_ID, _MODEL, now=fetched + 3601)
    selected = await LoadBalancer(_repo_factory).select_account(model=_MODEL, allow_codex_lb_members=True)
    assert selected.account and selected.account.id == _MEMBER_ID

    async def empty(url, key):
        return frozenset()

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", empty)
    await refresh_member_catalogs()
    catalog = (await _summary(async_client))["catalog"]
    assert catalog["state"] == "empty" and catalog["lastError"] is None
    store_member_catalog(_MEMBER_ID, set(), fetched_at=fetched - 3601)
    assert (await _summary(async_client))["catalog"]["state"] == "stale"


async def test_positive_poll_does_not_clear_a_racing_catalog_hold(async_client, monkeypatch):
    async def handler(request):
        return web.Response(body=_body("API key credits weekly limit exceeded"), status=429)

    app = web.Application()
    app.router.add_get("/backend-api/codex/models", handler)
    async with TestServer(app, host="127.0.0.1") as server:
        member = _member()
        member.upstream_base_url = f"http://127.0.0.1:{server.port}"
        await _seed(member)
        await _registry_with(_MODEL)
        store_member_catalog(_MEMBER_ID, {_MODEL})

        async def poll(origin, key):
            await refresh_member_catalogs()
            return 200, {"limits": [{"source": "api_key_limit", "remaining_value": 1}]}

        monkeypatch.setattr(codex_lb_usage, "_fetch_usage", poll)
        await codex_lb_usage.refresh_member_usage(_MEMBER_ID)
    summary = await _summary(async_client)
    assert summary["memberHold"]["reason"] == "key_limit"
    assert summary["catalog"]["lastError"]["kind"] == "key_limit"
    selected = await LoadBalancer(_repo_factory).select_account(model=_MODEL, allow_codex_lb_members=True)
    assert selected.account is None


async def test_rotation_hides_prior_success_and_error_before_another_refresh(async_client, monkeypatch):
    await _seed(_member())
    await _registry_with(_MODEL)
    store_member_catalog(_MEMBER_ID, {_MODEL})

    async def fail(url, key):
        raise ModelFetchError(503, "HTTP 503")

    monkeypatch.setattr(member_catalog, "fetch_member_model_slugs", fail)
    await refresh_member_catalogs()
    before = (await _summary(async_client))["catalog"]
    assert before["modelCount"] == 1 and before["lastError"]["kind"] == "server"
    response = await async_client.put(f"/api/accounts/{_MEMBER_ID}/codex-lb", json={"apiKey": "sk-replacement-key"})
    assert response.status_code == 200
    missing = {"state": "missing", "lastError": None, "modelCount": 0, "fetchedAt": None}
    assert response.json()["catalog"] == missing
    assert (await _summary(async_client))["catalog"] == missing
    selected = await LoadBalancer(_repo_factory).select_account(model=_MODEL, allow_codex_lb_members=True)
    assert selected.account is None
