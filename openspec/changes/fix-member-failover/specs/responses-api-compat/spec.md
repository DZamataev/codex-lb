## ADDED Requirements

### Requirement: First-turn member rejection preserves one operation

On every transport, a movable first turn on a codex-lb member MUST be eligible for one retry on another eligible account after a local pre-send failure or a member fail-over refusal before output (key limit, authentication, forbidden, no accounts, model unavailable, refused redirect). The original or projected request MUST be account-neutral. The retry MUST keep operation identity and exclude the member at once, even while its hold waits for the single API-key settlement.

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

#### Scenario: Member model unavailability moves without a penalty
- **WHEN** a member answers a fresh first turn with model unavailability before output
- **THEN** another eligible account serves the same request once
- **AND** no hold or error penalty is recorded for the member

#### Scenario: Member overload and plain rate limit keep existing handling
- **WHEN** a member reports overload or a rate limit that is not an API-key limit
- **THEN** the proxy MUST apply the same retry handling as for any other account, neither adding nor removing a retry

#### Scenario: Newly claimed member becomes held in the queue
- **WHEN** the bridge refuses a fresh attempt locally before dispatch
- **THEN** the failed claim alone MUST NOT pin the session to the member
- **AND** a missing latest response alone MUST NOT authorize moving an existing owner

## MODIFIED Requirements

### Requirement: Terminal zero-event bridge socket loss is replayed once

A pooled HTTP Responses upstream WebSocket that ends before any response event or output MUST be retired. The bridge MUST replay an eligible zero-event failure at most once on a fresh connection, preferring the original account when it is selectable and passes ordinary retry-circuit admission; replacement failure MUST NOT allow a third send. Classified account-neutral transport errors and closes after `response.created` MUST NOT be replayed. Active cooldown forbids resend to the failed account. A socket to a codex-lb pool member is exempt: its loss cannot show that the member refused the create, so a member's zero-event or clean-close socket loss MUST NOT be replayed and MUST NOT penalize the member.

#### Scenario: Original account preferred unless unselectable
- **GIVEN** an eligible zero-event replay whose original account is selectable and passes ordinary retry-circuit admission
- **WHEN** the bridge opens the fresh replay connection
- **THEN** the original account is preferred
- **AND** an account-bound request retains its owner
- **AND** reusing a stream lease for a preference MUST NOT override current routing restrictions or allow selecting an account that the lease does not cover

#### Scenario: Existing replay guards remain enforced
- **WHEN** the bridge decides on a zero-event replay
- **THEN** reader and idle recovery MUST use the same durable admission check before claiming or sending a replay; a durable acknowledgement or failed lookup forbids resend
- **AND** the durable decision MUST apply only to the exact pending request and operation checked
- **AND** the bridge MUST refuse locally ineligible requests before reading durable state, including requests that exhausted their replay budget, lack required continuity proof, require stripping a client-supplied anchor without an upstream rejection that permits it, or are detached or draining
- **AND** before claiming or resending, the bridge MUST confirm under the pending lock that the checked request still owns the replay, no response progress or acknowledgement has arrived, and its consumer queue remains attached
- **AND** reader progress, including buffered model output, MUST interrupt a pending speculative durable lookup without consuming an event; idle recovery MUST NOT replace a progressed reader and MUST continue draining its response
- **AND** after the durable wait, idle recovery MUST recheck for a reader-owned replay after any terminal socket loss before settling an idle timeout and allow that replay to finish within the original request deadline
- **AND** if the request deadline or idle reader progress abandons a durable replay lookup, the bridge MUST track unfinished lookup cleanup without waiting for it before continuing the response or settling the timeout
- **AND** before resending, the bridge MUST release any response-create lease for a different account and obtain admission for the selected account
- **AND** continuity, cancellation, admission and request deadline guards MUST remain enforced

#### Scenario: Active retry-circuit cooldown does not admit same-account replay
- **GIVEN** an otherwise retry-safe request failed on a hard-affinity bridge key in active cooldown
- **WHEN** the bridge considers zero-event replay and the account-switch exception applies
- **THEN** the bridge MUST NOT resend to the failed account

#### Scenario: Transport loss does not remove the continuity anchor
- **GIVEN** a request carries previous_response_id without an existing safe continuity replay proof
- **WHEN** its socket ends without response events
- **THEN** transport loss MUST NOT authorize anchor removal
- **AND** the request MUST fail closed under existing continuity rules with no fresh-socket replay

