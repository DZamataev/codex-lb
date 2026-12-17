"""Shared contract for codex-lb upstream pool members.

A member is an ``accounts`` row with ``kind='codex_lb'``: another codex-lb
instance used as one pool member. Its API key is stored Fernet-encrypted in
``access_token_encrypted`` and ``chatgpt_account_id`` stays NULL, so every
header builder sends ``Bearer <key>`` and no ``chatgpt-account-id``.

Every member-aware module (selection, usage poll, transports, management)
imports the kinds, hold reasons, guards and errors from here, so they agree on
one definition. Spec: ``openspec/changes/add-codex-lb-upstream-members``.
"""

from __future__ import annotations

import ipaddress
import re
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol, TypedDict, TypeVar
from urllib.parse import urlsplit

import aiohttp
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Account
from app.db.session import get_background_session, sqlite_writer_section

ACCOUNT_KIND_CHATGPT: Final = "chatgpt"
ACCOUNT_KIND_CODEX_LB: Final = "codex_lb"
CODEX_LB_PLAN_TYPE: Final = "codex_lb"
CODEX_LB_ACCOUNT_ID_PREFIX: Final = "codex_lb_"

# Keyword argument of ``LoadBalancer.select_account``; default False, so members
# are selectable only at call sites that opt in explicitly.
ALLOW_CODEX_LB_MEMBERS_FLAG: Final = "allow_codex_lb_members"

# Error codes in dashboard 409 envelopes.
UNSUPPORTED_FOR_MEMBER_CODE: Final = "unsupported_for_codex_lb_member"
MEMBER_ON_HOLD_CODE: Final = "member_on_hold"
INVALID_BASE_URL_CODE: Final = "invalid_base_url"


class MemberHoldReason(StrEnum):
    AUTH = "auth"  # member answered 401/403; cleared only by a successful usage poll after hold_until
    NO_CAPACITY = "no_capacity"  # member reported no_accounts; expires at hold_until
    KEY_LIMIT = "key_limit"  # member's own per-key limit exhausted; expires at its reset


# Auth hold length per escalation level 1..5; the last step repeats.
AUTH_HOLD_STEPS_SECONDS: Final = (60, 120, 300, 600, 1800)
NO_CAPACITY_HOLD_SECONDS: Final = 60
KEY_LIMIT_MAX_HOLD_SECONDS: Final = 35 * 24 * 3600
# A member usage row older than this is unknown, never stale-but-counted.
MEMBER_USAGE_FRESH_SECONDS: Final = 600
MEMBER_UNARY_TIMEOUT: Final = aiohttp.ClientTimeout(total=30, connect=10)

_BACKEND_PATH_SUFFIXES: Final = ("/backend-api/codex", "/backend-api", "/v1")
_HOST_LABEL: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HOLD_WRITE_ATTEMPTS: Final = 3
_NUMERIC_LABEL: Final = re.compile(r"[0-9]+|0x[0-9a-f]*")


class ChatGPTCredentialRequired(Exception):
    """A ChatGPT-only action (OAuth, auth export, wham/* calls, warmups) was aimed at a member."""

    code = UNSUPPORTED_FOR_MEMBER_CODE

    def __init__(self, account_id: str) -> None:
        super().__init__(f"Account {account_id} is a codex-lb upstream member; this action needs a ChatGPT account")
        self.account_id = account_id


class MemberOnHoldError(Exception):
    """A direct sender (manual probe) targeted a member that is on hold."""

    code = MEMBER_ON_HOLD_CODE

    def __init__(self, account_id: str, hold: MemberHold) -> None:
        super().__init__(f"codex-lb upstream member {account_id} is on hold ({hold.reason})")
        self.account_id = account_id
        self.hold = hold


class InvalidMemberBaseUrl(ValueError):
    """A member base URL failed validation. The message never contains the API key."""

    code = INVALID_BASE_URL_CODE


class MemberOriginMissing(RuntimeError):
    """A member row has no origin; raised instead of falling back to chatgpt.com."""


class _KindedAccount(Protocol):
    @property
    def kind(self) -> str: ...


_AccountT = TypeVar("_AccountT", bound=_KindedAccount)


@dataclass(frozen=True, slots=True)
class MemberHold:
    reason: MemberHoldReason
    until: int | None
    level: int
    version: int
    generation: int

    def is_active(self, now: float) -> bool:
        if self.reason is MemberHoldReason.AUTH:
            # Expiry only admits the member to the next usage poll; the poll clears it.
            return True
        return self.until is not None and self.until > now

    def awaiting_check(self, now: float) -> bool:
        return self.reason is MemberHoldReason.AUTH and (self.until is None or self.until <= now)


