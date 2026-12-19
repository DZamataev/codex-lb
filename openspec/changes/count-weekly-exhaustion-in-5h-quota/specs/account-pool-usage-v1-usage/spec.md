## ADDED Requirements

### Requirement: /v1/usage pooled 5h figures count weekly-exhausted accounts as used

`account_pool_usage.primary` and the aggregate `5h` entry of `upstream_limits` MUST count an account whose weekly window is exhausted, unexpired and without a usable credit override as 100 % 5h used, with its weekly reset as its 5h reset (its own 5h reset when the weekly reset is unknown). Secondary figures MUST stay unchanged.

#### Scenario: Pool whose only 5h capacity sits on weekly-exhausted accounts

- **WHEN** a valid API key calls `GET /v1/usage`
- **AND** the pool has one account at 100 % 5h and 16 % weekly and three accounts at 100 % weekly with 5h windows 76 %, 0 % and 0 % used
- **THEN** `account_pool_usage.primary` is 0.0 and `account_pool_usage.secondary` is 21.0
- **AND** the `5h` upstream limit has `current_value` equal to `max_value`
- **AND** its `reset_at` is the first account's 5h reset
