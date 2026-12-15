## ADDED Requirements

### Requirement: A codex-lb upstream is stored as a pool account

The system SHALL represent another codex-lb instance as an `accounts` row with `kind = 'codex_lb'`; every other row
MUST have `kind = 'chatgpt'`. A member row MUST store its origin `https://host[:port]` in `upstream_base_url`, its
API key Fernet-encrypted in `access_token_encrypted`, `chatgpt_account_id = NULL`, `plan_type = 'codex_lb'`, an id
`codex_lb_<uuid4 hex>` and a placeholder e-mail `codex-lb+<id8>@<host>.invalid`.

#### Scenario: Member row after creation

- **WHEN** an operator adds a member with base URL `https://clb.example.com/backend-api/codex` and a key
- **THEN** the stored row has `kind = 'codex_lb'`, `upstream_base_url = 'https://clb.example.com'`,
  `upstream_key_generation = 0` and the key only in encrypted form
- **AND** `GET /api/accounts` lists it with `kind: "codex_lb"`, `upstreamBaseUrl`, `apiKeyConfigured: true` and
  no auth token status

### Requirement: Member keys and rows stay out of the OAuth paths

Member rows MUST be inserted directly and MUST NOT pass through the OAuth/import slot, merge or reauthorization
paths. No API response, audit entry or log line SHALL contain the member API key.

#### Scenario: OAuth or import material never lands on a member row

- **WHEN** an OAuth callback, re-authorization or auth.json import would replace credentials on a member row
- **THEN** the replacement is refused and the member's key is unchanged

### Requirement: Operators add and edit members from the dashboard

`POST /api/accounts/codex-lb` with `{alias, baseUrl, apiKey, routingPolicy?}` SHALL create a member and
`PUT /api/accounts/{id}/codex-lb` with `{alias?, apiKey?}` SHALL edit one; both MUST require `accounts:write`.
`routingPolicy` MUST default to `preserve`. Audit entries MUST record only the account id, the host and the names
of changed fields.

#### Scenario: Default routing policy

- **WHEN** a member is created without `routingPolicy`
- **THEN** its routing policy is `preserve`

#### Scenario: Key replace clears the hold

- **GIVEN** a member on an `auth` hold at level 3
- **WHEN** the operator saves a new API key
- **THEN** `upstream_key_generation` increases by one, the hold reason, until and level are cleared and
  `member_hold_version` increases

### Requirement: A key replace starts the member afresh

A new member key MUST, in one transaction, increment `upstream_key_generation`, clear the hold and delete the
member's usage samples. A usage writer MUST store member samples only when the member's current key generation
equals the generation it polled with.

#### Scenario: Old-key samples are dropped

- **GIVEN** a member with a stored weekly usage sample
- **WHEN** the operator saves a new API key
- **THEN** the member has no usage samples and its card shows unknown windows until the next poll
- **AND** a poll that started with the old key stores nothing

### Requirement: A member's origin is immutable

`PUT /api/accounts/{id}/codex-lb` MUST reject a body naming `baseUrl` with `422`; a member moves to another origin
only by delete and re-add.

#### Scenario: Origin edit refused

- **WHEN** `PUT /api/accounts/{id}/codex-lb` includes `baseUrl`
- **THEN** the response is `422` and the stored origin is unchanged

#### Scenario: Editing a ChatGPT account through the member route

- **WHEN** `PUT /api/accounts/{id}/codex-lb` names a `chatgpt` account
- **THEN** the response is `404` and that account is unchanged

### Requirement: Member base URLs are validated origins

A member base URL MUST use `https`, MUST NOT contain user info, a query or a fragment, and MUST be an origin
optionally followed by `/backend-api`, `/backend-api/codex` or `/v1`, which is stripped. The host MUST NOT be
`localhost`, a `*.localhost` name, a non-global IP literal, or the dashboard request's `Host`. Violations MUST
return `400 invalid_base_url` without echoing the API key. Dial-time address pinning is out of scope.

