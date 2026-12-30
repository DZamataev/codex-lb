## ADDED Requirements

### Requirement: Member polls reconcile the key's own limits atomically

A successful member usage poll MUST consider `limits[]` entries with `source=api_key_limit` and
absent or null `model_filter`. Any finite numeric `remaining_value <= 0` MUST place a key-limit
hold until the latest bounded deadline among exhausted entries. Cost limits MUST NOT contribute
credits. Only a nonempty set of entirely positive finite values MAY clear a poll-originated
key-limit hold. Missing or invalid values without exhaustion MUST leave it unchanged.

#### Scenario: Weekly cost limit exhausted despite available credits

- **WHEN** weekly cost remaining is zero and aggregate weekly credits are 98 percent available
- **THEN** the member is held until reset and its displayed credit usage is 2 percent

### Requirement: Concurrent member observations preserve hold ownership

Poll windows and holds MUST commit together in poll start order, discarding superseded snapshots.
A positive poll MUST NOT clear a request or catalog hold. Active capacity holds MUST prevent new polls,
except the recheck of a poll-originated key-limit hold (`recheck-member-key-limit-holds`).

#### Scenario: Two polls race a request

- **WHEN** a positive poll started after an exhausted poll and both finish in either order
- **THEN** the older poll cannot leave a hold
- **AND** a concurrent key-limit rejection from a request still blocks the member
