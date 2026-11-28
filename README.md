# AH Ledger

Public, no-login dashboard for WoW Forever US PvP Horde auction-house prices.

- Site: https://wickdlol.github.io/ah-ledger/
- Market: `forever.pvp.horde.us` via the AHledger tooltip API
- Refresh: GitHub Actions every 30 minutes (`7,37 * * * *`), plus manual `workflow_dispatch`

`scrape.py` pulls the watchlist (at most 100 item ids per call, under 30 requests per minute), appends new rows to `prices.csv` (skips a null minBuyout+median, and skips an unchanged `observedAt`), and rebuilds `docs/index.html` + `docs/data.json` (charts capped to a rolling 14-day window, compact JSON; `prices.csv` keeps the full history). Prices are stored in copper. Times are Europe/Paris. Cooking uses masterchef 5/5 (expected yield 1.5). Every profit number is after the 5% auction-house cut. Gold/hour uses batches of 100 plus 2 minutes overhead. Arcanite is profit per 2-day cooldown, not a 100-craft rate.

The Actions workflow commits `prices.csv` only when the pull appended new rows, and deploys `docs/` to GitHub Pages whenever new rows were appended or on manual `workflow_dispatch`. This repo does not use Cursor bot usage for the refresh or the dashboard.

## Alerts

When a 20%+ move vs the prior-only 24h median fires (`settings.alert_move_pct`), the workflow POSTs `{"alerts":["..."]}` to the URL in the repository secret `AH_ALERT_WEBHOOK_URL`. If that secret is missing, the step is skipped. Pure herbs do not ping when `herb_alerts` is `reagent_herbs_only`; reagent herbs and other watchlist items still can.

If `AH_ALERT_WEBHOOK_KEY` is set, it is sent as the `X-Webhook-Key` request header. If it is not set, the POST still goes out (when the URL is present) with no auth header.

Do not commit those secrets. Add them under the repo's Settings → Secrets and variables → Actions if you want alerts delivered.

## GitHub Actions workflow

The refresh workflow lives at `.github/workflows/refresh.yml`. Make sure GitHub Pages is set to "GitHub Actions" (rather than publishing from the `docs/` folder on `main`). The workflow has `contents: write`, `pages: write`, and `id-token: write`, runs on `7,37 * * * *` and `workflow_dispatch` with a 10-minute timeout, commits `prices.csv` only when new price rows were appended, deploys `docs/` to GitHub Pages when new data is appended (or on manual dispatch), and POSTs alerts if any fired.
