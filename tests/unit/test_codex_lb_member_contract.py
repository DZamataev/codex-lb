from __future__ import annotations

import time
from datetime import datetime

import pytest

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.modules.accounts.codex_lb_member import (
    ChatGPTCredentialRequired,
    InvalidMemberBaseUrl,
    MemberHold,
    MemberHoldReason,
    MemberOriginMissing,
    member_backend_base_url,
    member_http_kwargs,
    normalize_member_origin,
    pool_quota_accounts,
    redact_member_secret,
    require_chatgpt_account,
)
from app.modules.accounts.mappers import build_account_summaries

pytestmark = pytest.mark.unit


def _account(account_id: str, *, kind: str = "chatgpt", origin: str | None = None) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        kind=kind,
        upstream_base_url=origin,
        email=f"{account_id}@example.com",
        plan_type="codex_lb" if kind == "codex_lb" else "plus",
        routing_policy="preserve",
        access_token_encrypted=encryptor.encrypt("sk-member"),
        refresh_token_encrypted=encryptor.encrypt(""),
        id_token_encrypted=encryptor.encrypt(""),
        last_refresh=datetime(2026, 12, 15),
        status=AccountStatus.ACTIVE,
        upstream_key_generation=0,
        member_hold_level=0,
        member_hold_version=0,
    )


@pytest.mark.parametrize(
    ("raw", "origin"),
    [
        ("https://clb.example.com", "https://clb.example.com"),
        ("https://CLB.example.com:443/backend-api/", "https://clb.example.com"),
        ("  https://clb.example.com:8443/v1  ", "https://clb.example.com:8443"),
        ("https://[2606:4700::1111]/backend-api/codex", "https://[2606:4700::1111]"),
        ("https://8.8.8.8", "https://8.8.8.8"),
        ("https://XN--Bcher-KVA.Example./v1", "https://xn--bcher-kva.example"),
        ("https://[2606:4700:0::1111]:8443", "https://[2606:4700::1111]:8443"),
    ],
)
def test_normalize_member_origin_reduces_to_origin(raw: str, origin: str) -> None:
    assert normalize_member_origin(raw, request_host="dashboard.example.com:2455") == origin


@pytest.mark.parametrize(
    ("raw", "request_host"),
    [
        ("https://dashboard.example.com:9999", "dashboard.example.com:2455"),
        ("https://[fd00::1]", None),
        ("https://192.168.1.10", None),
        ("https://clb.example.com/backend-api/codex/responses", None),
        ("https://clb.example.com:99999", None),
        ("https://clb.example.com:0", None),
        ("https://bad host.example.com", None),
        ("https://under_score.example.com", None),
        ("https://127.1", None),
        ("https://2130706433", None),
        ("https://0x7f.1", None),
        ("https://xn--bcher-kva.example", "XN--BCHER-KVA.example.:2455"),
        ("https://[2606:4700::1111]", "[2606:4700:0::1111]:2455"),
    ],
)
def test_normalize_member_origin_rejects(raw: str, request_host: str | None) -> None:
    with pytest.raises(InvalidMemberBaseUrl):
        normalize_member_origin(raw, request_host=request_host)


def test_member_guards_and_pool_filter() -> None:
    chatgpt = _account("seat")
    member = _account("codex_lb_1", kind="codex_lb", origin="https://clb.example.com")

    assert pool_quota_accounts([chatgpt, member]) == [chatgpt]
    assert member_backend_base_url(member) == "https://clb.example.com/backend-api"
    with pytest.raises(MemberOriginMissing):
        member_backend_base_url(chatgpt)
    with pytest.raises(MemberOriginMissing):
        member_backend_base_url(_account("codex_lb_2", kind="codex_lb"))
    require_chatgpt_account(chatgpt)
    with pytest.raises(ChatGPTCredentialRequired) as raised:
        require_chatgpt_account(member)
    assert raised.value.code == "unsupported_for_codex_lb_member"
    assert member_http_kwargs()["allow_redirects"] is False
    assert redact_member_secret("Bearer sk-member rejected", "sk-member") == "Bearer [REDACTED] rejected"
    assert redact_member_secret("text", None) == "text"


def test_hold_activity_by_reason() -> None:
    auth = MemberHold(reason=MemberHoldReason.AUTH, until=100, level=1, version=1, generation=0)
    capacity = MemberHold(reason=MemberHoldReason.NO_CAPACITY, until=100, level=0, version=1, generation=0)

    assert auth.is_active(50) and not auth.awaiting_check(50)
    # Past hold_until an auth hold stays until the usage poll clears it.
    assert auth.is_active(150) and auth.awaiting_check(150)
    assert capacity.is_active(50)
    assert not capacity.is_active(100)


def test_member_summary_uses_reported_capacity_and_hides_credentials() -> None:
    member = _account("codex_lb_1", kind="codex_lb", origin="https://clb.example.com")
    secondary = UsageHistory(
        account_id=member.id,
        recorded_at=utcnow(),
        window="secondary",
        used_percent=17.0,
        reset_at=int(time.time()) + 86_400,
        window_minutes=10_080,
        capacity_credits=37_800.0,
    )

    [summary] = build_account_summaries(
        accounts=[member],
        primary_usage={},
        secondary_usage={member.id: secondary},
        encryptor=TokenEncryptor(),
    )

    assert summary.kind == "codex_lb"
    assert summary.capacity_credits_secondary == 37_800.0
    assert summary.remaining_credits_secondary == pytest.approx(37_800.0 * 0.83)
    assert summary.capacity_credits_primary is None
    assert summary.auth is None
    assert summary.api_key_configured is True
    assert summary.member_usage_stale_since is None
    assert "sk-member" not in summary.model_dump_json()


@pytest.mark.parametrize(
    "raw",
    ["https://faß.example", "https://Bücher.example/v1", "https://clb.exämple.com", "https://\u212a.example"],
)
def test_normalize_member_origin_rejects_non_ascii_hosts_with_a_punycode_hint(raw: str) -> None:
    with pytest.raises(InvalidMemberBaseUrl, match="xn--"):
        normalize_member_origin(raw, request_host=None)


@pytest.mark.parametrize(
    "raw", ["https://[2606:4700::1111%251]", "https://[2606:4700::1111%eth0]", "https://[fe80::1%25en0]"]
)
def test_normalize_member_origin_rejects_scoped_ipv6_literals(raw: str) -> None:
    with pytest.raises(InvalidMemberBaseUrl, match="zone"):
        normalize_member_origin(raw, request_host=None)
