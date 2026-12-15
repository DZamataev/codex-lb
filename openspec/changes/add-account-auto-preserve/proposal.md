# add-account-auto-preserve

## Why

The 24h error summary (`add-account-error-summary`) makes one misbehaving account or
`codex_lb` pool member visible, but moving it to `preserve` still waits for an operator to
notice the chip. A member that keeps answering `server_is_overloaded`, 5xx, broken streams or
auth rejections keeps taking first-choice traffic in the meantime. Operators want the pool to
step such an account back on its own, while their own routing decisions stay binding.

## What Changes

- Add a per-account opt-in flag `auto_preserve_enabled` (default on for new `codex_lb`
  members and backfilled on for existing members, off for ChatGPT accounts), toggled through
  `PUT /api/accounts/{account_id}/auto-preserve` (`accounts:write`) and the account detail.
- A leader-only background pass every 60 seconds evaluates visible accounts with the flag on
  whose routing policy is not `preserve`. It counts the account's own faults — error classes
  `auth`, `overloaded`, `server_error`, `stream_broken` from the shared 24h classification —
  over non-cancelled attempts in `[max(now - 24h, auto_preserve_armed_at), now)`.
- When faults reach the chip's alert floor (`>= 20` faults and `>= 10%` of attempts, exact
  integers), the pass sets `routing_policy = 'preserve'` and records the switch time, the
  previous policy, the fault/attempt counts and up to three top fault codes, invalidates the
  account selection cache and logs a WARNING with the account id.
- Return is manual only. Any operator routing-policy change, and turning the flag on, clears
  the marker and re-arms (`auto_preserve_armed_at = now`) so the same history cannot re-trigger;
  turning the flag off clears the marker.
- Dashboard: account detail shows the "Auto-preserve on errors" toggle and an
  "Auto-preserved …" notice (when, counts, rate, top code, previous policy) next to the routing
  policy; the account list marks an automatic `preserve` badge with a small "auto".

## Impact

- One additive Alembic revision (`20261217_000000_add_account_auto_preserve`) on `accounts`;
  reversible downgrade. No new setting, no new dependency.
- The chip itself and the error-summary API are unchanged; the thresholds are shared backend
  constants mirroring the chip.
- Manual routing-policy changes are not audited today, so automatic switches are not audited
  either; they are logged at WARNING.
