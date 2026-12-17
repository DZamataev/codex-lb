# Keep the live model catalog while the pool is only usage-limited

## Why

The leader's model refresh read catalogs only from `active` accounts. When every
ChatGPT account hit its usage limit (`rate_limited` / `quota_exceeded`), the
refresh found no source, cleared the registry every cycle and persisted the
cleared state. `/backend-api/codex/models` and `/v1/models` then served the
static bootstrap list instead of the live catalog, and Codex clients cached that
older list until a limit reset. A usage limit blocks inference, not catalog
reads, so the live catalog was still available.

## What Changes

- A plan with no `active` account uses its `rate_limited` and `quota_exceeded`
  accounts as catalog sources, with the same per-account fetch and failover.
- A plan with any `active` account keeps exactly its current sources.
- `paused`, `reauth_required`, `deactivated` and `codex_lb` member accounts stay
  excluded. The registry still clears when no `active` or usage-limited account
  remains, and an all-plans fetch failure still keeps the snapshot until the
  store max age.
- The refresh log names the plans refreshed from usage-limited accounts.
- Account selection is unchanged: the registry only narrows candidates, and the
  balancer's status and cooldown checks still decide whether a limited account
  can serve a request.

## Capabilities

- `model-catalog-compat`: usage-limited accounts remain catalog sources for
  plans without an active account.
