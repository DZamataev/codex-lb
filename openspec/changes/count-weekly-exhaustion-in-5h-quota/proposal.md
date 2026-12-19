## Why

An account whose weekly (secondary) window is exhausted cannot serve requests:
selection already marks it `quota_exceeded` until the weekly reset. Every 5h
figure codex-lb shows or serves still counted that account's untouched 5h
window as free capacity. With one team account at 100 % 5h and three accounts
at 100 % weekly, `GET /backend-api/wham/usage` reported 44 % 5h used (56 %
left) and Codex clients such as T3 Code showed session capacity the pool
did not have. The dashboard cards showed 24 % and 100 % 5h left on the two
`Quota exceeded` accounts. The weekly percent also read 78 instead of 79 because
float noise (78.99999999999999) was truncated.

## What Changes

- An account whose weekly window is exhausted, whose weekly reset has not
  elapsed, and which has no usable credit override (the `apply_usage_quota`
  rule) counts as 100 % 5h used, with the weekly reset as its 5h reset.
- The rule applies to every pooled 5h figure: `/backend-api/wham/usage`,
  `/api/codex/usage` (pool and API-key paths), `x-codex-primary-*` headers and
  relayed `codex.rate_limits` events, `/v1/usage` (`account_pool_usage.primary`
  and the aggregate 5h limit), API-key pooled credits, and the dashboard
  overview and usage summaries.
- The per-account quota (`/api/accounts`, dashboard overview accounts) shows 0 %
  5h remaining while the weekly window is exhausted.
- Codex-shaped whole percents still truncate, but no longer lose a point to
  float noise.
- Unchanged: weekly and monthly figures, member exclusion from pool totals,
  credit-override accounts, elapsed weekly windows, account selection.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `api-keys`: Codex-shaped pool rate limits count weekly exhaustion in the 5h
  window and report whole percents without float noise.
- `account-pool-usage-v1-usage`: `/v1/usage` pooled 5h figures count weekly
  exhaustion.
- `account-quota-presentation`: per-account and dashboard pooled 5h quota count
  weekly exhaustion.
- `frontend-architecture`: an elapsed 5h sample under an exhausted weekly window
  shows 0 % instead of absent.

## Impact

- Code: `app/core/usage` (one helper), the pool aggregates in proxy, API-key,
  dashboard and usage services, the account summary mapper, Codex percent
  conversion.
- APIs: 5h values change only for pools with weekly-exhausted accounts. No
  schema, setting or migration change. Frontend unchanged (it renders the
  backend values).
