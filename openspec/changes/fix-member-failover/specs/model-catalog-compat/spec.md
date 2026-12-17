## ADDED Requirements

### Requirement: Member discovery failures are safe and generation scoped

Every worker MUST check the member key generation before publishing and reading a catalog or
its last error, discarding deleted members. Only a 429 error body MAY be read, up to 16 KiB.
A confirmed member key-limit 429 MUST place a key-limit hold and 401/403 MUST place an auth
hold by status alone. Other failures MUST NOT place holds. Peer text, arbitrary peer codes,
secrets and response bodies MUST NOT appear in exceptions, logs or the account API.

#### Scenario: Rotation during discovery

- **WHEN** a fetch succeeds or fails for a key replaced in flight
- **THEN** its result cannot admit the new key, block it or supply its last error

### Requirement: Member catalog freshness governs local selection and display

A worker MUST report `missing` before a successful fetch, otherwise `stale` when age exceeds 3600
seconds, otherwise `empty` for zero models, otherwise `ok`. Failed refreshes MUST preserve the
previous success and its original age. Success MUST clear the last error. Only a listed model
in an ok catalog MAY route to an otherwise eligible member.

#### Scenario: Refresh fails near expiry

- **WHEN** a server failure follows a successful nonempty fetch
- **THEN** an unheld member remains eligible for listed models at age 3600 seconds
- **AND** at age 3601 seconds it is stale and ineligible, even if the last list was empty
