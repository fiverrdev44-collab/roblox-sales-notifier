# Roblox sales notifier

Checks the configured groups and sends new sales to their Discord webhooks.
The scheduled/manual workflow runs only on `main`, shares a single concurrency
group, and explicitly checks out the latest `main` after waiting in the queue.

## Duplicate-sale fix

On November 11, 2026, run [43098351669](https://github.com/fiverrdev44-collab/roblox-sales-notifier/actions/runs/43098351669)
posted a Dustbowl sale and saved its token in commit `10846bc`.
Queued run [43098807095](https://github.com/fiverrdev44-collab/roblox-sales-notifier/actions/runs/43098807095)
then checked out its older event commit `e797dfc` and posted that same sale again.
Concurrency alone did not prevent the stale checkout. The explicit `ref: main`
fixes that cause.

## Delivery policy

- Each new sale is recorded and pushed to GitHub **before** contacting Discord.
  If saving or pushing fails, delivery stops. Checkpoints never force-push or
  rebase a stale claim. Existing tokens are preserved and no longer evicted.
- Discord requests use `wait=true`. Only definitive rejections (such as 429 or
  403) allow a later retry. Exhausted rate limits fail the run without marking
  the sale sent or marking any unattempted sales seen.
- A timeout, server error, or interrupted runner can leave an uncertain outcome.
  Its token stays reserved under `delivery_issues` in `scripts/last_seen.json`.
  Later runs warn and skip that token. This prioritizes avoiding duplicate posts:
  a crash between reservation and sending can mean a notification is missing.
  Discord delivery and Git storage are not one atomic transaction, so this is
  at-most-once attempts, not a guarantee of exactly-once delivery.
- Review an unconfirmed sale against Discord before changing its reservation.
  If the message exists, retain the token and clear only its issue entry. If it
  is confirmed absent, remove that token and issue entry to permit a retry while
  it remains in the fetched transactions. Do not clear or reset the whole ledger.
- Transaction identity uses Roblox's purchase token, transaction ID, or the
  legacy fallback fingerprint. Distinct purchase tokens for the same buyer,
  item, and amount are separate sales. If Roblox changes every identifying
  field, the notifier cannot prove that two records represent one purchase.

All production runners must share this workflow and ledger. Local runs only
write local state unless `PERSIST_STATE_TO_GIT=1` is enabled. The checker still
reads the most recent 100 transactions per group; full historical backfill is
outside this fix. The ledger keeps all tokens it has recorded, but cannot
recover older tokens already evicted by the previous 500-token limit.

## /Background Check recurring payouts

MasterSai receives a configured 40% and Gashphul 60% in Roblox. The notifier
does not change or initiate those payouts. Roblox's group-sale
`currency.amount` is the group-retained amount after recurring payouts, which
can legitimately be 0 or 1 Robux. See [Roblox staff's confirmation](https://devforum.roblox.com/t/revenue-shows-0-1-robux-per-sale-in-groups-sales/4616202/5).

Background Check messages show one Revenue field (combined creator earnings,
after Marketplace fees). Set the optional GitHub Actions secret
`ROBLOX_MASTER_COOKIE` to a valid session for **MasterSai**; keep the existing
`ROBLOX_COOKIE` unchanged. A Roblox authentication cookie grants full
account-level access: never post it in chat, commit it, or share it. Only use
this secret if you trust the repo/workflow maintainers. The checker uses this
session for read-only GET requests to the authenticated user's own history,
validates the live-confirmed immutable Roblox user ID 9531848678 (the
MasterSai display name is not its unique username), and filters payouts by Background Check's group
ID. No payout values, cookies, or payout records are written into this public
repo or logged to Actions. Only the combined revenue goes to the existing
Discord channel.

The checker correlates a group sale with a single personal payout by
purchase token when possible, or by a unique pending timestamp (within two
seconds, marked approximate) when a token is absent. Conflicting tokens,
ambiguous timestamp matches, and nonpending timestamp matches are rejected.
A payout is never reused within the recent sale window. When the 40/60
recurring split is still in effect, it inverts the two downward-rounded
integer shares using the retained group remainder. For example, MasterSai's
24 R$ plus zero retained implies a combined 60 R$ under this model.
If the remainder allows multiple totals, the message shows a range instead
of guessing. Marketplace regional prices and fees are already reflected in
the actual earned payout, so listing price is never used. Update
`master_share_percent` if the two-person split changes.

New sales may be held briefly (up to ten minutes) to allow payout records to
appear, except during a high-volume backlog. If no usable match or credential
is available the notification still posts with Pending verification. The
checker does not resend or update already posted messages, and the existing
100-sale fetch window and delivery ledger remain in place. A payout API
failure does not stop notifications for the other groups.

## Tests

```sh
python -m pip install requests
python -m unittest discover -s tests -v
```

Tests mock all Discord requests. Git integration tests use temporary local bare
repositories to verify remote reservations, stale runners, and push failures.