#### Scenario: Replay-eligible socket loss is logged
- **WHEN** a replay-eligible socket loss occurs
- **THEN** the bridge logs event=zero_event_replay with the outcome in detail

#### Scenario: Clean close before first response event
- **GIVEN** a retry-safe unanchored request has seen zero response events and no output on its initial socket, and replay admission allows recovery
- **WHEN** upstream closes with code 1000
- **THEN** a fresh socket receives one replay and its completed response reaches the client

#### Scenario: Ineligible initial clean close preserves the existing failure
- **GIVEN** a pre-created request is ineligible for replay and existing failure handling maps a clean close to input rejection
- **WHEN** its initial upstream socket closes with code 1000 before any response event
- **THEN** no replay occurs and the client receives HTTP 502 with `error.code = "upstream_rejected_input"`

#### Scenario: Classified account-neutral transport error is not replayed
- **GIVEN** a pooled socket fails with a classified account-neutral transport error before any response event
- **WHEN** the bridge handles the failure
- **THEN** no replay occurs
- **AND** the original error reaches the client

#### Scenario: Nonterminal protocol errors retain protocol retry selection
- **GIVEN** an otherwise eligible portable pre-created request on a soft bridge key
- **WHEN** the adapter reports a protocol error without transport termination
- **THEN** protocol-error attribution applies and retry selection excludes the failing account

#### Scenario: Request deadline expires before resend
- **GIVEN** the bridge is recovering an eligible zero-event request
- **WHEN** reconnect, account admission, or the durable lookup consumes the remaining request budget
- **THEN** the bridge MUST NOT send another `response.create`
- **AND** it MUST release the account admission lease and settle the failed request
- **AND** the durable lookup MUST be bounded by the time remaining before the request deadline

#### Scenario: Replacement also closes
- **WHEN** the replacement closes before any response event
- **THEN** no third send occurs
- **AND** the original code and message of a classified terminal error reach the client unchanged, including when the adapter raises the error
- **AND** an unclassified replacement close fails the request with `stream_incomplete`

#### Scenario: Response progress blocks transport replay
- **WHEN** a socket ends after any response event or buffered output
- **THEN** this transport recovery MUST NOT replay the request

#### Scenario: Dead socket holds the only continuation anchor
- **GIVEN** a request carries previous_response_id without an existing safe continuity replay proof
- **WHEN** its socket ends without response events
- **THEN** no fresh socket replays the request and existing continuity failure behavior remains

#### Scenario: Transport close after acceptance is not replayed
- **GIVEN** `response.created` was forwarded and no output was observed
- **WHEN** the bridge upstream transport closes abruptly
- **THEN** the request fails with `stream_incomplete` and no replacement send occurs

#### Scenario: Required owner saturation keeps bounded recovery
- **GIVEN** an eligible replay requires a briefly saturated file-pin owner or same-account hard turn-state owner and request time remains
- **WHEN** the bridge reconnects
- **THEN** it MUST wait within the existing bounded recovery and retry that owner without fallback
- **AND** it MUST NOT immediately fail solely because the required owner is saturated

#### Scenario: Expired replay is attributed to the failed socket's account
- **GIVEN** account A's socket closed with zero events and reconnect selected account B
- **WHEN** the request deadline expires before the resend to B
- **THEN** the failure MUST be attributed to A, and B's health and account-timeout counters MUST NOT change
- **AND** the failure log MUST name the same failed account as settlement

#### Scenario: One replay budget spans reader dispatch and downstream idle recovery
- **GIVEN** a zero-event request has consumed its one permitted replay and its replacement socket closes cleanly
- **WHEN** the reader's clean-close dispatch and the downstream idle-recovery caller each decide whether the request may be sent again
- **THEN** the consumed replay budget follows the request across both callers
- **AND** neither caller can authorize a further send, so no third `response.create` occurs

#### Scenario: Failed durable lookup refuses replay and preserves clean-close settlement
- **GIVEN** a pre-created bridge socket closes cleanly before any response event
- **WHEN** the durable operation lookup fails while that clean close is handled
- **THEN** the bridge refuses the replay
- **AND** settlement keeps the original clean-close classification and applies no account penalty

#### Scenario: A codex-lb member socket loss is not replayed
- **GIVEN** a request's bridge socket is owned by a codex-lb pool member
- **WHEN** that socket ends before any response event, including a clean close 1000 or a send failure
- **THEN** no fresh socket replays the request and no other account receives it
- **AND** the member is not penalized for the close
