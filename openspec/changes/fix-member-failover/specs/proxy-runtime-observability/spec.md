## ADDED Requirements

### Requirement: Each bridge owner decision logs one event

When the HTTP bridge decides whether to move a request off an unavailable continuity owner, it MUST log exactly one payload-free `http_bridge_event` for that decision. `owner_retired_on_request` MUST be logged only when the request itself wrote a durable retirement. Every other decision MUST be logged as `owner_retire_skipped` at WARNING with its reason, plus the outcome and replacement when the request still moved.

#### Scenario: A refused proof keeps its reason
- **WHEN** the account-neutral proof refuses a resend, including one that carries a client-supplied anchor
- **THEN** the event is `owner_retire_skipped` with `reason=proof_rejected:<reason>` naming the proof that refused

#### Scenario: A durable retirement moves the request
- **WHEN** the request retires the owner and is served by a local replacement or forwarded to the replacement's owner
- **THEN** the event is `owner_retired_on_request` with `outcome=rebind_projected` and the replacement account, or `outcome=rebind_forwarded`

#### Scenario: The request moves without a retirement of its own
- **WHEN** another request already retired the row, or the request moves as an account-neutral switch that writes no retirement
- **THEN** the event is `owner_retire_skipped` with `reason=already_retired` or `reason=account_neutral_switch`, the outcome and the replacement

#### Scenario: Nothing is retired
- **WHEN** the owner is available or the guarded retirement write loses to a concurrent change
- **THEN** the event is `owner_retire_skipped` with `reason=owner_available` or `reason=cas_lost`

#### Scenario: The retired request does not complete
- **WHEN** no replacement can be selected or the request is cancelled after the retirement
- **THEN** the event reports `outcome=replacement_unavailable` or `outcome=cancelled`

### Requirement: Superseded owner-decision events are not logged

The single owner-decision event MUST replace `owner_unavailable_replay_rejected`, `dead_anchor_owner_retired`, `dead_anchor_owner_already_retired`, `dead_owner_fresh_resend` and `owner_unavailable_fresh_resend`; the bridge MUST NOT log those names.

#### Scenario: A refused account-neutral resend
- **WHEN** a request that earlier builds logged as `owner_unavailable_replay_rejected` is refused
- **THEN** the only decision event logged is `owner_retire_skipped`
