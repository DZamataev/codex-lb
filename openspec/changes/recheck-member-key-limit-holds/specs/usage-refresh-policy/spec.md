## ADDED Requirements

### Requirement: Poll-originated key-limit holds are rechecked

While a poll-originated `key_limit` hold is active, the usage refresh MUST poll the member once 1800
seconds have passed since its last poll attempt in the process, or at once when there was none. A
failed attempt MUST start a new interval. The ordinary poll rules decide whether the hold clears.

#### Scenario: The member's operator raises the key limit

- **GIVEN** a member held by a poll that found its weekly key limit exhausted
- **WHEN** the limit is raised and 1800 seconds have passed since the last poll attempt
- **THEN** the next usage refresh polls the member, clears the hold and the member is selectable

#### Scenario: Recheck inside the interval

- **WHEN** a usage refresh runs less than 1800 seconds after the last poll attempt
- **THEN** no request reaches the member and the hold is unchanged

### Requirement: Other capacity holds are not rechecked

A `no_capacity` hold and a `key_limit` hold placed or confirmed by a request or a catalog check MUST
NOT be polled before the hold's deadline.

#### Scenario: A request confirmed the limit

- **GIVEN** a poll-originated hold that a request's key-limit rejection has confirmed
- **WHEN** 1800 seconds pass
- **THEN** no usage poll is sent before the hold's deadline
