## ADDED Requirements

### Requirement: Durable bridge cleanup distinguishes short and long member holds

The durable owner sweep MUST retain its six-hour inactivity window, require an absent or strictly past reset, and treat only authentication holds and key-limit holds extending strictly beyond a further sweep window as unavailable member holds. It MUST preserve scoped marker promotion and operation-ledger protection. The independent hard sticky mapping cleanup MUST retain its own recovery grace rules.

#### Scenario: A short hold starts on an idle member
- **GIVEN** an active member owns an untouched seven-hour-old bridge row
- **WHEN** the member enters a sixty-second capacity hold
- **THEN** the sweep keeps that row bound to the member
