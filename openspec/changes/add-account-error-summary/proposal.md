# add-account-error-summary

## Why

An account can fail a large share of its attempts while the pool error rate stays low — the
`server_is_overloaded` pattern on one account against a healthy team account is the motivating
case. Until now the dashboard only showed pool-wide error metrics and per-request rows, so spotting
one misbehaving account meant paging through request logs. Operators also need to decide whether
an account (including a `codex_lb` pool member) should move to `preserve` without an automated
rule or a hint.

## What Changes

- Add `GET /api/accounts/error-summary`: a read-only dashboard view over raw `request_logs`
  attempts in `[now - 24h, now)`, gated by the existing dashboard session and `accounts:read`.
- Classify failed attempts into fixed classes (`auth`, `rate_limit`, `quota`, `overloaded`,
  `server_error`, `stream_broken`, `continuity`, `member_capacity`, `policy`, `other`) with up to
  three top codes per class, plus last error time/code and a fleet error rate.
- Show a dashboard account-card / account-list chip when the frozen rule matches:
  `errorCount >= 20 AND (errorRate >= 0.10 OR (fleetErrorRate > 0 AND errorRate >= 3 × fleetErrorRate))`.
  No "consider preserve" hint and no automation.
- Add an "Errors (24h)" panel in account detail with classes, top codes, last error, the routing
  policy selector, and a Request Logs link filtered to the account, last 24h, and the
  `error`, `rate_limit`, and `quota` statuses.
- Reuse the Request Logs cancellation rule (`status = 'cancelled'`, and legacy
  `status = 'error'` with `error_code = 'interrupted'`): cancelled rows are counted separately
  and excluded from the error numerator and request denominator.

## Impact

- New dashboard API route, no schema or settings change, no new dependency.
- v1 is deliberately one raw 24h view plus dashboard UI: no 7d view, no fleet/watcher API change,
  no per-account Prometheus labels, and no configurable thresholds.
- Raw 24h scans use `idx_logs_account_time` per non-deleted account; soft-deleted rows,
  `account_id IS NULL` rows, and accounts pending deletion are excluded. Paused accounts and
  members remain visible.
