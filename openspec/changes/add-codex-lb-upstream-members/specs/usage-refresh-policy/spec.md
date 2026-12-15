## ADDED Requirements

### Requirement: Members are polled through the peer usage endpoint

Every usage refresh entry point (scheduler, request-path, forced, fleet and rate-limit refresh) MUST dispatch a
`kind = 'codex_lb'` account to `GET <origin>/v1/usage` with its bearer key, Codex client headers and no redirects,
and MUST NOT call the ChatGPT usage endpoint with a member key. `401`/`403` follow the member hold lifecycle; `5xx`,
timeouts and `3xx` keep the existing rows and change nothing else.

#### Scenario: Forced refresh of a member

- **WHEN** an operator probe forces a usage refresh of a member
- **THEN** the peer's `/v1/usage` is called and the ChatGPT usage client is not

### Requirement: Member usage windows follow the peer's credit limits

Per window, an own `limits[]` entry with `source == "api_key_limit"` MUST win over the `upstream_limits[]` entry
with `source == "aggregate"`; only `limit_type == "credits"` entries with a null `model_filter` count. `5h` maps to
`primary` (300 min) and `7d`/`weekly` to `secondary` (10080 min). A window with `max_value <= 0` or an invalid or
past `reset_at` MUST be skipped.

#### Scenario: Peer reports only a weekly aggregate

- **WHEN** the peer reports only a 7-day aggregate credits window with `max_value = 37800` and `current_value = 6426`
- **THEN** one `secondary` row is stored with `used_percent ≈ 17.0` and `capacity_credits = 37800`
- **AND** the member has no `primary` row

### Requirement: Member usage rows carry capacity and expire fast

A stored member row MUST carry `used_percent = current / max * 100` (clamped), `capacity_credits = max_value` and
NULL `credits_*`. A successful poll that omits a window MUST mark that window unknown immediately. Member rows older
than 600 s or with an elapsed `reset_at` MUST be ignored for selection. An own exhausted `daily` limit places a
`key_limit` hold; `monthly` and `daily` windows are otherwise not stored.

#### Scenario: Stale member usage

- **WHEN** the newest member usage row is older than 600 s
- **THEN** selection treats the member's capacity as unknown, not zero
