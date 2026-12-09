# flyerscan

Send **summary** to your ntfy request topic and get this week's live deals from your grocery stores on your phone, one notification per store (watchlist items first, then top deals).

Flyer data comes from Flipp's public flyer API (the one behind flipp.com). Independent shops with a Shopify or WooCommerce web store (such as Nosso Talho and Pavão) are read from their public product data: anything marked down counts as a sale, plus a WooCommerce shop's specials category if you name it. Add shops under `[[shops]]` in the config. Flipp doesn't document it, so it can change without notice. Python 3.11+ standard library only.

## Setup

1. Edit `config.example.toml` (postal code, stores, optional watchlist). Store names match by substring; `python3 flyerscan.py stores` lists the exact names Flipp has for your postal code.
2. On your phone, in the ntfy app, subscribe to your **deals topic** (`NTFY_TOPIC`). Pick hard-to-guess topic names on ntfy.sh, since anyone who knows a topic name can read or post to it.
3. Choose where it runs:

**GitHub Actions** (this repo): add repository secrets `NTFY_TOPIC`, `NTFY_REQUEST_TOPIC`, and optionally `NTFY_SERVER` (default https://ntfy.sh) and `NTFY_TOKEN`. The workflow checks every 5 minutes for a new "summary" message, so expect a reply within about 5 to 15 minutes. The Actions tab also has a "Run workflow" button for an immediate scan.

**Your own always-on Linux machine**: copy the folder to `~/flyerscan`, copy `config.example.toml` to `config.toml`, then install `flyerscan.service` (instructions inside). Replies arrive within seconds.

## Commands

    python3 flyerscan.py stores          # list flyer merchants for your postal code
    python3 flyerscan.py scan            # print the summary, sends nothing
    python3 flyerscan.py scan --send     # print and push to ntfy
    python3 flyerscan.py test-ntfy       # one test notification
    python3 flyerscan.py listen          # always-on: answer "summary" instantly
    python3 flyerscan.py poll            # one-shot check (used by GitHub Actions)

`NTFY_SERVER`, `NTFY_TOPIC`, `NTFY_REQUEST_TOPIC` and `NTFY_TOKEN` environment variables override the config file.

## Reliable 5-minute checks with cron-job.org

GitHub runs frequent schedules late or not at all on small repos, so a free outside timer starts the check instead.

1. **Token**: GitHub → Settings → Developer settings → Fine-grained tokens → Generate new token. Repository access: only this repo. Permissions: **Actions: Read and write**. Copy the token.
2. **Timer**: on cron-job.org, create a cronjob:
   - URL: `https://api.github.com/repos/KPG17091994/grocery-flyer-scanner/actions/workflows/flyerscan.yml/dispatches`
   - Schedule: every 5 minutes
   - Advanced → Request method: `POST`
   - Headers: `Authorization: Bearer <your token>`, `Accept: application/vnd.github+json`, `Content-Type: application/json`, `User-Agent: flyerscan-timer`
   - Request body: `{"ref":"main","inputs":{"mode":"poll"}}`
3. Run it once with "Test run". A **204** response means it worked, and a new "flyerscan" run appears in the Actions tab.
