## ADDED Requirements

### Requirement: First-turn member rejection preserves one operation

For native and v1 Responses, an otherwise movable first turn on a codex-lb member MUST be eligible for one retry on another eligible account after a local pre-send failure or a confirmed key-limit, authentication, forbidden or no-accounts rejection before output. The original or verified projected request MUST be account-neutral. The retry MUST retain operation identity and exclude the member immediately, even when recording its hold must wait for the single API-key settlement.

#### Scenario: No eligible replacement
- **WHEN** independent ownership, API-key scope, security or trusted-access restrictions exclude every fallback
- **THEN** the proxy MUST preserve those restrictions
- **AND** a dispatched rejection MUST NOT roll back as unsent

#### Scenario: Weekly key limit on the first frame
- **GIVEN** a fresh hard session selected a burn-first member with a current catalog
- **WHEN** the member rejects the first create with a weekly API-key limit
- **THEN** the eligible replacement serves the same request once
- **AND** subsequent turns and new sessions bypass the held member

#### Scenario: Member outcome is ambiguous
- **WHEN** a member closes after send without events, returns an unknown terminal error, or has produced visible output
- **THEN** the proxy MUST NOT retry that attempt automatically
- **AND** an idle close MUST NOT penalize the member

#### Scenario: Newly claimed member becomes held in the queue
- **WHEN** the bridge refuses a fresh attempt locally before dispatch
- **THEN** the failed claim alone MUST NOT pin the session to the member
- **AND** a missing latest response alone MUST NOT authorize moving an existing owner
