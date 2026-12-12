# Tasks

## 1. Contract and failure mapping

- [x] 1.1 Split the selection: no e-mail match stays `404`; matches whose only rows are `reauth_required`/`deactivated` raise `account_reauth_required`
- [x] 1.2 Map a permanent `RefreshError` from the forced refresh to `503 account_reauth_required` without an audit event
- [x] 1.3 Fall back to the stored auth.json on transient `RefreshError`, `aiohttp.ClientError` and `asyncio.TimeoutError` when the stored access token expires more than 300 s in the future
- [x] 1.4 Return `503 auth_share_refresh_failed` when that stored token is (nearly) expired
- [x] 1.5 Log exactly one content-free `auth_share_refresh_failed account_id=<id> code=<code>` warning per transient failure
- [x] 1.6 Keep the existing response shape, `Cache-Control`/`Pragma`, success-only `account_auth_shared` audit and the key-unset `404`

## 2. Tests

- [x] 2.1 Transient `RefreshError` with > 300 s left returns 200 with the stored token and a warning that contains no token text
- [x] 2.2 The same failure with a (nearly) expired token returns `503 auth_share_refresh_failed`
- [x] 2.3 `aiohttp.ClientError` and `asyncio.TimeoutError` follow the same rule in both branches
- [x] 2.4 Permanent `RefreshError` returns `503 account_reauth_required` and records no `account_auth_shared` event
- [x] 2.5 An allowlisted e-mail whose account is `reauth_required` or `deactivated` returns `503 account_reauth_required`
- [x] 2.6 A `paused` account is shared and records the success audit event
- [x] 2.7 Existing auth-share tests stay green

## 3. Verification

- [x] 3.1 `uv run pytest -q tests/integration/test_codex_auth_share.py`
- [x] 3.2 `uv run ruff check . && uv run ruff format --check .`
- [x] 3.3 `make typecheck`
- [x] 3.4 `uv run ruff check . && uv run ruff format --check .` pass; `make lint` stops on the pre-existing `backend_relay.py` settings-tier violation (untouched by this change)
- [x] 3.5 `openspec validate --type change --strict` and `openspec validate --specs`
- [x] 3.6 `uv run pytest -q tests/unit -k "auth or account" -x`
