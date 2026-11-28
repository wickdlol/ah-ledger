# AH Ledger

Public, no-login dashboard for WoW Forever US PvP Horde auction-house prices.

- Site: https://wickdlol.github.io/ah-ledger/
- Market: `forever.pvp.horde.us` via the AHledger tooltip API
- Refresh: GitHub Actions every 30 minutes (`*/30 * * * *`), plus manual `workflow_dispatch`

`scrape.py` pulls the watchlist (at most 100 item ids per call, under 30 requests per minute), appends new rows to `prices.csv` (skips a null minBuyout+median, and skips an unchanged `observedAt`), and rebuilds `site/index.html` + `site/data.json`. Prices are stored in copper. Times are Europe/Paris. Cooking uses masterchef 5/5 (expected yield 1.5). Every profit number is after the 5% auction-house cut. Gold/hour uses batches of 100 plus 2 minutes overhead. Arcanite is profit per 2-day cooldown, not a 100-craft rate.

The Actions workflow commits `prices.csv` and the site only when the pull appended new rows. The site is still deployed each run so the public page stays current. This repo does not use Cursor bot usage for the refresh or the dashboard.

## Alerts

When a 20%+ move fires (`settings.alert_move_pct`), the workflow POSTs `{"alerts":["..."]}` to the URL in the repository secret `AH_ALERT_WEBHOOK_URL`. If that secret is missing, the step is skipped. Pure herbs do not ping when `herb_alerts` is `reagent_herbs_only`; reagent herbs and other watchlist items still can.

If `AH_ALERT_WEBHOOK_KEY` is set, it is sent as the `X-Webhook-Key` request header. If it is not set, the POST still goes out (when the URL is present) with no auth header.

Do not commit those secrets. Add them under the repo's Settings → Secrets and variables → Actions if you want alerts delivered.
