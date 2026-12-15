## ADDED Requirements

### Requirement: Member errors are normalized at the parse boundary

Errors from a codex-lb member MUST be normalized where the upstream error or WebSocket error event is built, before
any retry, replay or health decision, identically for HTTP, SSE `response.failed` (including a status-less
`no_accounts`) and WebSocket terminal shapes. `request_logs.upstream_error_code` and `upstream_status_code` MUST
keep the raw member values with `failure_phase = 'upstream'`.

#### Scenario: Status-less no_accounts in response.failed

- **WHEN** a member stream ends with `response.failed` carrying `no_accounts` and no status
- **THEN** it is handled exactly like an HTTP `503 no_accounts` from the member

### Requirement: Member error codes map to fixed actions

Member `401` → `member_auth_rejected` and `403` → `member_forbidden` (auth hold, fail over); `503 no_accounts` →
`member_no_accounts` (`no_capacity` hold, fail over); `no_plan_support_for_model`, `quota_exhausted`,
`no_additional_quota_eligible_accounts`, `additional_quota_data_unavailable` → `member_model_unavailable` (no
penalty, fail over this request); `proxy_overloaded` → `server_is_overloaded`; `3xx` → `member_redirect_refused`.
Other codes MUST keep their existing handling.

#### Scenario: Member 401 followed by a local success

- **WHEN** a member answers `401` before any output and a ChatGPT account then serves the request
- **THEN** two attempt rows are logged, the first with the member's raw `upstream_error_code` and `error_code`
  `member_auth_rejected`

### Requirement: Member failover keeps ownership and settlement rules

Failover after a member error MUST keep the existing ownership rules: pinned or client-visible work is never
retried elsewhere, `previous_response_owner_unavailable` from a member is passed through without failover, and
API-key reservations settle exactly once before health writes.

#### Scenario: Visible output already sent

- **WHEN** a member fails after output reached the client
- **THEN** the request is not retried on another account and the reservation settles once