class MemberHttpKwargs(TypedDict):
    allow_redirects: bool
    timeout: aiohttp.ClientTimeout


def is_codex_lb(account: _KindedAccount) -> bool:
    return account.kind == ACCOUNT_KIND_CODEX_LB


def require_chatgpt_account(account: Account) -> None:
    if is_codex_lb(account):
        raise ChatGPTCredentialRequired(account.id)


def pool_quota_accounts(accounts: Iterable[_AccountT]) -> list[_AccountT]:
    """Accounts whose quota counts toward pool aggregates: ChatGPT rows only."""
    return [account for account in accounts if not is_codex_lb(account)]


def member_backend_base_url(account: Account) -> str:
    """``<origin>/backend-api`` for a member; raises rather than defaulting to chatgpt.com."""
    if not is_codex_lb(account) or not account.upstream_base_url:
        raise MemberOriginMissing(f"Account {account.id} has no codex-lb member origin")
    return f"{account.upstream_base_url}/backend-api"


def member_hold(account: Account) -> MemberHold | None:
    """The stored hold record, active or not; None when the member has none."""
    if not is_codex_lb(account) or account.member_hold_reason is None:
        return None
    return MemberHold(
        reason=MemberHoldReason(account.member_hold_reason),
        until=account.member_hold_until,
        level=account.member_hold_level,
        version=account.member_hold_version,
        generation=account.upstream_key_generation,
    )


def is_member_held(account: Account, now: float | None = None) -> bool:
    hold = member_hold(account)
    return hold is not None and hold.is_active(time.time() if now is None else now)


def member_http_kwargs(*, timeout: aiohttp.ClientTimeout = MEMBER_UNARY_TIMEOUT) -> MemberHttpKwargs:
    """Request options every bearer-bearing member request uses: redirects are never followed."""
    return MemberHttpKwargs(allow_redirects=False, timeout=timeout)


def redact_member_secret(text: str, key: str | None) -> str:
    return text.replace(key, "[REDACTED]") if key else text


def new_member_account_id() -> str:
    return f"{CODEX_LB_ACCOUNT_ID_PREFIX}{uuid.uuid4().hex}"


def member_placeholder_email(account_id: str, origin: str) -> str:
    host = urlsplit(origin).hostname or "member"
    short_id = account_id.removeprefix(CODEX_LB_ACCOUNT_ID_PREFIX)[:8]
    return f"codex-lb+{short_id}@{host}.invalid"


def normalize_member_origin(raw: str, *, request_host: str | None) -> str:
    """Validate a member base URL and reduce it to the canonical origin ``https://host[:port]``.

    The URL must be ASCII as typed (internationalized hosts in their ``xn--`` form, no Unicode
    conversion); the host is lowercased and stripped of a trailing dot; port 443 is dropped.
    ``request_host`` is the dashboard request's ``Host`` header; a URL naming the same host
    (any port) would point this instance at itself.
    """
    text = raw.strip()
    if not text.isascii():
        # Checked on the text as typed: urlsplit().hostname lowercases first, which maps
        # characters such as the Kelvin sign (U+212A) onto ASCII letters.
        raise InvalidMemberBaseUrl("Base URL must be ASCII; enter an internationalized host name in its xn-- form")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise InvalidMemberBaseUrl("Base URL is not a valid URL (check the host and port)") from exc
    if parts.scheme.lower() != "https":
        raise InvalidMemberBaseUrl("Base URL must use https")
    if parts.username is not None or parts.password is not None:
        raise InvalidMemberBaseUrl("Base URL must not contain credentials")
    if parts.query or parts.fragment or text.endswith(("?", "#")):
        raise InvalidMemberBaseUrl("Base URL must not contain a query or fragment")
    if "%" in parts.netloc:
        raise InvalidMemberBaseUrl("Base URL host must not contain a zone index or percent-encoding")
    if port is not None and not 1 <= port <= 65535:
        raise InvalidMemberBaseUrl("Base URL port must be between 1 and 65535")
    host, address = _canonical_host(parts.hostname or "")
    path = parts.path.rstrip("/")
    if path and path not in _BACKEND_PATH_SUFFIXES:
        raise InvalidMemberBaseUrl(
            "Base URL must be an origin, optionally ending in /backend-api, /backend-api/codex or /v1"
        )
    if host == "localhost" or host.endswith(".localhost"):
        raise InvalidMemberBaseUrl("Base URL must not point at localhost")
    if address is not None and not address.is_global:
        raise InvalidMemberBaseUrl("Base URL must not be a private, loopback or otherwise non-global address")
    if request_host and host == _request_hostname(request_host):
        raise InvalidMemberBaseUrl("Base URL must not point at this codex-lb instance")
    netloc = f"[{host}]" if address is not None and address.version == 6 else host
    return f"https://{netloc}:{port}" if port is not None and port != 443 else f"https://{netloc}"


