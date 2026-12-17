## ADDED Requirements

### Requirement: Member key limits share one bounded deadline

Requests, usage checks and model list refreshes MUST use the same deadline rule for a key limit.
A reset MUST be in the future and at most 35 days away. A valid Retry-After measured at response
receipt MUST supply a missing reset. Without a usable deadline the hold MUST last 60 seconds.

#### Scenario: Delayed settlement

- **WHEN** a key-limit 429 has no reset and Retry-After is 900 seconds
- **THEN** the hold expires 900 seconds after receipt even if settlement takes 30 seconds

### Requirement: Holds follow the observed key and hold version

Each result MUST use the key generation and hold version observed before the call. A different
generation MUST discard the result before fallback. Recovery MUST match the observed hold version.
Racing initial signals MUST preserve auth precedence and the later capacity deadline.

#### Scenario: Key replaced while a request settles

- **WHEN** a key-limit response for the old key reaches settlement after replacement
- **THEN** the new key receives no hold, even for 60 seconds

### Requirement: Member cards explain local model availability

The account summary for a member MUST expose a worker-local `catalog` with `state`, UTC `fetchedAt`
or null, integer `modelCount` and nullable `lastError`. The latter MUST contain only integer `status`,
UTC `at` and a local `kind` of `key_limit`, `auth`, `rate_limit`, `server`, `network` or `other`.
The card MUST show a line for every non-ok state identifying this worker's view, its routing impact
and the last error if present, alongside any hold.

#### Scenario: First discovery is rejected

- **WHEN** a member's first catalog fetch returns a key-limit 429
- **THEN** the summary reports missing, null fetch time, zero models and a 429 key_limit error
- **AND** the card shows both the unavailable list and the key-limit hold
