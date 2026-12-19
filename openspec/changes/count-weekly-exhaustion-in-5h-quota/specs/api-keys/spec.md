## ADDED Requirements

### Requirement: Codex-shaped pool 5h window counts weekly-exhausted accounts as used

The pooled 5h window of `GET /backend-api/wham/usage`, `GET /api/codex/usage` (pool and API-key paths), `x-codex-primary-*` headers and relayed `codex.rate_limits` events MUST count an account whose weekly window is exhausted, unexpired and without a usable credit override as 100 % used, with its weekly reset as its 5h reset (its own 5h reset when the weekly reset is unknown). Whole percents MUST truncate the value rounded to six decimals.

#### Scenario: Weekly-exhausted accounts leave no pooled 5h capacity

- **WHEN** the pool has a team account at 100 % 5h and 16 % weekly
- **AND** three accounts at 100 % weekly whose 5h windows are 76 %, 0 % and 0 % used
- **THEN** `GET /backend-api/wham/usage` reports `primary_window.used_percent = 100`
- **AND** `primary_window.reset_at` is the team account's 5h reset
- **AND** `secondary_window.used_percent = 79`
- **AND** `rate_limit.limit_reached` is true

#### Scenario: A credit override or an elapsed weekly window keeps the 5h window

- **WHEN** an account's weekly window is 100 % used but its credits are unlimited or have a positive balance, or its weekly reset has elapsed
- **THEN** its 5h window counts with its own used percent and reset

#### Scenario: Float noise does not lower a whole percent

- **WHEN** a pooled window averages to 78.99999999999999 % used
- **THEN** the Codex-shaped `used_percent` is 79
- **AND** an average of 44.6 % still reads 44
