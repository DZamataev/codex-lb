## ADDED Requirements

### Requirement: Weekly exhaustion leaves no 5h quota

For a ChatGPT account whose weekly window is exhausted, unexpired and without a usable credit override, the account summary MUST report 0 % 5h remaining, 0 5h remaining credits and the weekly reset as its 5h reset (its live 5h reset when the weekly reset is unknown). The dashboard overview and usage summaries MUST count that account's 5h window as fully used. Weekly figures MUST stay unchanged.

#### Scenario: Quota-exceeded account card shows no 5h capacity

- **WHEN** an account reports 76 % 5h used and 100 % weekly used with a future weekly reset
- **THEN** `/api/accounts` and the dashboard overview account show `primaryRemainingPercent = 0`
- **AND** `resetAtPrimary` equals `resetAtSecondary`

#### Scenario: Dashboard pooled 5h ignores capacity on weekly-exhausted accounts

- **WHEN** every account with 5h capacity left has an exhausted weekly window
- **THEN** `summary.primaryWindow.remainingPercent` of `/api/dashboard/overview` and `primaryWindow.remainingPercent` of `/api/usage/summary` are 0
