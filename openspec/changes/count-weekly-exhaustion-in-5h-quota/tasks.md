## 1. Core rule

- [x] 1.1 Add `weekly_window_exhausted` and `apply_weekly_exhaustion_to_primary_rows` to `app/core/usage`, using the `apply_usage_quota` credit-override rule and the newest credit sample.
- [x] 1.2 Carry each usage row's credit override in `UsageWindowRow`.

## 2. Surfaces

- [x] 2.1 Apply the rule in the pool rate-limit payload and headers (`/backend-api/wham/usage`, `/api/codex/usage`, `x-codex-primary-*`, relayed `codex.rate_limits`).
- [x] 2.2 Apply it to the `/v1/usage` aggregate limits and pooled credits (also the API-key path of the Codex usage routes and the API-key list).
- [x] 2.3 Apply it to the dashboard overview summary and windows and to the usage summary and window.
- [x] 2.4 Show 0 % 5h remaining and the weekly reset on the per-account summary.
- [x] 2.5 Stop float noise from lowering Codex-shaped whole percents, including the API-key Codex usage windows.
- [x] 2.6 Record the elapsed-5h exception in `frontend-architecture` (Account quota displays hide expired windows).

## 3. Verification

- [x] 3.1 Regression at `GET /backend-api/wham/usage` (pooled and API-key callers) with the operator case.
- [x] 3.2 Route tests for `/v1/usage`, `/api/dashboard/overview`, `/api/accounts` and `/api/usage/summary`.
- [x] 3.3 Proxy-entry test proving a weekly-exhausted account with a free 5h window is not selected.
- [x] 3.4 Unit tests for the rule (elapsed weekly, credit override, newest credit sample) and the percent conversion.
- [x] 3.5 Strict OpenSpec validation of the change and canonical specs.
