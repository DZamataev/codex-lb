# Context: add-account-error-summary

- **Attempt semantics.** A raw `request_logs` row is one attempt: a failed member
  or account attempt followed by a successful failover is two rows. The 24h view
  therefore reads raw rows rather than rollups, which would not carry the exact
  per-attempt error code and message needed for classification.
- **Source query.** Accounts are listed once; each non-deleted account runs an
  indexed grouped query on `request_logs` with `account_id = ?` and
  `requested_at >= since AND requested_at < now`, matching
  `idx_logs_account_time` (verified by SQLite `EXPLAIN QUERY PLAN` in tests).
  Grouping is by status, both error codes, upstream status, and the error
  message only when an `upstream_unavailable` code is present, so arbitrary
  messages do not blow up the group count.
- **Cancellation reuse.** The Request Logs mapper treats `status='cancelled'`
  and legacy `error/interrupted` as cancelled. The summary uses the same rule
  so a legacy interruption neither inflates errors nor sits in the denominator.
- **Frozen chip thresholds.** `20` errors, `10%`, and `3×` are constants in the
  frontend, not settings. The rule compares integer counts exactly:
  `errorCount * 10 >= requestCount` and
  `errorCount * fleetRequestCount >= 3 * fleetErrorCount * requestCount`;
  `fleetErrorCount`/`fleetRequestCount` are exposed in the API alongside
  `fleetErrorRate` so there is no floating-point tolerance.
- **Routing policy selector.** The Errors panel does not render a routing
  selector; the existing selector in AccountActions remains the only one. No
  automation or "consider preserve" recommendation is added.
- **Access gating.** Both the query (`enabled`) and the chip/panel rendering are
  gated on `accounts:read` via `usePermission`. `access-cache-eviction.ts`
  evicts `["accounts", "error-summary"]` when `accounts:read` is lost or the
  signed-in account changes, mirroring the existing write-only/users:manage
  pattern. A 403 response while the client still holds `accounts:read` clears
  only the still-current query instance's cached data (behind the abort signal
  and query-instance identity guard) before surfacing the error state; a late
  403 from an evicted or cancelled query cannot clear a replacement query.
- **Classifier order.** Known specific codes are considered first, then the
  recorded HTTP status (401/403 auth, 429 rate_limit, 5xx server_error), then
  the generic placeholders (`upstream_error`, `server_error`). This keeps a
  plain-body 429 normalized to `upstream_error` classified as `rate_limit`.
- **Loading/error panel.** The panel renders its shell while pending (loading
  text) and on failure (error alert), and stays hidden only when the principal
  lacks `accounts:read`.
- **Request Logs link.** The dashboard reads repeated `accountId` and `status`
  query parameters (`getAll`), not bracketed names, so the link carries
  `accountId=<id>&status=error&status=rate_limit&status=quota&timeframe=24h`.
  All three statuses are required because `rate_limit` and `quota` are displayed
  as separate statuses from `error` by the Request Logs mapper.
- **Internationalization.** All new visible strings are added to the four
  locale JSON files (`en`, `ja`, `ko`, `zh-CN`) with matching keys.
