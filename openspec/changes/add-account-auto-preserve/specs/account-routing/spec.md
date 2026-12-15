## ADDED Requirements

### Requirement: Per-account auto-preserve flag

Each account SHALL have a persisted `auto_preserve_enabled` flag. New `codex_lb` members SHALL
start with the flag on and ChatGPT accounts with the flag off. The migration SHALL turn the
flag on for existing `codex_lb` members and arm them at the upgrade time.

#### Scenario: Defaults by account kind

- **WHEN** an operator adds a `codex_lb` member
- **THEN** the member has auto-preserve on and is armed at creation
- **AND** a ChatGPT account added or upgraded keeps auto-preserve off

### Requirement: Auto-preserve fault counting

For an account, the auto-preserve evaluation SHALL read its request-log attempts in
`[max(now - 24h, auto_preserve_armed_at), now)` with the 24h error-summary row rules.
Cancelled rows SHALL NOT be attempts. Faults SHALL be failed attempts classified as `auth`,
`overloaded`, `server_error`, or `stream_broken`. The threshold SHALL be met when faults are
at least 20 and `faults * 100 >= attempts * 10`.

#### Scenario: Below the floor or outside the window nothing changes

- **GIVEN** accounts with auto-preserve on and policy `normal` having respectively 19 faults,
  20 faults over 202 attempts, only `rate_limit`/`quota`/`member_capacity`/`continuity`/
  `policy`/unclassified errors, or faults recorded only before `auto_preserve_armed_at` or
  more than 24h ago
- **WHEN** the pass runs
- **THEN** none of them changes routing policy

#### Scenario: Cancelled rows leave the denominator

- **GIVEN** 180 successes, 20 `upstream_unavailable` stream failures and 60 cancelled rows
- **WHEN** the pass runs
- **THEN** the account is evaluated as 20 faults over 200 attempts and is switched

### Requirement: Automatic preserve pass

A leader-only background pass SHALL periodically evaluate every account that is not pending
deletion, has auto-preserve on, and whose routing policy is not `preserve`. When the threshold
is met it SHALL set the routing policy to `preserve`, record the switch time, the previous
policy, the fault and attempt counts and up to three most frequent fault codes, and invalidate
the account selection cache. The pass MUST NOT change a routing policy in any other way.

#### Scenario: A member with sustained own faults is preserved

- **GIVEN** a `codex_lb` member with routing policy `normal`, auto-preserve on, and in the
  window 150 successes, 25 `server_is_overloaded`, 10 `server_error`, 5 `stream_incomplete`,
  50 `usage_limit_reached` errors and 40 cancelled rows
- **WHEN** the pass runs
- **THEN** the member's routing policy is `preserve`
- **AND** the recorded previous policy is `normal`, with 40 faults over 240 attempts and top
  codes `server_is_overloaded`, `server_error`, `stream_incomplete`

#### Scenario: Ineligible accounts are skipped

- **GIVEN** accounts with heavy faults that have auto-preserve off, are already `preserve`, or
  are pending deletion
- **WHEN** the pass runs
- **THEN** none of them is changed and no automatic marker is recorded

#### Scenario: The pass never restores a policy

- **GIVEN** an account the pass switched to `preserve`
- **WHEN** later passes run
- **THEN** the account stays `preserve` with its marker until an operator changes it

### Requirement: Operator routing decisions re-arm auto-preserve

An operator routing-policy change SHALL clear the automatic-preserve marker and set
`auto_preserve_armed_at` to the change time, whatever value is chosen. Turning auto-preserve on
SHALL clear the marker and arm the account at the change time; turning it off SHALL clear the
marker. The automatic switch MUST NOT apply when the account's policy, arming time, or flag
changed after the pass read them.

#### Scenario: Manual policy change restarts the count

- **GIVEN** an account the pass switched to `preserve` because of 30 faults in the last hour
- **WHEN** the operator sets its routing policy to `normal`
- **THEN** the marker is cleared and the account is armed at the change time
- **AND** the next pass does not switch it again on the same 30 faults

#### Scenario: Concurrent operator change wins

- **GIVEN** the pass has read an account as a candidate
- **WHEN** the operator re-selects its routing policy before the pass writes
- **THEN** the pass does not switch the account

### Requirement: Auto-preserve toggle API

`PUT /api/accounts/{account_id}/auto-preserve` with `{"enabled": bool}` SHALL require
`accounts:write`, answer `404` for unknown or pending-deletion accounts, and return the
account id and the new value. The accounts list SHALL expose `autoPreserveEnabled` and, while
the automatic `preserve` stands, `autoPreserve` with the switch time, previous policy, fault and
attempt counts, and top codes.

#### Scenario: Toggle API

- **WHEN** an operator with `accounts:write` sends `PUT /api/accounts/{id}/auto-preserve` with
  `{"enabled": true}` for an existing account
- **THEN** the response is `{"accountId": "<id>", "enabled": true}` and the account is armed now

### Requirement: Auto-preserve dashboard display

The account detail SHALL show an "Auto-preserve on errors" toggle next to the routing policy
and, for an automatic `preserve`, a notice with the switch time, the counts and rate, the most
frequent code, and the previous policy. The account list SHALL mark an automatic `preserve`
badge.

#### Scenario: Operator sees why an account was preserved

- **GIVEN** an account automatically preserved two hours ago with 34 faults over 210 attempts,
  mostly `server_is_overloaded`, previously `normal`
- **WHEN** the operator opens its account detail
- **THEN** the notice reads "Auto-preserved 2 hours ago: 34/210 faults (16.2%) in 24h, mostly
  server_is_overloaded — was Normal"
- **AND** the account list shows the `preserve` badge marked "auto"
