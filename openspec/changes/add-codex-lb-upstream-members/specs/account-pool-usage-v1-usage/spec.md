## ADDED Requirements

### Requirement: `/v1/usage` pool windows exclude members

`/v1/usage` MUST compute its pool windows and credits from `kind = 'chatgpt'` accounts only; a member's quota MUST
NOT be added to, or replace, the pool totals.

#### Scenario: Member-only pool

- **WHEN** the only active account is a member
- **THEN** `/v1/usage` reports no pool window data rather than the member's quota
