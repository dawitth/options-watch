# options-watch

Hourly-ish "unusual options activity" leaderboards pushed to Telegram as two cards:
**top 10 by put volume** and **top 10 by call volume**.

Barchart's unusual-activity page is bot-blocked (403 and an empty 202 even from a real
headless Chrome), so this reads **CBOE delayed option quotes** instead — one request per
symbol returns every expiry with real volume, open interest, IV and last price. Free,
no signup, no API key.

## Cards per run

Two cards, and **one line per ticker** — a ticker never repeats inside a card:

1. **Unusual PUTs by ticker** — ranked by put volume. Each row shows the biggest put
   contract (strike + expiry), its volume, open interest, **Vol/OI**, **# times**
   (how many unusual put contracts that ticker fired today), average strike across
   those contracts, and total premium.
2. **Unusual CALLs by ticker** — the same, ranked by call volume.

"Unusual" = contract volume ≥ open interest (`min_vol_oi`), which is the standard
screen behind Barchart's table.

## What each row shows

| column | meaning |
|---|---|
| Symbol | underlying |
| Put vol / Call vol | contracts traded today, summed over every expiry (contracts below `min_volume` ignored) |
| P/C | put volume ÷ call volume |
| Avg premium | volume-weighted average contract price, in dollars |
| Nearest exp | earliest expiry that actually traded |
| Top strike | strike with the most volume on the ranked side |

## Universe

`config.json` `symbols` holds an explicit list of liquid, option-active names (mega caps,
ETFs and high-retail-flow tickers). If that list is empty, the tool falls back to the
Nasdaq screener's most-active stocks by share volume, cached per trading day.

## Schedule

Runs every 30 minutes. The script itself refuses to work outside **09:30–16:00 New York,
Mon–Fri** (`session` in config), so the cron line is deliberately wider and covers DST:

```
*/30 14-21 * * 1-5  cd /opt/options-watch && /usr/bin/python3 -u options_watch.py >> /var/log/options-watch.log 2>&1
```

## Run

```bash
python3 options_watch.py --dry-run            # fetch + print, no Telegram
python3 options_watch.py --force --top 5      # outside market hours, 5 rows
python3 options_watch.py --symbols 20         # smaller universe (faster, less bandwidth)
```

Telegram token: `./telegram.env`, else `~/.openclaw/secrets/telegram-options.env`,
There is **no fallback to the items bot** — the options stream uses its own bot
(`@St09_bot`) so classifieds and stock cards can never mix.

## Notes

- CBOE data is delayed ~15 minutes; this is a flow screen, not a trading signal.
- ~4 s per symbol, ~1 MB per symbol — 40 symbols ≈ 3 min and ~40 MB per run.
- Cards are rendered with `chrome-headless-shell` and sent as photos, with the same
  numbers repeated as text underneath so they're readable without opening the image.
