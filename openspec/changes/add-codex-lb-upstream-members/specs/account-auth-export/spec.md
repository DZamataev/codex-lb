## ADDED Requirements

### Requirement: Members are never exported or shared

`POST /api/accounts/{id}/export/auth` MUST answer `409 unsupported_for_codex_lb_member` for a member, and the FORK
`GET /api/codex/auth-share` MUST only consider `kind = 'chatgpt'` accounts, answering a member's placeholder
e-mail exactly as an unknown address.

#### Scenario: Allow-listed placeholder e-mail

- **WHEN** a member's placeholder e-mail is allow-listed and requested through `/api/codex/auth-share`
- **THEN** the route returns `404` and no key
