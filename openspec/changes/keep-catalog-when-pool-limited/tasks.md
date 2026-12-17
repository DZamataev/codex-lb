## Tasks

- [x] Group `rate_limited` / `quota_exceeded` accounts as catalog sources for plans with no `active` account (`app/core/openai/model_refresh_scheduler.py`).
- [x] Log which refreshed plans came from usage-limited accounts.
- [x] Unit coverage: grouping, live catalog from limited accounts, unchanged inputs for plans with an active account, clearing with only paused / reauth / deactivated accounts, and the all-fetch-failure path.
- [x] Endpoint regression: after a leader tick with only usage-limited accounts, `/v1/models` and `/backend-api/codex/models` list the live catalog; with only paused / reauth / deactivated accounts they list the bootstrap catalog.
- [x] Sync the requirement into `openspec/specs/model-catalog-compat/spec.md`.

## Verification

Run the scheduler unit tests, the model-registry replication integration tests, Ruff, and strict OpenSpec validation.
