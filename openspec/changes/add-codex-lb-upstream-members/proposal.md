## Why

The operator runs a second codex-lb instance (reached as the `codex-lb-oneclick` provider) and wants it to serve
as one ordinary member of this instance's account pool: selectable next to ChatGPT accounts, ranked by the
existing per-account routing policy (`burn_first` while it works well, `preserve` while it errors), and visible on
the Accounts page with its own quota and health.

## What Changes

- An account row gains a `kind`: `chatgpt` (an OAuth seat, unchanged) or `codex_lb` (another codex-lb origin plus
  an API key). Members are added, renamed and re-keyed from the Accounts page; their origin is immutable.
- Members are selectable only on the Codex-native response paths (HTTP/SSE, `/v1/responses`, forced HTTP, direct
  WebSocket, HTTP bridge, compaction) and the dashboard completion probe. Every other path never sees them.
- A member that rejects its key, reports no capacity or exhausts its own key limit is put on a temporary hold,
  never deactivated. The hold is stored in the database, so every replica honors it.
- Members report quota through the peer's `/v1/usage`. That quota drives selection and the member card only; pool
  aggregates (`/backend-api/wham/usage`, `/v1/usage`, WebSocket `codex.rate_limits`, dashboard totals) stay
  ChatGPT-only.
- Member requests never refresh OAuth tokens, never follow redirects, never use native egress and never leak the
  member key or the member's rate-limit frames to clients.
- ChatGPT-only operator actions (auth export, wake-up probe, reset credits, subscription info, limit warm-up,
  OAuth re-auth, auth share) refuse members with `409 unsupported_for_codex_lb_member`.

## Capabilities

### New Capabilities

- `upstream-pool-members`: member accounts, management API, eligibility, hold lifecycle, transport and error
  contracts.

### Modified Capabilities

- `account-routing`: the member eligibility flag and the hold as a hard routing block.
- `live-usage-ingestion`: member responses are not ingested as live usage.
- `usage-refresh-policy`: the member `/v1/usage` poll and its freshness rules.
- `model-catalog-compat`: per-member catalogs gate member eligibility; public listings are unchanged.
- `api-keys`, `account-pool-usage-v1-usage`: pool aggregates are ChatGPT-only.
- `account-auth-export`: members are never exported or shared.
- `responses-api-compat`: member error normalization and pass-through.

## Impact

- Database: additive columns on `accounts` and `usage_history` (migration
  `20261216_000000_add_codex_lb_upstream_members`). Downgrade refuses while members exist.
- Dashboard: Accounts page dialog, list badge and member card.
- Zero-config: nothing changes until an operator adds a member. No new settings or environment variables.
