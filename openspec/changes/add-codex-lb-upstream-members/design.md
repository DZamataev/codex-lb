## Context

Selection works on column-only clones of `accounts` rows (`app/db/snapshot.py`), the balancer already ranks
accounts by `routing_policy`, and every header builder sends `Bearer <access token>` plus `chatgpt-account-id`
when one is set. A peer codex-lb accepts `Bearer <api key>` on the same Codex paths. The operator's answers
(2026-12-15): member quota is not summed into pool totals (Q1); a member `401` is a temporary hold, never a
deactivation (Q2).

## Goals / Non-Goals

Goals: one member is one pool account; manual `routing_policy` priority; fail-closed eligibility; hold state
shared across replicas; no secret or member rate-limit data reaching clients or logs.

Non-goals (v1): files, transcription, Codex control/thread goals, realtime, images and every other unary path;
hop/loop headers between fork instances; dial-time IP pinning; a weight cap for members; member-only models in our
`/models` listings; keeping request history of deleted accounts.

## Decisions

1. **Vehicle: an `accounts` row.** All member configuration is columns on `accounts` (no side table) so it
   survives `clone_row`. The API key is Fernet-encrypted in `access_token_encrypted`; `chatgpt_account_id` stays
   NULL; `refresh_token_encrypted`/`id_token_encrypted` hold `encrypt("")`. Rows are inserted directly, never
   through the OAuth slot/merge path. `model_sources` was rejected: it is chosen by model name, has no routing
   policy and is HTTP-only.
2. **Eligibility is an explicit opt-in.** `LoadBalancer.select_account(..., allow_codex_lb_members=False)`;
   only the Codex-native response call sites pass `True`. Sticky owners and cached inputs are filtered the same
   way, so a member never leaks onto an ineligible path through affinity.
3. **Hold record.** `member_hold_reason` (`auth` | `no_capacity` | `key_limit`), `member_hold_until`,
   `member_hold_level` (auth escalation step) and `member_hold_version`, plus `upstream_key_generation`. Every
   write is compare-and-set: holds on the key generation, clears on (generation, hold version) and only after
   `hold_until`. A key replace bumps the generation and clears the hold, so late results for an old key are
   ignored.
4. **Auth holds clear only through the usage poll.** A usage `200` proves the key works for `/v1/usage`; it
   clears an expired auth hold without reclassifying the earlier Responses failure. No real turn is spent on a
   bad key.
5. **Origin is immutable.** Moving a member to a new origin is delete + add; this keeps request-log attribution,
   key generation and peer-side response ownership coherent.
6. **Contracts module.** `app/modules/accounts/codex_lb_member.py` holds the kinds, hold reasons, flag name,
   guards (`require_chatgpt_account`, `pool_quota_accounts`, `member_backend_base_url`), request options
   (`member_http_kwargs`), redaction and the hold writers, so every track uses one definition.

## Risks / Trade-offs

- Under `capacity_weighted` a `normal` member weighs its full reported remaining credits and can take most fresh
  traffic; members are created on `preserve` and promoted deliberately.
- The peer closes idle WebSockets; affinity-only idle closes reconnect with full context and carry no penalty.
- Peer key rotation can orphan peer-side `previous_response_id` chains; the client retries with full context.
- Clients see ChatGPT-only quota and may see "exhausted" while a member still serves (Q1).
- Two fork instances must not list each other as members (no hop guard in v1); self-origin is rejected.

## Migration Plan

Additive, inspector-guarded upgrade; server defaults backfill existing rows (`kind='chatgpt'`, counters `0`).
Downgrade refuses while any `kind='codex_lb'` row exists and names the dashboard deletion as the fix, so deleted
members go through the normal deletion flow and its request-log/rollup handling.
