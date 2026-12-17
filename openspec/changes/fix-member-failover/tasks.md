# Tasks — phase 1

## T1 member hold from usage and catalog, visibility
- [ ] 1.1 Shared key-limit deadline function; request path, usage poll and catalog use it; generation-mismatch guard fixed (C1)
- [ ] 1.2 Usage poll: `limits[]` `api_key_limit` exhausted → `KEY_LIMIT` hold inside the snapshot transaction; positive/unknown states; ordering vs newer poll, request and catalog
- [ ] 1.3 Model fetcher: bounded, sanitized 429 body parse with Retry-After; 401/403 by status
- [ ] 1.4 Catalog refresh: holds bound to pre-fetch generation; catalog cache and last error keyed by generation
- [ ] 1.5 Member API `catalog` field and card line (en/ja/ko/zh-CN)
- [ ] 1.6 Delta specs for member capabilities; `docs/codex-lb-upstream-members.md`

## T2a same-request failover and owner release
- [ ] 2.1 Product-path test first: catalog valid, member `burn_first`, ChatGPT fallback, Codex headers; key-limit 429 / 401 / 403 / `no_accounts` on handshake and as first terminal frame
- [ ] 2.2 Failure classes (C3) with single settlement and local member exclusion before the deferred hold write
- [ ] 2.3 No owner pin from a pre-dispatch failed attempt
- [ ] 2.4 Request-path retirement and sweep use C2
- [ ] 2.5 One `http_bridge_event` per rebind decision
- [ ] 2.6 Route matrix: HTTP bridge cold/live, direct WebSocket fresh/reused, `/v1/responses` and native, forced HTTP, compact pinned (document)
- [ ] 2.7 Delta specs for routing capabilities

## Verification
- [ ] 3.1 Full `uv run pytest` (throwaway DB), `make lint`, `uv run ty check`, frontend tests and lint, `openspec validate fix-member-failover --strict`
