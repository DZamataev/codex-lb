# share-codex-auth-without-refresh-token

## Why

An operator's own Codex installs that sign in with a pooled ChatGPT account get
their own refresh token. ChatGPT rotates refresh tokens on every exchange, so
the second holder refreshing logs the pool (and the other install) out; on
2026-12-09 OpenAI revoked every session of the affected account while the
operator was iterating on this. Giving the install a copy of `auth.json` cannot
work either, because that copy contains the pool's refresh token.

The fork therefore serves only the pool account's current access token, with an
empty refresh token, and relies on the pool to keep refreshing. That route has
been running in production without an OpenSpec artifact, it cannot express
"re-authentication required" (a refresh failure becomes a 500 and looks like a
balancer bug), and it silently serves a soon-to-expire token when the refresh
fails.

## What Changes

- Keep `GET /api/codex/auth-share?email=<address>` as a fork-only,
  bearer-key-protected, e-mail-allowlisted route that hands out a pooled
  account's Codex `auth.json` with `refresh_token: ""`.
- Answer `503 account_reauth_required` instead of `404`/`500` when the
  allowlisted e-mail resolves only to `reauth_required` or `deactivated`
  accounts, or when a forced refresh fails permanently (the `AuthManager` has
  already marked the account).
- Answer `503 auth_share_refresh_failed` when a transient refresh failure
  (`RefreshError` that is not permanent, `aiohttp.ClientError`,
  `asyncio.TimeoutError`) leaves a stored access token that expires within
  300 s. When the stored token still has more than 300 s, serve it and log one
  content-free `auth_share_refresh_failed account_id=… code=…` warning.
- Keep every other behavior unchanged and specify it: selection by newest
  `last_refresh` with `paused` accounts eligible, the exact response shape,
  `Cache-Control`/`Pragma`, the success-only `account_auth_shared` audit event,
  and the route disappearing (404) while the key setting is unset.
- Extend `tests/integration/test_codex_auth_share.py` with the failure mapping,
  the `paused` case and the terminal-status case.
- No new setting, dependency, database schema or dashboard surface.

## Non-goals

- No refresh-token sharing, and no refreshing on behalf of the caller: the
  pool remains the only refresh-token holder.
- No dashboard UI for the route; it is an operator-to-node API.
- No change to `/api/accounts/{id}/export/auth`, which is a separate,
  authenticated operator export that intentionally includes the refresh token.

## Impact

- `app/modules/accounts/auth_share_api.py` maps the new domain error to the
  dashboard 503 envelope.
- `app/modules/accounts/service.py` (`share_codex_auth`) gains the selection
  split, the refresh-failure fallback and the terminal-status error.
- `tests/integration/test_codex_auth_share.py` covers the new behavior.
- Capability: `account-auth-export` (new requirements for the share route).
- Changes no response for a healthy account and no existing route.