#### Scenario: Rejected origins

- **WHEN** the base URL is `http://clb.example.com`, `https://127.0.0.1`, `https://10.1.2.3`, `https://[::1]`,
  `https://localhost` or the dashboard's own host
- **THEN** the response is `400 invalid_base_url` and no row is created

#### Scenario: Accepted suffixes

- **WHEN** the base URL is `https://clb.example.com:8443/v1`
- **THEN** the stored origin is `https://clb.example.com:8443`

### Requirement: Member hosts are canonical ASCII names

The base URL as typed MUST be ASCII; otherwise it MUST be rejected with `invalid_base_url` and a hint to use the
`xn--` form, without any Unicode conversion. Hosts are lowercased and stripped of a trailing dot, and port 443 is
dropped, before the self-host comparison and storage. Ports outside 1–65535, numeric IPv4 shorthands and IPv6
literals with a zone index MUST be rejected.

#### Scenario: Non-ASCII host

- **WHEN** the base URL is `https://faß.example`
- **THEN** the response is `400 invalid_base_url` naming the `xn--` form, and no row is created

#### Scenario: Scoped IPv6 literal

- **WHEN** the base URL is `https://[2606:4700::1111%25eth0]`
- **THEN** the response is `400 invalid_base_url`

#### Scenario: Punycode host

- **WHEN** the base URL is `https://XN--Bcher-KVA.Example./v1`
- **THEN** the stored origin is `https://xn--bcher-kva.example`

### Requirement: ChatGPT-only actions refuse members

For a member, auth export, the wake-up probe, the usage-reset-credit read and consume endpoints, the subscription
PUT and enabling limit warm-up MUST return `409` with code `unsupported_for_codex_lb_member`. OAuth start, complete
and re-authorization MUST NOT target a member. Background senders that take an explicit account (limit warm-up,
quota-planner warm-up, automations, proxy warm-up) MUST refuse a member.

#### Scenario: Auth export of a member

- **WHEN** an operator requests `POST /api/accounts/{member}/export/auth`
- **THEN** the response is `409 unsupported_for_codex_lb_member` and contains no key

#### Scenario: Disabling warm-up stays allowed

- **WHEN** `PUT /api/accounts/{member}/limit-warmup` sets `enabled: false`
- **THEN** the request succeeds

### Requirement: Member eligibility is limited to Codex-native response paths

Only these call sites MAY pass `allow_codex_lb_members=True`: native `/backend-api/codex/responses` over HTTP/SSE,
`/v1/responses`, forced HTTP, direct WebSocket, the HTTP bridge (including forwarding and reconnect), compaction and
the dashboard completion probe. Images, Chat Completions through the Responses service, requests with any `file_id`
input (also on pin misses), transcription, Codex control and thread goals, realtime and the image host MUST never
select a member.

#### Scenario: Ineligible path with a member-only pool

- **WHEN** the only active account is a member and a `/v1/images` request arrives
- **THEN** the request fails with the existing no-accounts error and the member receives nothing

### Requirement: Affinity to a member fails closed on ineligible paths

On a request that may not select members, a hard owner that is a member MUST fail closed and a soft affinity to a
member MUST be ignored.

#### Scenario: Soft affinity ignored

- **WHEN** a soft sticky session points at a member and a Chat Completions request arrives
- **THEN** a ChatGPT account is selected instead

#### Scenario: Mixed pool on an ineligible path

- **WHEN** a member with `burn_first` and a ChatGPT account are active and a transcription request arrives
- **THEN** the ChatGPT account is selected

### Requirement: Held members are never selected

A member is held while its hold is active: an `auth` hold stays active until cleared by the usage poll; a
`no_capacity` or `key_limit` hold is active while `member_hold_until > now`. A held member MUST be excluded as a
hard routing block that neither the error-backoff nor the overload fallback can re-admit. The manual completion
probe and every direct sender MUST refuse a held member with `409 member_on_hold`, except the authorized recovery
usage poll admitted at or after `member_hold_until`.

