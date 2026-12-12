## MODIFIED Requirements

### Requirement: OpenAI error path families include their exact roots

Locally generated HTTP errors for exact `/v1` and `/backend-api` requests MUST
use the same OpenAI-compatible external error envelope as requests under
`/v1/` and `/backend-api/`. Exact roots, trailing-slash roots, and unknown child
paths that no registered route or router owns MUST preserve equivalent HTTP
status, error type, error code, and message semantics. A `/backend-api/*` path
owned by the backend relay SHALL answer an anonymous read (no ChatGPT bearer)
with HTTP 401 and `error.code = invalid_api_key`, because relaying requires the
caller's own credential. This classification MUST NOT change dashboard,
static-asset, health, or other non-OpenAI route error formats.

#### Scenario: Exact OpenAI family roots are not found

- **WHEN** a client sends `GET /v1` or `GET /backend-api`
- **THEN** the service returns HTTP 404
- **AND** the body is an OpenAI error envelope with
  `error.type = invalid_request_error`, `error.code = not_found`, and
  `error.message = Not Found`

#### Scenario: Equivalent OpenAI family paths remain consistent

- **WHEN** a client requests a trailing-slash root or unknown child under
  `/v1/`, or the unowned `/backend-api` root
- **THEN** the service returns the same 404 OpenAI error contract as the exact
  family root

#### Scenario: Backend relay paths refuse an anonymous read

- **WHEN** a client requests `GET /backend-api/` or an unknown child under
  `/backend-api/` without a ChatGPT bearer
- **THEN** the backend relay declines before any upstream attempt
- **AND** the service returns HTTP 401 with
  `error.type = authentication_error` and `error.code = invalid_api_key`,
  naming the missing ChatGPT token

#### Scenario: Non-OpenAI routes retain their native error formats

- **WHEN** a request fails on a dashboard, static-asset, health, or other
  non-OpenAI route
- **THEN** the service retains that route family's existing external error
  format
