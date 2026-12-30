## Why

A usage poll that finds a codex-lb member's key limit exhausted holds the member until the limit's
reset, up to 35 days away. While the hold is active nothing polls the member, so when the member's
operator raises the limit the hold stays: the member is not selected, **Test account** answers
`409 member_on_hold`, and only replacing the key or waiting for the reset ends it. On 2026-12-30 a
member with 60 % of its weekly cost limit left was still held by a poll from three days earlier.

## What Changes

- A `key_limit` hold written by a usage poll is rechecked through `GET <origin>/v1/usage` every 30
  minutes. The existing rule then applies: entirely positive own limits clear it.
- The interval counts from the member's last poll attempt in the process, so failed rechecks wait
  too, and a restart allows one recheck at once.
- Unchanged: `no_capacity` holds, and `key_limit` holds a request or catalog check placed or
  confirmed. `/v1/usage` may not show the limit that rejected the request, so a poll cannot clear
  them and none is sent.

## Capabilities

### Modified Capabilities

- `usage-refresh-policy`: poll-originated key-limit holds are rechecked.

## Impact

- Code: `app/modules/accounts/codex_lb_usage.py`. No schema, setting, API or frontend change.
- Load: at most two extra `GET /v1/usage` per hour per held member and process.
