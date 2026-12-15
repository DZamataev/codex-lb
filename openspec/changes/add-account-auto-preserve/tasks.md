# Tasks

## 1. Backend

- [x] 1.1 Migration `20261217_000000_add_account_auto_preserve`: flag, arming time, marker columns; backfill members on and armed; reversible downgrade
- [x] 1.2 Share the error-summary aggregation per account (`load_account_error_summary`, per-class code counts) and the alert floor constants
- [x] 1.3 `app/modules/accounts/auto_preserve.py`: fault classes, exact-integer rule, window start, pass with compare-and-set write, cache invalidation, WARNING log
- [x] 1.4 `AccountAutoPreserveScheduler` (leader-only, 60 s) wired into the app lifespan and the test/smoke loop seams
- [x] 1.5 Manual routing-policy writes and the toggle clear the marker and re-arm; new members default on
- [x] 1.6 `PUT /api/accounts/{account_id}/auto-preserve`; `autoPreserveEnabled` and `autoPreserve` in the accounts list

## 2. Frontend

- [x] 2.1 Schema/API/mutation for the toggle and the marker
- [x] 2.2 Account detail: toggle and "Auto-preserved" notice next to the routing policy
- [x] 2.3 Account list: "auto" on an automatic `preserve` badge
- [x] 2.4 Strings in `en`, `ja`, `ko`, `zh-CN`

## 3. Verification

- [x] 3.1 Unit tests: thresholds (19/20, 9.9%/10%), excluded classes, window start, scheduler leader gating
- [x] 3.2 Integration tests: pass flips policy and fields and invalidates the cache, skips (flag off, preserve, pending deletion, armed cutoff, >24h, cancelled rows), manual change clears and re-arms, compare-and-set race, toggle API, member default, migration up/down (SQLite and PostgreSQL)
- [x] 3.3 Vitest: notice, toggle, actions wiring, list indicator, mutation
- [x] 3.4 `make lint`, `uv run ty check`, frontend typecheck/lint
