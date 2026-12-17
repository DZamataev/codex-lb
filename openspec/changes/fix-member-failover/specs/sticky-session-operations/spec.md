## ADDED Requirements

### Requirement: Durable bridge cleanup distinguishes short and long member holds

The durable owner sweep MUST retain its six-hour inactivity window. An owner unavailable by account status MUST have an absent or strictly past reset. A member is unavailable by its own hold horizon, whatever its reset: an authentication hold, or a key-limit hold extending strictly beyond a further sweep window. The sweep MUST preserve scoped marker promotion and operation-ledger protection. The independent hard sticky mapping cleanup MUST retain its own recovery grace rules.

#### Scenario: A short hold starts on an idle member
- **GIVEN** an active member owns an untouched seven-hour-old bridge row
- **WHEN** the member enters a sixty-second capacity hold
- **THEN** the sweep keeps that row bound to the member

#### Scenario: A member hold is not shielded by a future reset
- **GIVEN** an untouched seven-hour-old bridge row owned by a member that also carries a future reset
- **WHEN** the member holds an authentication hold
- **THEN** the sweep retires the row
