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
| Key limit reached | Your key's own daily limit on the member is used up | At that limit's reset |

**Awaiting check** means the hold time has passed and the member waits for its next usage check. A held member is
never selected, and **Test account** on it answers `member_on_hold`.

## Not available for members

Auth export, wake-up probes, reset credits, subscription info, limit warm-up and ChatGPT re-authentication answer
`409 unsupported_for_codex_lb_member`.

## Cautions

- Do not configure two instances of this fork as members of each other: requests could loop between them.
- If the other instance rotates your key, conversations that continue an earlier response there may restart with
  full context.
- The other instance closes idle WebSockets; Codex reconnects with full context and the member is not penalized.
