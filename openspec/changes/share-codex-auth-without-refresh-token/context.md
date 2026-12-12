# Context

## Why the fork shares an access token instead of a login

Codex installs authenticate against ChatGPT with an OAuth refresh token that is
single-use: every exchange rotates it. Two holders of the same login therefore
invalidate each other. If an operator copies the pool account's `auth.json`
(or signs the install in with the same ChatGPT account) the install refreshes
with its own copy, the pool's next refresh gets `invalid_grant`, and the
account family can be revoked. That happened on 2026-12-09, when OpenAI
revoked every session of the account while this was being set up.

The only workable split is: the pool holds the refresh token and is the only
party that refreshes; the operator's nodes receive the current access token
and re-fetch before it lapses. `refresh_token` is therefore always `""` in the
response. A node that tries to refresh with it fails locally instead of
breaking the pool.

This capability is fork-only. Upstream codex-lb has no reason to expose pooled
credentials to operator nodes, so the change is not proposed upstream; the
requirements live here so the behavior cannot drift silently.

## Example

Request:

```http
GET /api/codex/auth-share?email=pooled%40example.com HTTP/1.1
Authorization: Bearer <CODEX_LB_CODEX_AUTH_SHARE_KEY>
```

200 response (tokens are abbreviated):

```http
Cache-Control: no-store, no-cache, must-revalidate, private
Pragma: no-cache
Content-Type: application/json
```

```json
{
  "auth_mode": "chatgpt",
  "OPENAI_API_KEY": null,
  "tokens": {
    "id_token": "header.payload.signature",
    "access_token": "header.payload.signature",
    "refresh_token": "",
    "account_id": "acc_123"
  },
  "last_refresh": "2026-12-12T09:30:00.123456Z"
}
```

503 when the only account for the e-mail is unusable:

```json
{
  "error": {
    "code": "account_reauth_required",
    "message": "Account requires re-authentication"
  }
}
```

503 when a transient refresh failure leaves no usable stored token:

```json
{
  "error": {
    "code": "auth_share_refresh_failed",
    "message": "Account access token could not be refreshed"
  }
}
```

Both 503 bodies are the dashboard envelope produced by
`DashboardServiceUnavailableError`; the node can branch on `error.code`.

## Decisions and constraints

- **`404` vs `503`.** An unknown e-mail, a non-allowlisted e-mail and an
  unset key all stay `404` so the route does not disclose which accounts
  exist. An allowlisted e-mail that only has `reauth_required` or
  `deactivated` rows is a real account that needs operator action, so it is a
  `503 account_reauth_required` instead of a misleading `404`.
- **Selection.** Accounts marked for deletion are excluded (the row still
  exists during the drain window). Among the rest, the highest `last_refresh`
  wins; `paused` accounts are shared because pausing only removes an account
  from proxy selection, not from the operator's credential inventory.
- **1-day refresh window.** A token due within `_AUTH_SHARE_MIN_TTL` (24 h) is
  force-refreshed before it is served, so a node that re-fetches daily never
  receives one that lapses first.
- **300 s failure floor.** A transient refresh failure falls back to the
  stored token only while it expires more than 300 000 ms from now, compared
  with millisecond precision. Handing out a token that dies in seconds is
  worse than a clear `503`; the node retries and the pool's refresh may
  succeed later.
- **Eligibility is re-checked after refresh.** A forced refresh can outlive
  the selection: the account may be deleted, marked for deletion, or turned
  terminal by a concurrent writer (including a failed compare-and-set inside
  `AuthManager`). The row that is about to be serialized is re-read; a
  vanished or re-addressed row answers `404`, a delete-requested or terminal
  row answers `503 account_reauth_required`. Credentials are never served
  from the pre-refresh object.
- **No token material in logs.** The warning carries the local account id and
  a failure code. For a `RefreshError` that code is restricted to the codes
  this codebase classifies (`PERMANENT_FAILURE_CODES`, claim-contention and
  persist-conflict codes, `invalid_response`, `transport_error`,
  `account_paused`, `http_<3 digits>`); arbitrary upstream error text is
  logged as `unrecognized`. Non-`RefreshError` failures log the exception
  class name. Token values and upstream response bodies are never logged.
- **No new setting.** The route is off unless `CODEX_LB_CODEX_AUTH_SHARE_KEY`
  is set, and usable only for the comma-separated
  `CODEX_LB_CODEX_AUTH_SHARE_EMAILS` allowlist (PRINCIPLES.md P1: default off,
  zero-config off).

## Failure modes

- Pool account `reauth_required`/`deactivated` only → `503
  account_reauth_required`; re-import or reactivate the account.
- Forced refresh hit a permanent upstream rejection → `503
  account_reauth_required`; the `AuthManager` has already marked the account.
- Upstream unreachable / timeout / transient OAuth error:
  - stored token > 300 s: `200` with the stored token plus one warning;
  - otherwise: `503 auth_share_refresh_failed`.
- Account deleted while the refresh runs → `404`, no credentials.
- Account turns `reauth_required`/`deactivated` (or is marked for deletion)
  while the refresh runs → `503 account_reauth_required`, no credentials.
- Key unset → `404` (route disabled).
- Missing or wrong bearer → `401`.

## Code map

- `app/modules/accounts/auth_share_api.py` — bearer/allowlist gate, success
  headers and audit event, domain-error → `DashboardServiceUnavailableError`
  mapping.
- `app/modules/accounts/service.py` — `share_codex_auth`,
  `AuthShareUnavailableError`, `_AUTH_SHARE_MIN_TTL`, transient fallback.
- `app/core/exceptions.py` — `DashboardServiceUnavailableError` (existing).
- `app/core/handlers/exceptions.py` — dashboard envelope for `/api/*`
  (existing).
- `tests/integration/test_codex_auth_share.py` — route-level coverage.
