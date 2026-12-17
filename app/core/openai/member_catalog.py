"""Model catalogs of codex-lb upstream members, one per member, held in memory by every process.

A member is eligible for a model only when the slug is in its own catalog.
Plan-grouped registry entries never cover members. Each process refreshes its
members itself (no leader, no persisted snapshot). A member never fetched is
eligible for nothing; after failed refreshes its last catalog is kept for
``MEMBER_CATALOG_MAX_AGE_SECONDS`` and then excluded from routing.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from typing import Final, Literal

from sqlalchemy import select

from app.core.clients.model_fetcher import MemberModelFetchError, ModelFetchError, fetch_member_model_slugs
from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.codex_lb_member import ACCOUNT_KIND_CODEX_LB, is_member_held, member_backend_base_url
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.codex_lb_errors import classify_member_failure, record_member_failure

logger = logging.getLogger(__name__)

MEMBER_CATALOG_MAX_AGE_SECONDS: Final = 3600


CatalogErrorKind = Literal["key_limit", "auth", "rate_limit", "server", "network", "other"]
CatalogState = Literal["missing", "stale", "empty", "ok"]


@dataclass(frozen=True, slots=True)
class CatalogError:
    status: int
    kind: CatalogErrorKind
    at: float


@dataclass(frozen=True, slots=True)
class MemberCatalog:
    generation: int
    slugs: frozenset[str] = frozenset()
    fetched_at: float | None = None
    last_error: CatalogError | None = None

    def state(self, now: float | None = None) -> CatalogState:
        if self.fetched_at is None:
            return "missing"
        if (time.time() if now is None else now) - self.fetched_at > MEMBER_CATALOG_MAX_AGE_SECONDS:
            return "stale"
        return "ok" if self.slugs else "empty"


_catalogs: dict[str, MemberCatalog] = {}


def member_catalog(account_id: str, generation: int) -> MemberCatalog:
    catalog = _catalogs.get(account_id)
    if catalog is None or catalog.generation != generation:
        return MemberCatalog(generation)
    return catalog


def member_catalog_allows(account_id: str, model: str, *, generation: int = 0, now: float | None = None) -> bool:
    catalog = member_catalog(account_id, generation)
    return catalog.state(now) == "ok" and model.strip().lower() in catalog.slugs


def store_member_catalog(
    account_id: str, slugs: set[str] | frozenset[str], *, generation: int = 0, fetched_at: float | None = None
) -> None:
    _catalogs[account_id] = MemberCatalog(
        generation=generation,
        slugs=frozenset(slug.strip().lower() for slug in slugs),
        fetched_at=time.time() if fetched_at is None else fetched_at,
    )


def clear_member_catalogs() -> None:
    _catalogs.clear()


# A member the catalog refresh may contact: not paused, deactivated or being deleted.
_ROUTABLE_MEMBER: Final = (
    Account.kind == ACCOUNT_KIND_CODEX_LB,
    Account.status.not_in((AccountStatus.PAUSED, AccountStatus.DEACTIVATED)),
    Account.delete_requested_at.is_(None),
)


async def _fresh_request_target(account_id: str) -> Account | None:
    """Capture credentials, generation and hold version together before each fetch.

    Read right before each fetch: a member deleted (key wiped), held or given a
    new key while an earlier member's request was in flight is judged, and
    called, by its current row only.
    """
    async with get_background_session() as session:
        member = await session.scalar(select(Account).where(Account.id == account_id, *_ROUTABLE_MEMBER))
        if member is None or not member.upstream_base_url or is_member_held(member):
            return None
        session.expunge(member)
        return member


async def _record_failure(member: Account, exc: ModelFetchError) -> CatalogError:
    now = time.time()
    status = exc.status_code
    failure = exc.failure if isinstance(exc, MemberModelFetchError) else None
    kind: CatalogErrorKind
    if status in (401, 403):
        failure = classify_member_failure(status=status, code=None, message=None)
        kind = "auth"
    elif failure is not None:
        kind = "key_limit"
    elif status == 429:
        kind = "rate_limit"
    elif exc.transport_error:
        kind = "network"
    elif 500 <= status < 600:
        kind = "server"
    else:
        kind = "other"
    if failure is not None:
        await record_member_failure(member, failure, now=now)
    return CatalogError(status, kind, now)


async def refresh_member_catalogs() -> None:
    """Fetch the catalog of every routable, unheld member; a failure keeps that member's previous catalog."""
    async with get_background_session() as session:
        member_ids = list(await session.scalars(select(Account.id).where(*_ROUTABLE_MEMBER)))
    changed = False
    for account_id in set(_catalogs) - set(member_ids):
        del _catalogs[account_id]
        changed = True
    for account_id in member_ids:
        member = await _fresh_request_target(account_id)
        if member is None:
            # A held member keeps its last catalog, which keeps aging meanwhile.
            continue
        generation = member.upstream_key_generation
        error = None
        try:
            slugs = await fetch_member_model_slugs(
                member_backend_base_url(member), TokenEncryptor().decrypt(member.access_token_encrypted)
            )
        except ModelFetchError as exc:
            error = await _record_failure(member, exc)

        # A rotation or deletion can race either the fetch or a hold write.
        async with get_background_session() as session:
            live = await session.scalar(
                select(Account.upstream_key_generation).where(Account.id == account_id, *_ROUTABLE_MEMBER)
            )
            if live != generation:
                cached = _catalogs.get(account_id)
                if cached is not None and cached.generation == generation:
                    del _catalogs[account_id]
                    changed = True
                continue
            previous = member_catalog(account_id, generation)
            if error is not None:
                _catalogs[account_id] = replace(previous, last_error=error)
                logger.warning(
                    "codex-lb member catalog refresh failed account_id=%s status=%s", account_id, error.status
                )
            else:
                store_member_catalog(account_id, slugs, generation=generation)
                changed = changed or previous.state() != "ok" or previous.slugs != _catalogs[account_id].slugs
    if changed:
        get_account_selection_cache().invalidate()
