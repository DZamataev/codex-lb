# Use another codex-lb as a pool member

Contracts: [upstream-pool-members](https://github.com/Soju06/codex-lb/tree/main/openspec/changes/add-codex-lb-upstream-members/specs/upstream-pool-members/spec.md)
(moves to `openspec/specs/upstream-pool-members` on archive),
[account-routing](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/account-routing).

A codex-lb upstream member is another codex-lb instance that this instance treats as one more account in its
pool. It is chosen next to your ChatGPT accounts and ranked by the same per-account **Routing policy**.

## Add a member

1. Open **Accounts** and press **Add codex-lb upstream**.
2. Enter a **Name**, the other instance's **Base URL** and an **API key** issued by that instance.
   - The base URL must be `https://`. A trailing `/backend-api`, `/backend-api/codex` or `/v1` is removed, so
     the URL you give Codex (`https://host/backend-api/codex`) works as is.
   - `localhost`, private or loopback IP addresses and this dashboard's own host are refused.
   - Enter an internationalized host name in its `xn--` (punycode) form; non-ASCII host names are refused.
3. Keep **Routing policy** on **Preserve** (the default) until you have watched the member serve traffic, then
   switch it to **Normal** or **Burn first** in the account's routing control.

The API key is stored encrypted and is never shown again. To rotate it, select the member and press
**Edit codex-lb upstream**; a new key clears any hold and the quota shown for the old key, which reappears
after the next usage check. The base URL cannot be edited: delete the member and add
it again to move it.

## What a member serves

Members serve Codex response traffic only: `/backend-api/codex/responses` over HTTP, SSE or WebSocket,
`/v1/responses`, the HTTP bridge and compaction, plus **Test account** on the member itself. Images, Chat
Completions, file uploads and requests that reference files, transcription, realtime and Codex control requests
always use ChatGPT accounts.

A member is chosen for a model only when that model is in the member's own model list.
Each worker fetches its own copy. The card warns when this worker has no list yet, the list is
empty, or its last successful fetch was more than an hour ago. The warning includes the last
failed check if available and appears alongside any hold. A failed refresh leaves an unexpired
list usable unless the member is held. Replacing the key starts with no list or error for the new key.
See the [member discovery contract](https://github.com/DZamataev/codex-lb/blob/develop/openspec/changes/fix-member-failover/specs/model-catalog-compat/spec.md).

## Quota and pool totals

The member card shows the quota the other instance reports for your key (5h and weekly windows; a window it does
not report reads `--`) and its capacity in credits. **Usage stale since …** means the last successful report is
older than 10 minutes; the member is then treated as having unknown capacity.

A member's quota is **not** added to the pool totals that clients see (`/backend-api/wham/usage`, `/v1/usage`,
Codex rate-limit frames, dashboard totals). Clients may therefore see the pool as exhausted while a member can
still serve.

## Holds instead of deactivation

A member is never deactivated. Instead it is put on a temporary **hold**, shown on its card:

| Hold | Cause | Ends |
|---|---|---|
| API key rejected | The member answered 401/403 | After 60 s the next usage check runs; a success clears it, a failure extends it to 120 s, 300 s, 600 s, then 1800 s |
| No capacity upstream | The member had no accounts available | After 60 s (never shortens a key-limit hold) |
| Key limit reached | A request or model list check reports a key-limit 429, or a usage check finds an exhausted key limit | At the latest applicable reset within 35 days, otherwise after 60 seconds; earlier if a recheck finds the limit raised (see below) |

The [usage check](https://github.com/DZamataev/codex-lb/blob/develop/openspec/changes/fix-member-failover/specs/usage-refresh-policy/spec.md) reads
limits that apply to the entire key. For example, a weekly spending limit can block the key while
the card still shows plenty of credits. Only credits count toward the displayed capacity.
Usage checks pause during capacity holds and during key-limit holds set by a request or a model
list check. A key-limit hold set by a usage check is
[rechecked every 30 minutes](https://github.com/DZamataev/codex-lb/blob/develop/openspec/changes/recheck-member-key-limit-holds/specs/usage-refresh-policy/spec.md)
(and once after a restart), so when the other instance raises your key's limit the member returns
within that time. The hold ends when all applicable limits report positive remaining values;
missing values leave it in place. To end any key-limit hold at once, press **Edit codex-lb upstream**
and save the same API key again. A 401 or 403 during model discovery also starts an API key
rejection hold. See the [member hold and card contract](https://github.com/DZamataev/codex-lb/blob/develop/openspec/changes/fix-member-failover/specs/upstream-pool-members/spec.md).

**Awaiting check** means the hold time has passed and the member waits for its next usage check. A held member is
never selected, and **Test account** on it answers `member_on_hold`.

## When a member refuses a request

If a member refuses a new conversation turn before sending any output, codex-lb resends that same
request once to another eligible account. This covers an API key limit, a rejected key (401/403),
no available accounts upstream, a model the member no longer serves, or a refused redirect. It also
covers a new hold that blocks the send before anything leaves codex-lb. The retry keeps the
request's identity. The API key reservation settles once, and any hold for the member is written only
after that. On forced HTTP, refusals use the existing per-request attempt limit.

Nothing is resent when the outcome is unclear: a connection that closes without events, a timeout,
an unknown error, or a refusal that already carries output. A member's overload or plain rate-limit
answer keeps the handling it gets on every account. Later turns and new sessions skip the member
while its hold is active.

A follow-up that names a member's earlier response (`previous_response_id`) is never moved to
another account, and neither is a turn pinned by a conversation, a file or a recent WebSocket
failure. A full resend of a held member's conversation without that reference goes to another
account. Each such decision is logged once as an `http_bridge_event` (`owner_retire_skipped` or
`owner_retired_on_request` with its reason). A member's HTTP bridge session is reused for the next
turn only while the member's model list still includes the model. See the
[routing contract](https://github.com/DZamataev/codex-lb/blob/develop/openspec/changes/fix-member-failover/specs/account-routing/spec.md).

## Auto-preserve on errors

Members start with **Auto-preserve on errors** switched on (ChatGPT accounts can opt in from the same
toggle in account detail). Once a minute codex-lb checks each such account that is not already on
**Preserve**: if, within the last 24 hours, it failed at least 20 attempts with its own faults
(auth rejections, overload, server errors, broken streams) and those faults are at least 10% of its
attempts, its routing policy is switched to **Preserve**. Rate limits, quota, member capacity,
continuity and policy errors are not faults, and cancelled requests are not attempts.

Account detail then shows **Auto-preserved …** with the counts, the most frequent error code and the
previous policy, and the list badge reads **Preserve · auto**. codex-lb never switches it back: pick a
routing policy yourself when the account is healthy again. Any manual routing-policy change (and
switching the toggle on) restarts the count, so only errors after that moment are considered. Contract:
[account-routing](https://github.com/Soju06/codex-lb/tree/main/openspec/changes/add-account-auto-preserve/specs/account-routing/spec.md).

## Not available for members

Auth export, wake-up probes, reset credits, subscription info, limit warm-up and ChatGPT re-authentication answer
`409 unsupported_for_codex_lb_member`.

## Cautions

- Do not configure two instances of this fork as members of each other: requests could loop between them.
- If the other instance rotates your key, conversations that continue an earlier response there may restart with
  full context.
- The other instance closes idle WebSockets; Codex reconnects with full context and the member is not penalized.
