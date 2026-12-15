## ADDED Requirements

### Requirement: Pool rate-limit surfaces exclude members

`/backend-api/wham/usage` (key and bearer paths), the WebSocket `codex.rate_limits` substitution and the dashboard
pool totals and projections MUST aggregate only `kind = 'chatgpt'` accounts, filtered before windows, resets,
credits and availability are collected. Local pool quota MAY read exhausted while a member can still serve.

#### Scenario: Member with an earlier reset

- **WHEN** a member reports a window that resets before every ChatGPT account's window
- **THEN** `/backend-api/wham/usage` reports the ChatGPT accounts' reset, not the member's
