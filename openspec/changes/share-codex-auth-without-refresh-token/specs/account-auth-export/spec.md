## ADDED Requirements

### Requirement: Allowlisted Codex auth sharing route

The system SHALL expose `GET /api/codex/auth-share?email=<address>` only while `CODEX_LB_CODEX_AUTH_SHARE_KEY` is set. A missing, malformed or wrong bearer MUST return `401`. When the setting is unset the route MUST return `404` and MUST NOT serve credentials.

#### Scenario: Allowlisted request with the configured key

- **WHEN** `CODEX_LB_CODEX_AUTH_SHARE_KEY` is set and a caller sends the matching bearer key with an allowlisted e-mail
- **THEN** the system answers `200` with the account's shared auth.json

#### Scenario: Key setting unset

- **WHEN** `CODEX_LB_CODEX_AUTH_SHARE_KEY` is unset
- **THEN** `GET /api/codex/auth-share` returns `404`
- **AND** no account credentials are read or returned

#### Scenario: Missing or wrong bearer

- **WHEN** the route key is set and the request has no bearer, a non-bearer scheme or a different key
- **THEN** the system returns `401`

### Requirement: Only allowlisted e-mail addresses are shared

The route MUST answer only addresses listed in the comma-separated `CODEX_LB_CODEX_AUTH_SHARE_EMAILS` setting, matched case-insensitively. Any other address MUST return `404` with the same body as an address with no matching account.

#### Scenario: Address outside the allowlist

- **WHEN** the route key is valid and the e-mail is not in `CODEX_LB_CODEX_AUTH_SHARE_EMAILS`
- **THEN** the system returns `404` exactly as for an unknown address
- **AND** the response does not reveal whether an account with that e-mail exists

#### Scenario: Unknown account

- **WHEN** the e-mail is allowlisted but no account has that e-mail
- **THEN** the route returns `404`

### Requirement: Account selection for sharing

The service MUST consider only accounts whose e-mail matches case-insensitively and that are not marked for deletion. It MUST exclude `reauth_required` and `deactivated` statuses, MUST include `paused` accounts, and MUST select the remaining account with the highest `last_refresh`.

#### Scenario: Paused account is shared

- **WHEN** the only matching account has status `paused`
- **AND** its access token is still valid
- **THEN** the route returns `200` with that account's auth.json

#### Scenario: Newest refresh wins

- **WHEN** multiple shareable accounts match the e-mail
- **THEN** the account with the highest `last_refresh` is shared

### Requirement: Unusable accounts answer account_reauth_required

When a matching account exists but every match is excluded because it is `reauth_required` or `deactivated`, the route MUST return `503` with the machine-readable code `account_reauth_required`.

#### Scenario: Only unusable accounts match

- **WHEN** the e-mail is allowlisted and the only matching accounts are `reauth_required` or `deactivated`
- **THEN** the route returns `503` with `error.code == "account_reauth_required"`

### Requirement: Forced refresh of soon-expiring access tokens

The system MUST force-refresh the selected account when its stored access token expires within 24 hours (`_AUTH_SHARE_MIN_TTL`) and an `AuthManager` is available, before building the response.

#### Scenario: Token due within a day is refreshed first

- **WHEN** the selected account's stored access token expires within 24 hours
- **THEN** the system refreshes it with `ensure_fresh(force=True)` before answering

### Requirement: Permanent refresh failure means re-authentication

A `RefreshError` with `is_permanent` true MUST produce `503` with `error.code == "account_reauth_required"` immediately and MUST NOT record an `account_auth_shared` audit event.

#### Scenario: Permanent refresh failure

- **WHEN** the forced refresh raises a permanent `RefreshError`
- **THEN** the route returns `503` with `error.code == "account_reauth_required"`
- **AND** no `account_auth_shared` audit event is recorded

### Requirement: Transient refresh failure fallback

A transient refresh failure (`RefreshError` with `is_permanent` false, `aiohttp.ClientError`, or `asyncio.TimeoutError`) MUST serve the stored auth.json with `200` when the stored access token expires more than 300 seconds from now, and MUST otherwise answer `503` with `error.code == "auth_share_refresh_failed"`.

#### Scenario: Transient failure with a usable stored token

- **WHEN** the forced refresh raises a transient error
- **AND** the stored access token expires more than 300 seconds from now
- **THEN** the route returns `200` with the stored access token and an empty refresh token

#### Scenario: Transient failure with an expiring stored token

- **WHEN** the forced refresh raises a transient error
- **AND** the stored access token expires 300 seconds from now or sooner
- **THEN** the route returns `503` with `error.code == "auth_share_refresh_failed"`

#### Scenario: Client and timeout errors follow the transient rule

- **WHEN** the forced refresh raises `aiohttp.ClientError` or `asyncio.TimeoutError`
- **THEN** the usable-token / expiring-token rule above applies

### Requirement: Transient refresh failures are logged without token material

The system MUST log one warning `auth_share_refresh_failed account_id=<id> code=<code>` per transient failure, where `<code>` is `RefreshError.code` or the exception class name, and the entry MUST NOT contain access, refresh or id token material.

#### Scenario: Failure log names only the account and code

- **WHEN** a transient refresh failure is served from the stored token
- **THEN** one warning records the local account id and the failure code
- **AND** the warning contains no token text

### Requirement: Shared auth.json response contract

A successful response SHALL be the Codex auth.json shape with `auth_mode` `"chatgpt"`, `OPENAI_API_KEY` null, and `tokens.id_token`, `tokens.access_token` and `tokens.account_id` for the selected account. `tokens.refresh_token` MUST always be `""`. `last_refresh` SHALL be the UTC refresh time formatted as `%Y-%m-%dT%H:%M:%S.%fZ`.

#### Scenario: Successful share response

- **WHEN** a share request succeeds
- **THEN** the body carries the auth.json shape with `tokens.refresh_token == ""`
- **AND** `last_refresh` ends with `Z`

### Requirement: Shared auth.json response headers and audit

A successful share MUST send `Cache-Control: no-store, no-cache, must-revalidate, private` and `Pragma: no-cache`. On success only, the system MUST record the audit event `account_auth_shared` naming the account and e-mail, without token material.

#### Scenario: Success headers and audit

- **WHEN** a share request succeeds
- **THEN** the response carries the exact `Cache-Control` and `Pragma` values
- **AND** an `account_auth_shared` audit event is recorded without token values

#### Scenario: Audit is not written on failure

- **WHEN** a share request fails with `401`, `404` or `503`
- **THEN** no `account_auth_shared` audit event is recorded

### Requirement: Error responses use the dashboard envelope

Error responses from the route MUST use the dashboard envelope `{"error": {"code": ..., "message": ...}}`, with the codes defined for each failure above.

#### Scenario: Machine-readable 503 envelope

- **WHEN** the route answers `503`
- **THEN** the body is the dashboard envelope
- **AND** `error.code` is `account_reauth_required` or `auth_share_refresh_failed` according to the failure
