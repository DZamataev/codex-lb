# Tasks

## 1. Backend

- [x] 1.1 Add `app/modules/request_logs/error_summary.py`: 24h indexed aggregation, cancellation rule reuse, error classification (specific codes → HTTP status → generic placeholders), class/top-code ordering, fleet rate/counts
- [x] 1.2 Add `app/modules/accounts/error_summary_api.py`: `GET /api/accounts/error-summary` with dashboard session and `accounts:read`, camelCase response models
- [x] 1.3 Register the new router in `app/main.py`
- [x] 1.4 Unit tests for classification table, cancellation rule, effective code, owner message
- [x] 1.5 Integration tests: incident +1 pattern (1303/243/174 vs healthy 2.2%), cancelled/legacy interrupted denominator, deleted rows excluded/paused kept, SQLite EXPLAIN uses `idx_logs_account_time`, permission gate

## 2. Frontend

- [x] 2.1 Add `frontend/src/features/accounts/error-summary-api.ts`: zod schemas, fetch function, query hook gated on `accounts:read`, exact-integer chip rule, 403 cache clearing
- [x] 2.2 Add `frontend/src/features/accounts/components/account-error-summary.tsx`: chip and Errors (24h) panel with classes, top codes, last error, Request Logs link, loading/error states, permission-gated render
- [x] 2.3 Wire the panel into `account-detail.tsx` and the chip into dashboard `account-card.tsx`
- [x] 2.4 Apply the chip to `account-list-item.tsx` on top of T1's version and verify via the Accounts page test
- [x] 2.5 Vitest coverage for exact chip boundaries (19 vs 20, exactly 10%, exactly 3×, empty baseline), chip render, panel contents/link/loading/error, access downgrade eviction and 403 cache clearing

## 3. Verification

- [x] 3.1 Targeted pytest against the throwaway DB
- [x] 3.2 `uv run ruff check .`, `uv run ruff format --check .`, `make lint`, `uv run ty check`
- [x] 3.3 Frontend `bun run typecheck` and targeted vitest for touched files; locale key parity
- [x] 3.5 Evict cached error summary on `accounts:read` loss in `access-cache-eviction.ts`; add new strings to all four locale JSON files
- [x] 3.4 PostgreSQL `EXPLAIN` against a throwaway local PostgreSQL 17 (query uses an account/time index on the `request_logs` predicate)
- [x] 3.6 P5 before/after screenshots of the dashboard account-card chip and the Errors panel in scratch `shots/{before,after}/`
