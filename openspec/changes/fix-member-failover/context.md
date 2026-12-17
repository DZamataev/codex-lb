# Context — fix-member-failover

## Contracts shared by both tracks

C1. Member hold. Holds stay in `member_hold_*` (status stays `active`). Kinds: `AUTH` blocks until a successful
usage check even after `until`; `NO_CAPACITY` 60 s; `KEY_LIMIT` until the member's reset when
`now < until <= now + 35 d`, else 60 s. One pure function computes the key-limit deadline from (reset candidates,
Retry-After read at receipt, now). Every hold write is bound to the key generation and hold version observed before
the remote call; an observation made under another key generation is dropped before any fallback hold. Recovery
(clearing) is strict on version; an initial hold may merge per the existing `apply_member_hold` rules. The hold
origin (poll vs request vs catalog) must be provable so a positive poll clears only holds placed by an older poll
observation.

C2. Owner unavailability for rebind (request path, evaluated on the account row re-read under the existing lock
and mirrored in the UPDATE predicate together with hold generation/version):
- `deactivated`, `paused`: unavailable.
- `reauth_required`: unavailable when routing eligibility says it cannot be selected now.
- `rate_limited` / `quota_exceeded`: unavailable when `reset_at` is NULL or `>= deadline` (existing rule).
- member with an active hold (`AUTH` regardless of `until`; others while `until > now`): unavailable
  (operator decision 2026-12-17: move at once even on a short hold; prompt-cache loss accepted).
- member without a usable catalog for the model: a local, per-process selection bypass only; never a durable
  retirement.
- healthy owner excluded only by routing policy, additional quota or API-key scope: available (unchanged).
The stale-owner sweep keeps `reset_at IS NULL OR reset_at < now` and its 6 h age rule; for members it counts only
`AUTH` holds and `KEY_LIMIT` holds whose `until` lies beyond the sweep's age window; a fresh short hold on an idle
row does not retire it.

C3. Failure classes on a member attempt: (a) local failure before send/handshake → retry on fallback, no penalty
beyond the hold; (b) member's confirmed rejection from the closed list before any output, on an unanchored and
unpinned turn → retry once, operation identity kept, single settlement. The closed list is the existing
`MEMBER_FAILOVER_CODES`: the hold codes `member_key_limit`, `member_auth_rejected` (401), `member_forbidden` (403),
`member_no_accounts`, plus `member_model_unavailable` and `member_redirect_refused`, which fail over without a hold
(as `add-codex-lb-upstream-members` already requires); `server_is_overloaded` and a plain (non-key-limit)
`rate_limit_exceeded` keep their existing handling. Forced HTTP keeps its existing bounded attempt budget for
confirmed refusals (a refusal executes no work); (c) ambiguous (close without events, timeouts, unknown terminal,
a terminal carrying output, visible output, a client-anchored follow-up) → no member-specific retry. Generic
transport retry policies that apply to every account (for example the forced-HTTP retry of an idle first event)
keep their existing handling.

## Evidence

Root-cause analysis with code lines at `1f4a1a19d` is kept outside the repo by the operator (scratch folder
`2026-12-17-codex-lb-owner-pin`); key facts are restated in `proposal.md`.
