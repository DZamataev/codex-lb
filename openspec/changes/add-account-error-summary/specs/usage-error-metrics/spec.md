## ADDED Requirements

### Requirement: 24h error summary source and population

`GET /api/accounts/error-summary` MUST require the dashboard session and
`accounts:read`. It MUST read raw `request_logs` attempts in
`[now - 24h, now)` using `idx_logs_account_time`, excluding
`account_id IS NULL` rows, soft-deleted rows (`deleted_at IS NOT NULL`), and
accounts pending deletion. Paused accounts and `codex_lb` members MUST remain
visible, including accounts with zero attempts.

#### Scenario: Incident pattern is visible per account

- **GIVEN** one account with 1303 attempts and 243 errors (174
  `server_is_overloaded`, 48 `invalid_api_key`, 11
  `previous_response_owner_unavailable`, 7 `server_error`, 3
  `stream_incomplete`) in the last 24h, and a healthy account with 1303
  attempts and 29 errors
- **WHEN** the dashboard calls `GET /api/accounts/error-summary`
- **THEN** the first account reports `requestCount=1303`, `errorCount=243`,
  `errorRate=243/1303`, the classes/counts above, and `lastErrorCode`
  matching its latest error
- **AND** `fleetErrorRate` is `272/2606`, `fleetErrorCount=272`, and
  `fleetRequestCount=2606`
- **AND** the healthy account reports `errorCount=29` and `errorRate=29/1303`

#### Scenario: Deleted rows are excluded and paused accounts are kept

- **GIVEN** a soft-deleted request-log row, a row with `account_id=NULL`, a
  pending-deletion account with logs, and a paused account with a log
- **WHEN** the summary is read
- **THEN** the soft-deleted row, null-account row, and pending-deletion
  account do not contribute
- **AND** the paused account appears with its counts

### Requirement: Dashboard error summary access gating

The dashboard MUST gate fetching and rendering the chip and Errors panel on
`accounts:read`. Losing that permission MUST evict cached error summaries,
hide the chip and panel, and stop further fetching.

#### Scenario: Known permission loss hides the panel and stops fetching

- **GIVEN** a populated error-summary cache and an operator whose session loses
  `accounts:read`
- **WHEN** the permission loss is observed
- **THEN** the cached summary is evicted, the chip and panel are hidden, and no
  further summary request is made

### Requirement: Error summary 403 handling

When the client still has `accounts:read` and the summary request answers
`403`, that query MUST clear its cached summary data and show an error state. A
late `403` from an evicted or cancelled query MUST NOT clear a newer query's
successful data.

#### Scenario: 403 with the grant still present clears data and shows an error

- **GIVEN** an operator who still holds `accounts:read` and a populated
  error-summary cache
- **WHEN** the next summary request returns `403`
- **THEN** that query's cached summary data is cleared and the panel shows an
  error state while the chip is hidden

#### Scenario: Late 403 from an evicted query leaves replacement data intact

- **GIVEN** an old summary query was evicted or cancelled and a replacement
  query has already succeeded
- **WHEN** the old request's `403` response arrives late
- **THEN** the replacement query's successful summary data remains cached and
  rendered

### Requirement: 24h error summary response fields

Each account entry MUST expose `accountId`, `kind`, `requestCount`,
`errorCount`, `cancelledCount`, `errorRate`, `lastErrorAt`, `lastErrorCode`,
and `classes`. `requestCount` counts `success` and non-cancelled `error`
attempts; `errorRate` is `errorCount / requestCount` (0 when empty); `classes`
carries `{class, count, topCodes}` (max 3 codes, count descending then name).
The response MUST expose `accounts`, `fleetErrorRate`, `fleetErrorCount`,
`fleetRequestCount`, and `generatedAt`.

#### Scenario: Attempt counts and class ordering follow the contract

- **GIVEN** an account with 1303 attempts and 243 errors in 5 classes, and a
  0-attempt account
- **WHEN** the summary is read
- **THEN** the first account's classes are ordered by count descending
- **AND** each class's `topCodes` holds at most three codes ordered by count
  descending then code
- **AND** the empty account reports `requestCount=0`, `errorRate=0`,
  `lastErrorAt=null`, `lastErrorCode=null`, and `classes=[]`

### Requirement: 24h error classification order

Each failed attempt MUST be classified from `error_code`,
`upstream_error_code`, `upstream_status_code`, and (owner case only)
`error_message`. Specific codes MUST be checked first, then the recorded HTTP
status (`401`/`403` → `auth`, `429` → `rate_limit`, `5xx` → `server_error`),
then generic `upstream_error`/`server_error`. A plain-body 429 normalized to
`upstream_error` MUST classify as `rate_limit`.

#### Scenario: Generic code yields to recorded status

- **GIVEN** an `upstream_error` or `server_error` row with status 401 or 403
- **WHEN** the summary is classified
- **THEN** the class is `auth`
- **AND** with status 429 the class is `rate_limit`
- **AND** an `upstream_error` row with status 503 is `server_error`
- **AND** a specific code such as `invalid_api_key` wins over recorded status

### Requirement: 24h auth, rate-limit and quota classes

