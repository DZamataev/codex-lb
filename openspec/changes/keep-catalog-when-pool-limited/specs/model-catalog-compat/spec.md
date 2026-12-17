## ADDED Requirements

### Requirement: Usage-limited accounts remain catalog sources

The leader model refresh MUST read a plan's catalog from its `active` accounts
when it has any. For a plan with no `active` account, it MUST read the catalog
from that plan's `rate_limited` and `quota_exceeded` accounts with the same
per-account fetch and failover, and those accounts MUST count as the plan's
active account set for catalog bookkeeping. `paused`, `reauth_required` and
`deactivated` accounts and `codex_lb` members MUST NOT be catalog sources.

#### Scenario: Usage-limited pool keeps serving the live catalog

- **GIVEN** every account that can serve a plan is `rate_limited` or `quota_exceeded`
- **WHEN** the leader refresh runs
- **THEN** it fetches the catalog with those accounts
- **AND** `/v1/models` and `/backend-api/codex/models` list the live catalog rather than the bootstrap catalog

#### Scenario: Plan with an active account ignores its limited accounts

- **GIVEN** a plan has one `active` account and one `rate_limited` account
- **WHEN** the leader refresh runs
- **THEN** only the `active` account's catalog is fetched for that plan
- **AND** the `rate_limited` account does not enter the per-account catalog index

### Requirement: Usage-limited catalog sources keep clearing and selection rules

When no `active` or usage-limited account remains, live capability state MUST be
cleared to the bootstrap floor. When every catalog fetch fails, the existing
snapshot MUST be kept until the store's maximum snapshot age. Reading a catalog
with a usage-limited account MUST NOT make it selectable for requests; account
status and cooldown rules continue to govern selection. The refresh log MUST
identify the plans refreshed from usage-limited accounts.

#### Scenario: Unusable accounts still fall back to the bootstrap floor

- **GIVEN** every remaining account is `paused`, `reauth_required` or `deactivated`
- **WHEN** the leader refresh runs
- **THEN** no catalog is fetched
- **AND** live capability state is cleared so both catalog endpoints list the bootstrap catalog

#### Scenario: Failed usage-limited fetches keep the snapshot

- **GIVEN** a snapshot is being served and only usage-limited accounts remain
- **WHEN** every catalog fetch in a leader refresh fails
- **THEN** the snapshot is kept and reconciled against the store's maximum age
