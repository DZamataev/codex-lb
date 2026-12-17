"""codex-lb upstream members inside account selection.

A member is matched to a model by its own catalog (never by plan), skips
canonical additional-quota gating (its peer enforces its own quota), and counts
its usage only from fresh rows of its own poll.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, overload

from app.core import usage as usage_core
from app.core.openai.member_catalog import member_catalog_allows
from app.core.utils.time import naive_utc_to_epoch
from app.db.models import Account, AdditionalUsageHistory, UsageHistory
from app.modules.accounts.codex_lb_member import MEMBER_USAGE_FRESH_SECONDS, is_codex_lb
from app.modules.accounts.codex_lb_usage import is_unknown_member_window
from app.modules.proxy._load_balancer.sticky_selection import SelectionInputsProtocol

if TYPE_CHECKING:
    from app.modules.proxy.load_balancer import SelectionInputs

_UsageEntry = UsageHistory | AdditionalUsageHistory


def codex_lb_member_ids(selection_inputs: SelectionInputsProtocol) -> set[str]:
    """Every member a selection could route to or treat as an owner.

    ``select_account`` excludes them request-locally (after the shared cache)
    when the caller did not opt members in; they stay ownership evidence, so a
    member-owned session fails closed instead of being rebound.
    """
    accounts: Iterable[Account] = (
        *(selection_inputs.runtime_accounts or ()),
        *selection_inputs.effective_continuity_owner_candidates,
        *selection_inputs.accounts,
    )
    return {account.id for account in accounts if is_codex_lb(account)}


def without_ineligible_members(inputs: SelectionInputs, allowed: bool) -> tuple[SelectionInputs, set[str]]:
    """Routing pool without members unless the caller opted them in, plus the members it removed.

    Applied after the shared cache and before weekly quota discovery, so an
    ineligible member never stands in for ChatGPT capacity; the ids also join the
    request-local exclusions so a member-owned hard session fails closed at once.
    """
    if allowed:
        return inputs, set()
    member_ids = codex_lb_member_ids(inputs)
    return drop_routing_accounts(inputs, lambda account: account.id in member_ids), member_ids


def without_uncatalogued_members(accounts: list[Account], model: str | None) -> list[Account]:
    """Drop members whose own catalog lacks ``model`` (with no model, keep them all)."""
    if not model:
        return accounts
    return [
        account
        for account in accounts
        if not is_codex_lb(account)
        or member_catalog_allows(account.id, model, generation=account.upstream_key_generation)
    ]


def drop_routing_accounts(inputs: SelectionInputs, drop: Callable[[Account], bool]) -> SelectionInputs:
    """Remove accounts from the routing pool only.

    They stay continuity-owner candidates and sticky-mutation authority: losing
    routing eligibility (flag, catalog) must never make an ambiguous
    conversation look single-owner or let a request rebind a member's mapping.
    """
    routable = [account for account in inputs.accounts if not drop(account)]
    if len(routable) == len(inputs.accounts):
        return inputs
    return replace(
        inputs,
        accounts=routable,
        continuity_owner_candidates=inputs.effective_continuity_owner_candidates,
        sticky_mutation_authority_account_ids=inputs.effective_sticky_mutation_authority_account_ids,
    )


def drop_uncatalogued_routing(inputs: SelectionInputs, model: str | None) -> SelectionInputs:
    """Re-check member catalogs on a cached selection input: an expired catalog stops routing at once."""
    if not model:
        return inputs
    return drop_routing_accounts(
        inputs,
        lambda account: (
            is_codex_lb(account)
            and not member_catalog_allows(account.id, model, generation=account.upstream_key_generation)
        ),
    )


@overload
def fresh_member_usage(entry: UsageHistory | None, now: float) -> UsageHistory | None: ...


@overload
def fresh_member_usage(entry: _UsageEntry | None, now: float) -> _UsageEntry | None: ...


def fresh_member_usage(entry: _UsageEntry | None, now: float) -> _UsageEntry | None:
    """A member usage row counts only while recent, inside its window and not an omitted-window marker."""
    if entry is None or (isinstance(entry, UsageHistory) and is_unknown_member_window(entry)):
        return None
    if now - naive_utc_to_epoch(entry.recorded_at) > MEMBER_USAGE_FRESH_SECONDS:
        return None
    if entry.reset_at is not None and entry.reset_at <= now:
        return None
    return entry


def fresh_member_entries(
    primary: _UsageEntry | None,
    secondary: _UsageEntry | None,
    latest_secondary: _UsageEntry | None | object,
    *,
    now: float,
) -> tuple[_UsageEntry | None, _UsageEntry | None, _UsageEntry | None | object]:
    if isinstance(latest_secondary, UsageHistory | AdditionalUsageHistory):
        latest_secondary = fresh_member_usage(latest_secondary, now)
    return fresh_member_usage(primary, now), fresh_member_usage(secondary, now), latest_secondary


def account_capacity_credits(account: Account, member_entry: _UsageEntry | None, long_window: str) -> float | None:
    """The plan's capacity for a ChatGPT account; a member's own fresh row capacity, else unknown."""
    if is_codex_lb(account):
        return member_entry.capacity_credits if isinstance(member_entry, UsageHistory) else None
    return usage_core.capacity_for_plan(account.plan_type, long_window) or 0.0