#### Scenario: Sole held member

- **WHEN** the only eligible account is a held member
- **THEN** selection returns the existing no-accounts error

#### Scenario: Manual probe of a held member

- **WHEN** an operator runs the completion probe on a member with an active hold
- **THEN** the response is `409 member_on_hold` and no request reaches the member

### Requirement: Member holds follow a fixed lifecycle

A member `401`/`403` on an eligible path or from its usage poll SHALL place an `auth` hold at level 1 (60 s) when
none exists. A `401`/`403` while an auth hold is running MUST change nothing. The poller MUST check an auth-held
member only when `now >= member_hold_until`; a failed check MUST escalate one step along 60, 120, 300, 600, 1800 s
(capped), a successful one MUST clear the hold. A member MUST never be deactivated or marked for re-authentication.

#### Scenario: Escalation on a failed check

- **GIVEN** a member on an `auth` hold at level 1 whose `member_hold_until` has passed
- **WHEN** the usage poll answers `401`
- **THEN** the hold moves to level 2 with `member_hold_until = now + 120 s`

#### Scenario: Usage success clears an expired auth hold

- **GIVEN** a member on an `auth` hold whose `member_hold_until` has passed
- **WHEN** the usage poll answers `200` with the same key generation and hold version
- **THEN** the hold is cleared and the member is selectable again

### Requirement: Hold writes are compare-and-set

A result from an older `upstream_key_generation` MUST change nothing. A recovery result (the outcome of a poll
admitted for a hold after `member_hold_until`) MUST carry that intent from poll start and MUST be discarded whenever
the stored `member_hold_version` differs from the one observed; it is never merged as an initial signal. Every write
MUST increment `member_hold_version`. Only the usage poller MAY clear an `auth` hold, only after `member_hold_until`.

#### Scenario: Stale recovery failure after a clear and a newer hold

- **GIVEN** two recovery polls observed an expired `auth` hold at version 1
- **AND** one succeeded and cleared it, and a request then placed a `no_capacity` hold
- **WHEN** the other poll's `401` arrives
- **THEN** it is discarded and the `no_capacity` hold is unchanged

#### Scenario: Stale signal after a clear

- **WHEN** a failure observed before a hold was cleared arrives after the clear
- **THEN** no hold is created

#### Scenario: Concurrent failed recovery checks

- **GIVEN** an expired level-1 `auth` hold
- **WHEN** two recovery polls that observed it both fail
- **THEN** the hold moves to level 2 exactly once

#### Scenario: Late 401 from an earlier request

- **WHEN** a `401` arrives from a request that started before the current hold was placed
- **THEN** the hold, its deadline and its version are unchanged

#### Scenario: Early clear refused

- **WHEN** a clear for an `auth` hold arrives before `member_hold_until`
- **THEN** the hold is unchanged

#### Scenario: Old key result after a key replace

- **WHEN** a failure recorded with key generation 0 arrives after the key was replaced (generation 1)
- **THEN** no hold is written

### Requirement: Capacity holds expire on their own

A member `503 no_accounts` SHALL place a `no_capacity` hold of 60 s, and the member's own exhausted `daily` key
limit SHALL place a `key_limit` hold until that limit's reset. Neither MAY replace an `auth` hold or shorten a
longer hold; both expire at `member_hold_until` without a usage check.

#### Scenario: No capacity during a key limit

- **GIVEN** a `key_limit` hold until the daily reset an hour away
- **WHEN** the member answers `503 no_accounts`
- **THEN** the `key_limit` hold and its deadline are unchanged

#### Scenario: No capacity upstream

- **WHEN** a member answers `503 no_accounts`
- **THEN** it is held for 60 s and selectable again afterwards without a poll

### Requirement: Racing initial failure signals reconcile by precedence

