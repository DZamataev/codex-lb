# Context: add-account-auto-preserve

- **Own faults only.** `auth`, `overloaded`, `server_error` and `stream_broken` describe the
  account or member itself. `rate_limit`, `quota` and `member_capacity` are capacity signals
  already handled by cooldowns, quota routing and member holds; `continuity` and `policy`
  are request-bound; `other` is unclassified. They stay in the attempt denominator but are
  never faults. Cancelled rows (including legacy `error/interrupted`) are neither.
- **Same rows as the chip.** The pass reuses `load_account_error_summary` from
  `app/modules/request_logs/error_summary.py`, so row semantics, cancellation and
  classification cannot drift from the dashboard. The floor (`20`, `10%`) is
  `ERROR_ALERT_MIN_COUNT` / `ERROR_ALERT_MIN_RATE_PERCENT`, the backend mirror of the chip's
  frontend constants; the chip's extra "3x the fleet rate" branch is deliberately not used for
  automation.
- **Operator decisions are binding.** The pass only ever moves an account to `preserve` and
  never back. Every manual routing-policy write (even re-selecting the current value) and
  turning the flag on set `auto_preserve_armed_at = now`, so the window restarts and the
  history that caused the switch cannot flip the account straight back. The write is a
  compare-and-set on policy, arming time and flag, so an operator change between evaluation and
  write wins.
- **Example.** A member with 150 successes, 25 `server_is_overloaded`, 10 `server_error`,
  5 `stream_incomplete`, 50 `usage_limit_reached` and 40 cancelled rows has 40 faults over 240
  attempts (16.7%) and is switched; the notice reads
  "Auto-preserved 2 minutes ago: 40/240 faults (16.7%) in 24h, mostly server_is_overloaded — was Normal".
- **Cost.** One indexed grouped query per enabled, non-preserve account per minute on the
  leader; members and opted-in accounts are few.
- **Not audited.** Manual routing-policy changes do not write audit rows today; the automatic
  switch follows that and logs a WARNING with account id, kind, previous policy and counts.
