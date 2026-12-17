# fix-member-failover

## Why

A `codex_lb` pool member (another codex-lb, e.g. a `burn_first` upstream balancer) can stop serving while its
card still reads healthy, and a request that starts on it does not move on:

- The member's `/v1/usage` reports an exhausted API-key limit in `limits[]` (`source: "api_key_limit"`,
  `remaining_value: 0`), but the usage poll reads only `upstream_limits` credits, so no hold is placed and the
  card shows the member's account-pool usage (a few percent).
- The member model catalog is in memory only. When `/backend-api/codex/models` answers the key-limit 429, the
  refresh logs a warning and keeps no catalog, so after a restart the member is eligible for no model at all —
  silently, with nothing on its card.
- When a member fails a request before any output (key limit, rejected key, no capacity), the same client
  request is not retried on another account, and the hard-key durable bridge row created for that failed attempt
  pins the thread to the member (`continuity_owner_unavailable` → `previous_response_owner_unavailable`).
- Request-path owner retirement and the stale-owner sweep look only at `Account.status`; a held member stays
  `active`, so a thread pinned to it is never released. Every refusal to rebind is silent.

Observed in production on 2026-12-17 (fork evidence: member key-limit 429 since 06:03 UTC, member out of rotation
after the 06:34 restart, 29 client errors on one thread).

## What Changes (phase 1)

- Usage poll: an exhausted `api_key_limit` entry places a `KEY_LIMIT` hold until its reset; a newer positive
  observation clears it; unknown data changes nothing. One shared key-limit deadline function serves the request
  path, the usage poll and the catalog refresh.
- Catalog refresh: a key-limit 429 places the `KEY_LIMIT` hold and 401/403 the `AUTH` hold, bound to the key
  generation observed before the fetch; bounded, sanitized error parsing; catalog cache and last error keyed by
  key generation.
- Member account API and card: per-worker catalog state (`ok` / `empty` / `stale` / `missing`, fetched time, model
  count, last error kind) shown next to any hold.
- Same-request failover: a member's failure before dispatch, or its confirmed rejection from a closed list before
  any output, retries the request once on another eligible account (member excluded locally at once); ambiguous
  outcomes are not retried. A hard-key durable row created for an attempt that failed before dispatch does not
  keep the member as owner.
- Request-path owner retirement treats a member with an active hold as unavailable; the stale-owner sweep keeps its
  reset rule and treats only long holds (`AUTH`, or `KEY_LIMIT` with `until` beyond the sweep window) as
  unavailable.
- Every rebind decision logs one `http_bridge_event` with its outcome and reason, without payloads.

Phase 2 (separate change): continuity rebind of long Codex threads off unavailable owners (Codex-compatible
account-neutral replay proof).

## Impact

- No migration expected (holds already persist in `member_hold_*`). If hold provenance needs a column, it gets its
  own reversible Alembic revision.
- Capabilities: `upstream-pool-members` (from the unarchived `add-codex-lb-upstream-members`),
  `usage-refresh-policy`, `model-catalog-compat`, `responses-api-compat`, `sticky-session-operations`,
  `account-routing` — delta specs live under `specs/`.