def _canonical_host(raw_host: str) -> tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    host = raw_host.strip().rstrip(".").lower()
    if not host:
        raise InvalidMemberBaseUrl("Base URL must name a host")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return str(address), address
    if not host.isascii():
        # No Unicode conversion here: IDNA variants disagree (faß → fass vs xn--fa-hia), so the stored
        # origin could differ from the host the HTTP client dials.
        raise InvalidMemberBaseUrl("Base URL host must be ASCII; enter an internationalized name in its xn-- form")
    ascii_host = host
    labels = ascii_host.split(".")
    if len(ascii_host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in labels):
        raise InvalidMemberBaseUrl("Base URL host is not a valid hostname")
    if _NUMERIC_LABEL.fullmatch(labels[-1]):
        # Shorthand or integer IPv4 forms (127.1, 2130706433, 0x7f.1) that resolvers treat as addresses.
        raise InvalidMemberBaseUrl("Base URL host is not a valid hostname or IP address")
    return ascii_host, None


def _request_hostname(value: str) -> str:
    value = value.strip()
    if value.startswith("["):
        host = value[1 : value.find("]")] if "]" in value else value
    else:
        host = value.rsplit(":", 1)[0] if value.count(":") == 1 else value
    try:
        return _canonical_host(host)[0]
    except InvalidMemberBaseUrl:
        return host.rstrip(".").lower()


def key_limit_deadline(*reset_candidates: int | None, now: float, retry_after_at: int | None = None) -> int:
    """First trustworthy reset or absolute Retry-After (fixed at receipt), otherwise a short hold."""
    for until in (*reset_candidates, retry_after_at):
        if type(until) is int and now < until <= now + KEY_LIMIT_MAX_HOLD_SECONDS:
            return until
    return int(now) + 60


def _next_hold(
    current: MemberHold | None,
    *,
    reason: MemberHoldReason,
    until: int | None,
    now: int,
    recovery: bool,
) -> tuple[int, int] | None:
    """(hold_until, level) for the new hold, or None when the stored hold must stay as is.

    ``recovery`` marks a usage-poll check admitted for an auth hold past its deadline (its
    version already verified by the caller): an auth failure then escalates. For an initial
    signal an existing auth hold absorbs another auth failure.
    """
    current_auth = current is not None and current.reason is MemberHoldReason.AUTH
    if reason is MemberHoldReason.AUTH:
        if current is None or not current_auth:
            return now + AUTH_HOLD_STEPS_SECONDS[0], 1
        if not recovery or (current.until is not None and current.until > now):
            # Another 401 while the hold runs changes nothing; only a failed check after it escalates.
            return None
        level = min(current.level + 1, len(AUTH_HOLD_STEPS_SECONDS))
        return now + AUTH_HOLD_STEPS_SECONDS[level - 1], level
    if current_auth:
        # A capacity signal never shortens or replaces a credential hold.
        return None
    if reason is MemberHoldReason.NO_CAPACITY:
        new_until = now + NO_CAPACITY_HOLD_SECONDS
    elif until is None:
        raise ValueError("key_limit hold needs the limit's reset time")
    else:
        new_until = until
    if new_until <= now:
        return None
    if current is not None and current.until is not None and current.until >= new_until:
        # Capacity holds only ever extend: a short no_capacity never cuts a longer key_limit.
        return None
    return new_until, 0


