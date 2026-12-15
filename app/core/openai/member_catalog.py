"""Model catalogs of codex-lb upstream members, one per member, held in memory by every process.

A member is eligible for a model only when the slug is in its own catalog.
Plan-grouped registry entries never cover members. Each process refreshes its
members itself (no leader, no persisted snapshot). A member never fetched is
eligible for nothing; after failed refreshes its last catalog is kept for
``MEMBER_CATALOG_MAX_AGE_SECONDS`` and then dropped.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select

from app.core.clients.model_fetcher import ModelFetchError, fetch_member_model_slugs
from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.codex_lb_member import ACCOUNT_KIND_CODEX_LB, is_member_held, member_backend_base_url
from app.modules.proxy.account_cache import get_account_selection_cache

logger = logging.getLogger(__name__)

MEMBER_CATALOG_MAX_AGE_SECONDS: Final = 3600


@dataclass(frozen=True, slots=True)
class _Catalog:
    slugs: frozenset[str]
    fetched_at: float


_catalogs: dict[str, _Catalog] = {}


def member_catalog_allows(account_id: str, model: str, *, now: float | None = None) -> bool:
    catalog = _catalogs.get(account_id)
    if catalog is None:
        return False
    if (time.time() if now is None else now) - catalog.fetched_at > MEMBER_CATALOG_MAX_AGE_SECONDS:
        return False
    return model.strip().lower() in catalog.slugs


def store_member_catalog(account_id: str, slugs: set[str] | frozenset[str], *, fetched_at: float | None = None) -> None:
    _catalogs[account_id] = _Catalog(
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


async def _fresh_request_target(account_id: str) -> tuple[str, str] | None:
    """(backend base URL, key) from the member's row as it is now, or None when it must get no request.

    Read right before each fetch: a member deleted (key wiped), held or given a
    new key while an earlier member's request was in flight is judged, and
    called, by its current row only.
    """
    async with get_background_session() as session:
        member = await session.scalar(select(Account).where(Account.id == account_id, *_ROUTABLE_MEMBER))
        if member is None or not member.upstream_base_url or is_member_held(member):
            return None
        return member_backend_base_url(member), TokenEncryptor().decrypt(member.access_token_encrypted)


async def refresh_member_catalogs() -> None:
    """Fetch the catalog of every routable, unheld member; a failure keeps that member's previous catalog."""
    async with get_background_session() as session:
        member_ids = list(await session.scalars(select(Account.id).where(*_ROUTABLE_MEMBER)))
    changed = False
    for account_id in set(_catalogs) - set(member_ids):
        del _catalogs[account_id]
        changed = True
    for account_id in member_ids:
        target = await _fresh_request_target(account_id)
        if target is None:
            # A held member keeps its last catalog, which keeps aging meanwhile.
            continue
        try:
            slugs = await fetch_member_model_slugs(*target)
        except ModelFetchError as exc:
            logger.warning(
                "codex-lb member catalog refresh failed account_id=%s status=%s", account_id, exc.status_code
            )
            continue
        previous = _catalogs.get(account_id)
        store_member_catalog(account_id, slugs)
        changed = changed or previous is None or previous.slugs != _catalogs[account_id].slugs
    if changed:
        get_account_selection_cache().invalidate()
