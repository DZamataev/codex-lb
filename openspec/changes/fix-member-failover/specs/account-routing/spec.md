## ADDED Requirements

### Requirement: Request-time bridge retirement uses current owner eligibility

For an otherwise authorized replay, retirement MUST evaluate the locked account and guard the write against changes to eligibility, key generation and hold version. A paused or deactivated owner, a routing-blocked reauthentication owner, a rate or quota limit without a reset or resetting at or after the recovery deadline, and any active member hold MUST count as unavailable.

#### Scenario: An otherwise healthy owner is unavailable to one worker
- **WHEN** only the local model catalog or selection policy excludes an owner
- **THEN** the worker MUST NOT retire that owner durably
- **AND** client-provided response anchors MUST retain their existing failure behavior

#### Scenario: Authentication hold outlives its timestamp
- **WHEN** an authentication hold remains uncleared past its timestamp
- **THEN** the member remains unavailable for request-time retirement

#### Scenario: Retirement decision is observable
- **WHEN** the bridge decides whether to retire an owner
- **THEN** it MUST emit one payload-free decision event with a skip reason or retirement outcome and replacement if known
- **AND** cancellation and replacement unavailability MUST be distinguishable