async def apply_member_hold(
    account_id: str,
    *,
    generation: int,
    hold_version: int,
    reason: MemberHoldReason,
    until: int | None = None,
    recovery: bool = False,
) -> MemberHold | None:
    """Record a member failure as a hold.

    ``generation`` and ``hold_version`` are ``upstream_key_generation`` and
    ``member_hold_version`` as read when the request or usage poll *started*.
    A different key generation (the key was replaced) always discards the
    result.

    ``recovery=True``: the result of a usage poll admitted for a held member
    after ``hold_until``. It is strict: any difference between the stored and
    the observed ``hold_version`` discards it (never merged as an initial
    signal), so a stale check cannot overwrite a newer hold and two concurrent
    failed checks escalate exactly once. A failed auth check on an expired
    auth hold moves one step up the 60/120/300/600/1800 s ladder.

    ``recovery=False`` (default): an initial failure signal (a request or an
    ordinary poll). It never escalates and reconciles instead of losing a
    race: if another
    hold was placed since the observation, the signal merges into it by
    precedence (auth > key_limit/no_capacity; between capacity holds the later
    deadline wins; an existing auth hold absorbs another auth failure). A hold
    that was cleared since the observation is never re-created by a stale
    signal. Without a race: no auth hold + auth → level 1 (60 s);
    ``no_capacity`` → 60 s; ``key_limit`` → until ``until``. Every write bumps
    ``member_hold_version``.

    Returns the stored hold, or None when nothing was written.
    """
    now = int(time.time())
    for _ in range(_HOLD_WRITE_ATTEMPTS):
        async with sqlite_writer_section(), get_background_session() as session:
            account = await session.scalar(
                select(Account)
                .where(
                    Account.id == account_id,
                    Account.kind == ACCOUNT_KIND_CODEX_LB,
                    Account.upstream_key_generation == generation,
                    Account.delete_requested_at.is_(None),
                )
                .execution_options(populate_existing=True)
            )
            if account is None:
                return None
            stored_version = account.member_hold_version
            current = member_hold(account)
            observed = stored_version == hold_version
            if not observed and (recovery or current is None):
                # A recovery check is only valid against the hold it observed; and a hold cleared after
                # the caller looked must not be resurrected by a stale signal.
                return None
            computed = _next_hold(current, reason=reason, until=until, now=now, recovery=recovery)
            if computed is None:
                # A request can confirm a poll's limit without extending it. Protect it from a late positive poll.
                if not (
                    reason is MemberHoldReason.KEY_LIMIT
                    and current is not None
                    and current.reason is MemberHoldReason.KEY_LIMIT
                    and account.member_hold_poll_version == stored_version
                    and current.until is not None
                    and until is not None
                    and until > now
                ):
                    return None
                computed = current.until, current.level
            hold_until, level = computed
            result = await session.execute(
                update(Account)
                .where(
                    Account.id == account_id,
                    Account.upstream_key_generation == generation,
                    Account.delete_requested_at.is_(None),
                    Account.member_hold_version == stored_version,
                )
                .values(
                    member_hold_reason=reason.value,
                    member_hold_until=hold_until,
                    member_hold_level=level,
                    member_hold_version=stored_version + 1,
                    member_hold_poll_version=None,
                )
                .returning(Account.id)
            )
            stored = result.scalar_one_or_none() is not None
            await session.commit()
        if stored:
            await _invalidate_member_routing(account_id)
            return MemberHold(
                reason=reason, until=hold_until, level=level, version=stored_version + 1, generation=generation
            )
        # A concurrent writer moved the version between read and write: re-read and reconcile again.
    return None


async def lock_member_key_generation(session: AsyncSession, account_id: str) -> int | None:
    """Current key generation of a member, row-locked for the rest of ``session``'s transaction.

    A usage writer calls this inside the transaction that stores member usage rows and writes only when the
    result equals the generation it polled with: a key replace (which bumps the generation and drops the
    member's samples) then cannot be followed by samples polled with the old key. On SQLite the writer
    section already serializes writers; ``FOR UPDATE`` is a no-op there. None when the row is not a member.
    """
    return await session.scalar(
        select(Account.upstream_key_generation)
        .where(Account.id == account_id, Account.kind == ACCOUNT_KIND_CODEX_LB)
        .with_for_update()
    )


async def clear_member_hold(account_id: str, *, generation: int, hold_version: int) -> bool:
    """Clear a hold after a successful usage poll.

    Compare-and-set on (``generation``, ``hold_version``), and only once
    ``hold_until`` has passed, so a concurrent newer hold or an early poll
    never clears it. The usage poller is the only caller.
    """
    now = int(time.time())
    async with sqlite_writer_section(), get_background_session() as session:
        result = await session.execute(
            update(Account)
            .where(
                Account.id == account_id,
                Account.kind == ACCOUNT_KIND_CODEX_LB,
                Account.upstream_key_generation == generation,
                Account.member_hold_version == hold_version,
                Account.member_hold_reason.is_not(None),
                (Account.member_hold_until.is_(None)) | (Account.member_hold_until <= now),
            )
            .values(
                member_hold_reason=None,
                member_hold_until=None,
                member_hold_level=0,
                member_hold_version=hold_version + 1,
                member_hold_poll_version=None,
            )
            .returning(Account.id)
        )
        cleared = result.scalar_one_or_none() is not None
        await session.commit()
    if cleared:
        await _invalidate_member_routing(account_id)
    return cleared


async def _invalidate_member_routing(account_id: str) -> None:
    # Lazy: account_cache imports app.core.balancer, which may import this module.
    from app.modules.proxy.account_cache import get_account_selection_cache, propagate_account_routing_change

    get_account_selection_cache().invalidate()
    await propagate_account_routing_change()
