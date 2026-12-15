## File ownership

One owner per file; a file that changes hands is listed with its order.

| Track | Owns |
|---|---|
| T1 — schema, contracts, management, card | `app/db/models.py`; `app/db/alembic/versions/20261216_000000_add_codex_lb_upstream_members.py`; `app/modules/accounts/{codex_lb_member.py, api.py, service.py, repository.py, schemas.py, mappers.py}`; FORK `app/modules/accounts/auth_share_api.py`; `app/modules/oauth/service.py`; `frontend/src/features/accounts/{api.ts, schemas.ts, hooks/use-codex-lb-members.ts}`; `frontend/src/features/accounts/components/{account-list-item.tsx (first), accounts-page.tsx, add-codex-lb-member-dialog.tsx, account-usage-panel.tsx}`; `frontend/src/features/accounts/components/{account-actions.tsx, account-token-info.tsx, account-proxy-binding.tsx}` (member-only hiding); `app/modules/rate_limit_reset_credits/api.py` (member guard); `app/modules/oauth/api.py` (409 mapping); `Makefile` (`POSTGRES_PYTEST_TARGETS`); `mkdocs.yml` (nav); this change folder; `docs/codex-lb-upstream-members.md` |
| T2 — selection gate, hold, usage, catalog, pool filter | `app/modules/proxy/load_balancer.py`; `app/core/balancer/{logic.py, types.py}`; `app/modules/proxy/_load_balancer/{types.py, model_eligibility.py, image_host.py}`; `app/modules/usage/updater.py`; `app/modules/accounts/codex_lb_usage.py`; `app/core/usage/{refresh_scheduler.py, __init__.py}`; `app/core/clients/model_fetcher.py`; `app/core/openai/{model_refresh_scheduler.py, member_catalog.py}`; FORK `app/modules/proxy/_service/rate_limit.py`; FORK `app/modules/proxy/helpers.py`; `app/modules/proxy/api.py`; `app/modules/proxy/service.py`; `app/modules/proxy/_service/file_ops.py` (eligibility check only); `app/modules/api_keys/service.py`; `app/modules/dashboard/service.py` |
| T3 — transports, error normalization, refresh bypass | `app/core/clients/{proxy.py, proxy_websocket.py, codex.py, native_egress.py}`; `app/modules/proxy/_service/{streaming/*, websocket/mixin.py, http_bridge/*, compact.py, support.py, warmup.py}`; `app/modules/proxy/codex_lb_errors.py`; `app/modules/accounts/{auth_manager.py, probe_sender.py}`; `app/core/auth/guardian.py`; `app/modules/limit_warmup/service.py`; `app/modules/quota_planner/warmup.py`; `app/modules/automations/service.py` |
| T4 — error summary (separate change `add-account-error-summary`) | `components/account-list-item.tsx` (after T1) and its own files |

Order: T1 first (contracts, migration, this change); T2 commit 1 (selection gate and hold block); then T3 and the
rest of T2 in parallel.

## 1. T1 — schema, contracts, management, card

- [x] 1.1 Add the `accounts` member columns and `usage_history.capacity_credits` with an additive migration whose
  downgrade refuses while members exist.
- [x] 1.2 Add the shared contract module `app/modules/accounts/codex_lb_member.py` (kinds, hold reasons, eligibility
  flag name, guards, errors, request options, redaction, compare-and-set hold writers).
- [x] 1.3 Add `POST /api/accounts/codex-lb` and `PUT /api/accounts/{id}/codex-lb` with origin validation, `preserve`
  default, immutable origin and key-replace generation bump.
- [x] 1.4 Refuse members on ChatGPT-only actions (`409 unsupported_for_codex_lb_member`), on held direct probes
  (`409 member_on_hold`), in OAuth targeting and credential replacement, and in auth share.
- [x] 1.5 Expose `kind`, `upstreamBaseUrl`, `apiKeyConfigured`, `memberHold` and `memberUsageStaleSince` on account
  summaries; member capacity from usage rows.
- [x] 1.6 Add the dashboard add/edit dialog, list badge and member card.
- [x] 1.7 Tests: migration up/down (SQLite, PostgreSQL) with refusal; validation incl. self-`Host`; key never in
  responses, audit or logs; generation bump and hold clear; `baseUrl` edit 422; 409s; auth share; OAuth; hold
  compare-and-set; frontend dialog, list item and card.
- [ ] 1.8 Read member `usage_history.capacity_credits` on the SQLite fast path of
  `UsageRepository.latest_by_account` (T2).

## 2. T2 — selection gate, hold, usage, catalog, pool filter

- [ ] 2.1 `select_account(..., allow_codex_lb_members=False)` filtering before sticky/owner and cached inputs;
  held member as a hard block.
- [ ] 2.2 Ingress ineligibility for images, Chat Completions, `file_id` inputs and the image host.
- [ ] 2.3 Member `/v1/usage` poll from every refresh entry point; hold lifecycle writes and poll-only clears.
- [ ] 2.4 Member capacity from fresh rows (`None` when stale or missing).
- [ ] 2.5 Per-process member catalogs; catalog-only eligibility; additional-quota gating exemption.
- [ ] 2.6 ChatGPT-only pool aggregates on every listed surface.

## 3. T3 — transports, error normalization, refresh bypass

- [ ] 3.1 Member base URL, bearer key, no `chatgpt-account-id`, aiohttp only, no redirects at every eligible site.
- [ ] 3.2 Refresh bypass in `ensure_fresh`, the guardian and every `401` → forced-refresh branch.
- [ ] 3.3 Error normalization at the parse boundary; raw codes kept in request logs.
- [ ] 3.4 Member rate-limit frames and headers never reach clients; no live ingestion.
- [ ] 3.5 Direct WebSocket transport marker untouched by member opens.
- [ ] 3.6 Background senders refuse members; probe sender refuses held members.
