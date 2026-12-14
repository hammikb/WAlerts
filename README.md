# WAlerts

Zero-residential Walmart watchlist monitor. Tracks **price / availability / delist**
for a list of Walmart product IDs using Walmart's crawler-UA back door — no proxy,
no residential IP, no headless browser. Runs free on GitHub Actions (public repo =
unlimited minutes) on GitHub's datacenter egress, so your home IP is never touched.

## How it works

For each item, `walmart_dc_monitor.py` (stdlib-only Python, no dependencies):

1. `GET https://www.walmart.com/search?q=<id>` with the **bingbot** UA (bare
   `Mozilla/5.0` is the fallback) -> parses `__NEXT_DATA__` -> price + availability.
2. If search misses on both UAs, confirms on the PDP `GET /ip/<id>` with the
   **Googlebot** UA. An HTTP **404 = delisted**.
3. Diffs against a persisted state file and posts to a Discord webhook on any
   price / stock change. (Seller is recorded but never alerted on — marketplace
   sellers rotate between requests.)

Validated end-to-end from GitHub Actions / Azure datacenter egress: 30 min sustained
at 3.32 req/s with zero blocks. See `WALMART-ZERO-RESIDENTIAL.md` in the source repo.

## Schedule

- Hourly via GitHub Actions cron (`0 * * * *`), plus a manual **Run workflow**
  (`workflow_dispatch`).
- Want tighter? Add a free [cron-job.org](https://cron-job.org) job that hits the
  `workflow_dispatch` API every 5-15 min — still $0. GitHub's own cron is hourly-min.

## Secrets  (Settings -> Secrets and variables -> Actions)

| Secret | Required | Purpose |
| --- | --- | --- |
| `SUPABASE_URL` + `SUPABASE_KEY` | recommended | Supabase-backed watchlist (see below). Verified 2026-12-14: the **public anon/publishable key can read** `products` (RLS currently allows anon SELECT), so no private key is needed. If RLS is ever tightened to authenticated-only, swap this secret for the project's secret/service-role key. |
| `WALMART_ITEM_IDS` | fallback | Comma-separated Walmart item IDs (the number in a `/ip/<id>` URL). Seeded with placeholder test IDs — replace with your watchlist. |
| `DISCORD_WEBHOOK_URL` | no | Discord webhook; posts one message per price/stock change. Leave empty for no alerts. |
| `WATCHLIST_URL` + `INGEST_TOKEN` | no | Alternative source: a remote JSON watchlist fetched with a Bearer token. |

Secrets are encrypted — never exposed in this public repo or in run logs. (Actions
*variables* would be public; everything sensitive goes in *secrets*.)

## Watchlist sources

The item list is resolved in this order — first source that returns IDs wins, and
every run prints `watchlist_source` in its summary so the Actions log always shows
which source was used:

1. **Supabase** (`SUPABASE_URL` + `SUPABASE_KEY`): reads
   `GET /rest/v1/products?select=product_key&retailer=eq.walmart&active=eq.true`
   from the PokeAlert project. Manage the watchlist by adding/removing rows in the
   `products` table instead of touching GitHub settings.
2. **`WATCHLIST_URL`** (+ optional `INGEST_TOKEN` bearer): any JSON endpoint; IDs are
   harvested from `usItemId`/`itemId`/`productId` fields and `/ip/<id>` URLs.
3. **`WALMART_ITEM_IDS`**: the comma-separated secret.

Failure behavior: a Supabase error (rotated key, network) **or an empty result**
logs a warning on stderr and falls through to the next source. The empty case
matters: an RLS-blocked anon read returns `200 + []`, indistinguishable from an
intentionally empty table — it must never silently zero the watchlist while fallback
IDs exist. If no source yields IDs, the run exits non-zero (visible failure).

One-time setup:

```sh
gh secret set SUPABASE_URL --body 'https://jbnnouwhesexfllninwb.supabase.co' -R hammikb/WAlerts
gh secret set SUPABASE_KEY -R hammikb/WAlerts   # paste the secret/service-role key when prompted
```

## Update the watchlist

With Supabase configured: add/remove rows in the `products` table (`retailer=
'walmart'`, `active=true`) — the next hourly run picks them up, no GitHub changes.
Without it: Settings -> Secrets -> `WALMART_ITEM_IDS` -> **Update**, paste your IDs.
Either way, no code change, no re-push needed.

## Run manually

Actions tab -> **walmart-monitor** -> **Run workflow**, or:

```sh
gh workflow run walmart-monitor.yml -R hammikb/WAlerts
gh run list -R hammikb/WAlerts --workflow walmart-monitor.yml --limit 5
```

## Cost

**$0.** Public repo -> unlimited free GitHub Actions minutes. Roughly ~280 MB/month
of wire at hourly cadence for 100 items (~117 KB/item).

## Notes / limits

- **200 != success**: a challenge page can still return HTTP 200; the monitor detects
  it (the `blocked_only` counter is the canary).
- **State persistence** uses Actions cache; if a cache entry is evicted the next run
  re-baselines (misses one diff cycle, self-heals).
- This is a **fixed-watchlist** price/stock/delist monitor — not a drop-discovery or
  queue-join monitor.