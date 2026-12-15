## ADDED Requirements

### Requirement: Selection honors the codex-lb member eligibility flag

`LoadBalancer.select_account` SHALL accept `allow_codex_lb_members`, default `False`, and MUST exclude
`kind = 'codex_lb'` accounts unless it is `True`. The exclusion MUST apply before sticky-owner resolution and to
cached selection inputs. A held member MUST be a hard routing block (`blocks_routing`) that the error-backoff and
overload fallbacks cannot re-admit.

#### Scenario: Flag not passed

- **WHEN** a caller selects without `allow_codex_lb_members=True`
- **THEN** no member is returned, even as the only active account or as the sticky owner

#### Scenario: Held member during backoff fallback

- **WHEN** every eligible account is in error backoff and one member is held
- **THEN** the backoff fallback may re-admit the ChatGPT accounts but never the held member

### Requirement: Manual routing policy ranks members like accounts

Within the best health tier a member's `routing_policy` (`burn_first`, `normal`, `preserve`) MUST rank it exactly
as it ranks a ChatGPT account; strategies that bypass the policy tier bypass it for members too.

#### Scenario: Burn-first member on an eligible path

- **WHEN** a healthy `burn_first` member and a healthy `normal` ChatGPT account are eligible for a
  `/backend-api/codex/responses` request
- **THEN** the member is selected

#### Scenario: Preserve member

- **WHEN** a `preserve` member and a healthy ChatGPT account are eligible
- **THEN** the ChatGPT account is selected, and the member only once the ChatGPT account is rate-limited