An initial failure signal (a first `401`/`403`, `no_capacity`, `key_limit`) whose observed hold version is outdated
because another hold was placed since MUST merge into that hold instead of being dropped: `auth` outranks
`key_limit` and `no_capacity`, between capacity holds the later deadline wins, and an existing `auth` hold absorbs
another auth failure unchanged. Only a recovery result escalates an auth hold.

#### Scenario: No capacity and key limit observed together

- **GIVEN** `no_capacity` and an exhausted daily `key_limit` both observed the member without a hold
- **WHEN** they are recorded in either order
- **THEN** the member holds `key_limit` until the daily reset

#### Scenario: No capacity and 401 observed together

- **GIVEN** `no_capacity` and a `401` both observed the member without a hold
- **WHEN** they are recorded in either order
- **THEN** the member holds an `auth` hold at level 1

### Requirement: Member requests never refresh OAuth credentials

`AuthManager.ensure_fresh` MUST return a member unchanged without a network call, the Auth Guardian MUST exclude
members, and every `401` → forced-refresh branch on an eligible path MUST check for a member first and apply the
hold plus failover instead of re-sending the rejected key.

#### Scenario: Member 401 on a streamed response

- **WHEN** a member answers `401` to a `/backend-api/codex/responses` request that is not yet visible to the client
- **THEN** no OAuth refresh is attempted, the member is put on an `auth` hold and the request fails over

### Requirement: Member transports are fixed and redirect-free

Member requests MUST go to `<origin>/backend-api/codex/...` over HTTP or `wss://<host>/backend-api/codex/responses`
over WebSocket with `Authorization: Bearer <member key>` and no `chatgpt-account-id`. They MUST use the aiohttp
path, never native egress. HTTP member requests MUST NOT follow redirects; a `3xx` WebSocket handshake MUST be a
failure. Error text from member requests MUST have the member key redacted before it is logged or stored.

#### Scenario: Redirect target receives nothing

- **WHEN** a member answers `302` to another host
- **THEN** no request is sent to the redirect target and the attempt fails as `member_redirect_refused`

### Requirement: Member rate-limit signals never reach clients

Member-served streams MUST NOT feed live usage ingestion. Member `codex.rate_limits` frames MUST be dropped on
HTTP/SSE, forced HTTP and the HTTP bridge; on direct WebSocket the default family MUST be rewritten from the local
pool and any non-default family or extra field from a member frame dropped. `x-codex-*` headers from member
responses MUST NOT be copied to clients.

#### Scenario: Member frame on a direct WebSocket

- **WHEN** a member sends a `codex.rate_limits` frame on a direct WebSocket session
- **THEN** the client receives the pool's ChatGPT-only rate limits, not the member's values

### Requirement: Member WebSocket opens leave the direct transport marker alone

A member WebSocket open MUST neither arm nor clear the global direct-upstream WebSocket failure marker.

#### Scenario: Member open fails

- **WHEN** a WebSocket open to a member fails
- **THEN** the direct-upstream transport failure marker is unchanged

### Requirement: The Accounts page presents members

The Accounts page SHALL offer an "Add codex-lb upstream" dialog with name, base URL, write-only API key and routing
policy (default `preserve`), and an edit dialog for name and API key with the origin read-only. The list item MUST
show a `codex-lb` badge and the member host.

#### Scenario: Add dialog defaults

- **WHEN** the operator opens "Add codex-lb upstream"
- **THEN** the API key field is a password field and the routing policy is preselected as `preserve`

### Requirement: The member card shows quota, freshness and hold state

The member card MUST show its own polled windows (an unreported window reads "--"), capacity in credits from the
member's usage rows, "usage stale since …" when the latest row is older than 600 s, and the hold state (reason,
level, until, or "awaiting check") independent of the error summary.

#### Scenario: Auth hold awaiting check

- **GIVEN** a member on an `auth` hold at level 2 whose `member_hold_until` has passed
- **WHEN** the operator opens the member card
- **THEN** it shows the hold reason, level 2 and "awaiting check"