Failed attempts MUST classify these classes: `auth` (`invalid_api_key`,
`member_auth_rejected`, `member_forbidden`, `token_*`, `refresh_token_*`,
`account_auth_invalidated`, `account_deactivated`, `deactivated_workspace`,
401/403); `rate_limit` (`usage_limit_reached`, `rate_limit_exceeded`, 429);
`quota` (`insufficient_quota`, `quota_exceeded`, `usage_not_included`).

#### Scenario: Account, rate-limit and quota codes map to their classes

- **GIVEN** rows with `member_auth_rejected`, `usage_limit_reached`, and
  `insufficient_quota`
- **WHEN** the summary is classified
- **THEN** they classify as `auth`, `rate_limit`, and `quota` respectively

### Requirement: 24h overload and server-error classes

Failed attempts MUST classify `overloaded` (`server_is_overloaded`,
`overloaded_error`) and `server_error` (`server_error`, `upstream_error`,
`upstream_request_timeout`, `member_redirect_refused`, other 5xx).

#### Scenario: Overload and server-error codes map to their classes

- **GIVEN** rows with `server_is_overloaded`, `upstream_request_timeout`, and
  status 503 with an unrecognized code
- **WHEN** the summary is classified
- **THEN** they classify as `overloaded`, `server_error`, and `server_error`
  respectively

### Requirement: 24h stream and continuity classes

Failed attempts MUST classify `continuity` (`previous_response_owner_unavailable`,
`previous_response_not_found`, `continuity_owner_unavailable`, or
`upstream_unavailable` with the owner message) and `stream_broken`
(`stream_incomplete`, or `upstream_unavailable` without the owner message).

#### Scenario: Owner message separates continuity from stream_broken

- **GIVEN** an `upstream_unavailable` attempt whose message is
  `Previous response owner account is unavailable; retry later.` and another
  `upstream_unavailable` with a different message
- **WHEN** the summary is classified
- **THEN** the first classifies as `continuity`
- **AND** the second classifies as `stream_broken`

### Requirement: 24h capacity, policy and other classes

Failed attempts MUST classify `member_capacity` (`member_no_accounts`,
`member_model_unavailable`), `policy` (`cyber_policy` and safety/policy codes),
and `other` for everything else. `lastErrorCode`/`topCodes` MUST prefer a
concrete `error_code`, falling back to `upstream_error_code`, then
`http_<status>`, then `unknown`.

#### Scenario: Capacity and policy codes classify correctly

- **GIVEN** rows with `member_no_accounts`, `cyber_policy`, and an unknown
  `mystery_error`
- **WHEN** the summary is classified
- **THEN** they classify as `member_capacity`, `policy`, and `other`

### Requirement: 24h error chip rule

The dashboard MUST show an error chip on the account card, the accounts list
item, and an "Errors (24h)" panel in account detail when the summary satisfies:
`errorCount >= 20 AND (errorCount * 10 >= requestCount OR
(fleetErrorCount > 0 AND requestCount > 0 AND errorCount * fleetRequestCount
>= 3 * fleetErrorCount * requestCount))`. Comparisons are inclusive integer
products. No "consider preserve" hint or automation is allowed.

#### Scenario: Chip boundaries are inclusive

- **GIVEN** an account with 19 errors at a 95% error rate
- **WHEN** the chip rule is evaluated
- **THEN** no chip is shown
- **AND** with 20 errors and exactly a 10% error rate the chip is shown, while
  20 errors in 201 requests is hidden
- **AND** with a rate below 10% and exactly 3× the fleet error rate using the
  fleet counts the chip is shown, while just below 3× it is hidden
- **AND** a zero fleet count with a rate below 10% shows no chip

### Requirement: Cancelled attempts are excluded using the Request Logs rule

The summary MUST reuse the Request Logs cancellation rule: rows with
`status = 'cancelled'` and legacy rows with `status = 'error'` and
`error_code = 'interrupted'` MUST be counted in `cancelledCount` and MUST be
excluded from both `errorCount` and the `requestCount` denominator.

#### Scenario: Legacy interrupted row is cancelled, not an error

- **GIVEN** one `success`, two `cancelled`, one legacy `error/interrupted`, and
  one genuine `error` row
- **WHEN** the summary is computed
- **THEN** `requestCount=2`, `errorCount=1`, `cancelledCount=3`, and
  `errorRate=0.5`
- **AND** the interrupted row does not appear in `classes` or `lastErrorCode`

### Requirement: Errors panel shows classes, last error, and Request Logs link

The account detail "Errors (24h)" panel MUST show summary counts, classes with
top codes, last error (or an empty state), and a Request Logs link for that
account, `timeframe=24h`, with `error`, `rate_limit`, and `quota` statuses. The
panel MUST NOT render a routing-policy selector and MUST stay visible while
loading and on request failure, hidden only without `accounts:read`.

#### Scenario: Panel renders the summary and links to filtered Request Logs

- **GIVEN** an account whose 24h summary has `overloaded` and `auth` classes
- **WHEN** the operator opens account detail
- **THEN** the panel shows both classes with their top codes and the last error
  code and time
- **AND** the link opens `/dashboard` with the account filter, `timeframe=24h`,
  and `status=error`, `status=rate_limit`, `status=quota`
- **AND** no routing-policy selector is rendered inside the panel

#### Scenario: Panel shows loading and error states

- **GIVEN** the summary request is still pending or returns an error
- **WHEN** the operator views the panel
- **THEN** the panel stays visible with a loading or error state
