#!/usr/bin/env python3
"""
Options flow watcher — "unusual activity" leaderboards from free data.

Barchart's unusual-activity page is bot-blocked (403/empty for servers and for a
real headless browser), so this reads CBOE's delayed option quotes instead:
one request per symbol returns EVERY expiry with real volume, open interest, IV
and last price. No signup, no key, no cost.

Universe: the most active stocks by share volume (Nasdaq screener, cached daily),
truncated to `symbols_top_n`.

Every run it builds two cards:
  1. PUTS  — top 10 by total put volume
  2. CALLS — top 10 by total call volume
Each row: symbol, put volume, call volume, put/call ratio, volume-weighted average
premium, and the nearest expiry that actually traded.

Runs every 30 minutes between 09:30 and 16:00 New York time, Mon-Fri (the scheduler
can fire more often; the script itself refuses outside the session).

    python3 options_watch.py --dry-run
    python3 options_watch.py --force --top 5
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

HERE = Path(__file__).resolve().parent
ET = ZoneInfo("America/New_York")
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept": "application/json", "Accept-Language": "en-US,en;q=0.9"}
CBOE = "https://cdn.cboe.com/api/global/delayed_quotes/options/{symbol}.json"
SCREENER = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=50&offset=0&download=true"


# --------------------------------------------------------------------------- config
def load_cfg(path: Path) -> dict:
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("symbols_top_n", 40)
    cfg.setdefault("top", 10)
    cfg.setdefault("card_width", 1200)
    cfg.setdefault("chrome_bin", "/opt/cl-watch/chrome-headless-shell")
    cfg.setdefault("telegram_chat_id", "")
    cfg.setdefault("out", str(HERE / "out"))
    cfg.setdefault("symbols_file", str(HERE / "state" / "symbols.json"))
    cfg.setdefault("min_volume", 100)          # ignore dust rows
    cfg.setdefault("min_vol_oi", 1.0)          # Barchart-style "unusual": volume >= open interest
    cfg.setdefault("contracts", 15)            # rows on the contract card
    cfg.setdefault("session", {"open": "09:30", "close": "16:00"})
    return cfg


def apify_free_fetch(url: str, tries: int = 3, timeout: int = 30) -> dict | list | None:
    for attempt in range(1, tries + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code == 200 and r.content:
                return r.json()
            if r.status_code in (429, 500, 502, 503):
                time.sleep(2 * attempt)
                continue
            return None
        except (requests.RequestException, ValueError):
            if attempt == tries:
                return None
            time.sleep(2 * attempt)
    return None


# --------------------------------------------------------------------------- session
def in_session(cfg: dict) -> tuple[bool, str]:
    now = datetime.now(ET)
    if now.weekday() >= 5:
        return False, f"{now:%a %H:%M} ET weekend"
    oh, om = (int(x) for x in cfg["session"]["open"].split(":"))
    ch, cm = (int(x) for x in cfg["session"]["close"].split(":"))
    start = now.replace(hour=oh, minute=om, second=0, microsecond=0)
    end = now.replace(hour=ch, minute=cm, second=0, microsecond=0)
    return start <= now <= end, f"{now:%a %H:%M} ET"


# --------------------------------------------------------------------------- symbols
LIQUID = [
    "SPY","QQQ","IWM","DIA","AAPL","MSFT","NVDA","AMZN","GOOGL","META","TSLA","AMD","AVGO","NFLX",
    "CRM","ORCL","ADBE","INTC","MU","QCOM","TXN","MRVL","SMCI","PLTR","COIN","MSTR","HOOD","SOFI",
    "SNOW","SHOP","PYPL","BAC","JPM","C","WFC","GS","MS","XLF","SCHW","F","GM","RIVN","LCID","NIO",
    "PFE","MRNA","LLY","UNH","XOM","CVX","OXY","CAT","DE","BA","GE","DIS","T","VZ","TMUS","UBER",
    "LYFT","ABNB","DKNG","RBLX","SNAP","PINS","CRWD","PANW","NET","DDOG","ZS","MDB","ARM","TSM",
    "ASML","BABA","JD","PDD","MELI","AI","IONQ","RKLB","ASTS","WULF","MARA","RIOT","CLSK","HUT",
]


def symbol_universe(cfg: dict) -> list[str]:
    """Explicit liquid list if configured, else most-active shares by volume (cached daily)."""
    if cfg.get("symbols"):
        return [s for s in cfg["symbols"]][: cfg["symbols_top_n"]]
    cache = Path(cfg["symbols_file"])
    today = datetime.now(ET).strftime("%Y-%m-%d")
    if cache.exists():
        try:
            saved = json.loads(cache.read_text())
            if saved.get("date") == today and saved.get("symbols"):
                return saved["symbols"][: cfg["symbols_top_n"]]
        except ValueError:
            pass
    data = apify_free_fetch(SCREENER)
    rows = (((data or {}).get("data") or {}).get("rows") or [])
    def vol(row):
        try:
            return float(str(row.get("volume") or 0).replace(",", "") or 0)
        except ValueError:
            return 0.0
    rows = [r for r in rows if r.get("symbol") and vol(r) > 0]
    rows.sort(key=vol, reverse=True)
    symbols = []
    for r in rows:
        sym = r["symbol"]
        if any(ch in sym for ch in ".-^"):     # warrants / classes / indices
            continue
        symbols.append(sym)
        if len(symbols) >= cfg["symbols_top_n"]:
            break
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"date": today, "symbols": symbols}))
    return symbols


# --------------------------------------------------------------------------- cboe
@dataclass
class Stats:
    symbol: str
    put_volume: int = 0
    call_volume: int = 0
    put_oi: int = 0
    call_oi: int = 0
    put_premium: float = 0.0     # volume * price * 100, summed
    call_premium: float = 0.0
    put_strikes: dict = field(default_factory=dict)
    call_strikes: dict = field(default_factory=dict)
    expiries: set = field(default_factory=set)
    contracts: list = field(default_factory=list)

    @property
    def pc_ratio(self) -> float:
        return (self.put_volume / self.call_volume) if self.call_volume else float("inf") if self.put_volume else 0.0

    def avg_put_premium(self) -> float:
        return self.put_premium / self.put_volume / 100 if self.put_volume else 0.0

    def avg_call_premium(self) -> float:
        return self.call_premium / self.call_volume / 100 if self.call_volume else 0.0

    def nearest_expiry(self) -> str:
        return min(self.expiries).strftime("%b %d") if self.expiries else "—"

    def top_strike(self, side: str) -> str:
        d = self.put_strikes if side == "put" else self.call_strikes
        if not d:
            return "—"
        strike = max(d.items(), key=lambda kv: kv[1])[0]
        return f"{strike:g}"


def parse_option_symbol(sym: str) -> tuple[datetime, str, float] | None:
    """AAPL261118C00270000 -> (2026-11-18, 'C', 270.0)"""
    import re
    m = re.match(r"^([A-Z]+)(\d{6})([CP])(\d{8})$", sym)
    if not m:
        return None
    _, ymd, side, strike = m.groups()
    try:
        expiry = datetime.strptime(ymd, "%y%m%d")
        return expiry, side, int(strike) / 1000.0
    except ValueError:
        return None


def fetch_symbol(symbol: str, cfg: dict) -> Stats | None:
    data = apify_free_fetch(CBOE.format(symbol=symbol), tries=2, timeout=45)
    if not data:
        return None
    options = ((data.get("data") or {}).get("options") or [])
    if not options:
        return None
    st = Stats(symbol=symbol)
    for o in options:
        parsed = parse_option_symbol(o.get("option", ""))
        if not parsed:
            continue
        expiry, side, strike = parsed
        volume = float(o.get("volume") or 0)
        oi = float(o.get("open_interest") or 0)
        last = float(o.get("last_trade_price") or 0) or ((float(o.get("bid") or 0) + float(o.get("ask") or 0)) / 2)
        if volume >= cfg["min_volume"] and last:
            ratio = (volume / oi) if oi else float("inf")
            if ratio >= cfg["min_vol_oi"]:
                st.contracts.append({
                    "symbol": symbol,
                    "side": "Put" if side == "P" else "Call",
                    "expiry": expiry,
                    "strike": strike,
                    "volume": int(volume),
                    "oi": int(oi),
                    "ratio": ratio,
                    "last": last,
                    "premium": volume * last * 100,
                    "iv": float(o.get("iv") or 0),
                    "delta": float(o.get("delta") or 0),
                })
        if side == "P":
            st.put_oi += int(oi)
            if volume < cfg["min_volume"]:
                continue
            st.put_volume += int(volume)
            st.put_premium += volume * last * 100
            st.put_strikes[strike] = st.put_strikes.get(strike, 0) + volume
            st.expiries.add(expiry)
        else:
            st.call_oi += int(oi)
            if volume < cfg["min_volume"]:
                continue
            st.call_volume += int(volume)
            st.call_premium += volume * last * 100
            st.call_strikes[strike] = st.call_strikes.get(strike, 0) + volume
            st.expiries.add(expiry)
    return st if (st.put_volume or st.call_volume) else None


# --------------------------------------------------------------------------- card
CARD_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#0f1620;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#e7eef7}
.wrap{padding:22px 26px 24px}
.head{display:flex;justify-content:space-between;align-items:flex-end;border-bottom:2px solid #22303f;padding-bottom:12px;margin-bottom:14px}
.title{font-size:30px;font-weight:800;letter-spacing:-.4px}
.sub{font-size:14px;color:#8ba0b6;margin-top:5px}
.stamp{font-size:13px;color:#6d8299;text-align:right;line-height:1.5}
table{width:100%;border-collapse:collapse}
th{font-size:11px;text-transform:uppercase;letter-spacing:.6px;color:#6d8299;text-align:right;padding:6px 8px;border-bottom:1px solid #22303f}
th.l,td.l{text-align:left}
td{font-size:16px;padding:9px 8px;border-bottom:1px solid #1c2836;text-align:right;font-variant-numeric:tabular-nums}
td.sym{font-size:18px;font-weight:800;letter-spacing:.3px}
td.put{color:#f87171;font-weight:700}
td.call{color:#4ade80;font-weight:700}
.rank{color:#5f7387;font-weight:700;width:26px}
.pcr{color:#93c5fd}
.foot{margin-top:12px;font-size:12px;color:#5f7387}
"""


def money(x: float) -> str:
    return f"${x:,.0f}" if x >= 1000 else f"${x:,.2f}"


def build_card(rows: list[Stats], side: str, cfg_filename: str, stamp: str) -> str:
    is_put = side == "put"
    title = "Unusual PUT activity" if is_put else "Unusual CALL activity"
    head_side = "Put vol" if is_put else "Call vol"
    other_side = "Call vol" if is_put else "Put vol"
    body = []
    for i, st in enumerate(rows, 1):
        pv, cv = st.put_volume, st.call_volume
        avg = st.avg_put_premium() if is_put else st.avg_call_premium()
        pcr = "∞" if st.pc_ratio == float("inf") else f"{st.pc_ratio:.2f}"
        body.append(
            f'<tr><td class="rank l">{i}</td>'
            f'<td class="sym l">{st.symbol}</td>'
            f'<td class="{"put" if is_put else "call"}">{pv:,}</td>'
            f'<td class="{"call" if is_put else "put"}">{cv:,}</td>'
            f'<td class="pcr">{pcr}</td>'
            f'<td>{money(avg)}</td>'
            f'<td>{st.nearest_expiry()}</td>'
            f'<td>{st.top_strike(side)}</td></tr>'
        )
    if not body:
        body.append('<tr><td colspan="8" style="text-align:center;color:#8ba0b6;padding:30px">No qualifying flow this run</td></tr>')
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>{CARD_CSS}</style></head>
<body><div class="wrap">
<div class="head"><div>
  <div class="title">{title}</div>
  <div class="sub">top {len(rows)} by {head_side} · equity options · all expiries</div>
</div><div class="stamp">{stamp}</div></div>
<table><thead><tr>
  <th class="l">#</th><th class="l">Symbol</th><th>{head_side}</th><th>{other_side}</th>
  <th>P/C</th><th>Avg premium</th><th>Nearest exp</th><th>Top strike</th>
</tr></thead><tbody>{''.join(body)}</tbody></table>
<div class="foot">{cfg_filename} · CBOE delayed quotes · volume-weighted premium</div>
</div></body></html>"""


def build_contract_card(rows: list[dict], stamp: str) -> str:
    body = []
    for i, ct in enumerate(rows, 1):
        ratio = "∞" if ct["ratio"] == float("inf") else f"{ct['ratio']:.1f}"
        side_cls = "put" if ct["side"] == "Put" else "call"
        body.append(
            f'<tr><td class="rank l">{i}</td>'
            f'<td class="sym l">{ct["symbol"]}</td>'
            f'<td class="{side_cls}">{ct["side"]}</td>'
            f'<td>{ct["expiry"]:%b %d}</td>'
            f'<td>{ct["strike"]:g}</td>'
            f'<td class="{side_cls}">{ct["volume"]:,}</td>'
            f'<td>{ct["oi"]:,}</td>'
            f'<td class="pcr">{ratio}</td>'
            f'<td>${ct["last"]:,.2f}</td>'
            f'<td>{money(ct["premium"])}</td></tr>'
        )
    if not body:
        body.append('<tr><td colspan="10" style="text-align:center;color:#8ba0b6;padding:30px">No unusual contracts this run</td></tr>')
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>{CARD_CSS}</style></head>
<body><div class="wrap">
<div class="head"><div>
  <div class="title">Unusual option contracts</div>
  <div class="sub">top {len(rows)} · volume ≥ open interest · ranked by volume</div>
</div><div class="stamp">{stamp}</div></div>
<table><thead><tr>
  <th class="l">#</th><th class="l">Symbol</th><th>Type</th><th>Exp</th><th>Strike</th>
  <th>Volume</th><th>Open int</th><th>Vol/OI</th><th>Last</th><th>Premium</th>
</tr></thead><tbody>{''.join(body)}</tbody></table>
<div class="foot">CBOE delayed quotes · premium = last × volume × 100 · vol/OI = volume ÷ open interest</div>
</div></body></html>"""


def card_height(n_rows: int) -> int:
    return 150 + max(n_rows, 1) * 40 + 40


def screenshot(chrome_bin: str, html_path: Path, png_path: Path, width: int, height: int) -> bool:
    import subprocess
    cmd = [
        chrome_bin, "--headless", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
        "--force-device-scale-factor=2", f"--window-size={width},{height}",
        f"--screenshot={png_path}", f"file://{html_path}",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"  ! screenshot failed: {exc}", file=sys.stderr)
        return False
    if not png_path.exists() or png_path.stat().st_size == 0:
        print(f"  ! screenshot empty: {res.stderr.decode()[:200]}", file=sys.stderr)
        return False
    return True


# --------------------------------------------------------------------------- telegram
def tg(token: str, method: str, **kw):
    return requests.post(f"https://api.telegram.org/bot{token}/{method}", timeout=60, **kw)


def send_photo(token: str, chat_id: str, photo: Path, caption: str) -> bool:
    with photo.open("rb") as fh:
        r = tg(token, "sendPhoto", data={"chat_id": chat_id, "caption": caption[:1024]}, files={"photo": fh})
    if r.status_code != 200:
        print(f"  ! sendPhoto {r.status_code}: {r.text[:200]}", file=sys.stderr)
        return False
    return True


def send_text(token: str, chat_id: str, text: str) -> bool:
    r = tg(token, "sendMessage", data={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": "true"})
    return r.status_code == 200


def load_token(*files) -> str:
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        return os.environ["TELEGRAM_BOT_TOKEN"]
    for f in files:
        p = Path(os.path.expanduser(str(f)))
        if p.exists():
            for line in p.read_text().splitlines():
                if line.startswith("TELEGRAM_BOT_TOKEN="):
                    return line.split("=", 1)[1].strip()
    return ""


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="run outside market hours")
    ap.add_argument("--top", type=int, default=None)
    ap.add_argument("--symbols", type=int, default=None)
    ap.add_argument("--keep-html", action="store_true")
    args = ap.parse_args()

    cfg = load_cfg(Path(args.config))
    if args.top:
        cfg["top"] = args.top
    if args.symbols:
        cfg["symbols_top_n"] = args.symbols

    ok, clock = in_session(cfg)
    if not ok and not args.force:
        print(f"outside session ({clock}) — nothing to do")
        return 0
    print(f"session: {clock}")

    symbols = symbol_universe(cfg)
    print(f"universe: {len(symbols)} symbols ({', '.join(symbols[:8])}…)")

    stats: list[Stats] = []
    for i, sym in enumerate(symbols, 1):
        st = fetch_symbol(sym, cfg)
        if st:
            stats.append(st)
        if i % 10 == 0:
            print(f"  {i}/{len(symbols)} fetched ({len(stats)} with flow)")
        time.sleep(0.15)

    if not stats:
        print("no option data returned — aborting", file=sys.stderr)
        return 1
    print(f"collected {len(stats)} symbols with option flow")

    put_rows = sorted(stats, key=lambda s: s.put_volume, reverse=True)[: cfg["top"]]
    call_rows = sorted(stats, key=lambda s: s.call_volume, reverse=True)[: cfg["top"]]
    stamp = datetime.now(ET).strftime("%a %b %d · %H:%M ET")

    out = Path(cfg["out"])
    out.mkdir(parents=True, exist_ok=True)
    token = load_token(HERE / "telegram.env", "~/.openclaw/secrets/telegram-options.env",
                       "~/.openclaw/secrets/telegram-items.env")
    chat_id = cfg["telegram_chat_id"]

    all_contracts = [ct for st in stats for ct in st.contracts]
    all_contracts.sort(key=lambda ct: (ct["volume"], ct["premium"]), reverse=True)
    contract_rows = all_contracts[: cfg["contracts"]]

    results = []
    # contract card first: closest to Barchart's own unusual-activity table
    html_path = out / "options-contracts.html"
    png_path = out / "options-contracts.png"
    html_path.write_text(build_contract_card(contract_rows, stamp), encoding="utf-8")
    shot = screenshot(cfg["chrome_bin"], html_path, png_path, cfg["card_width"], card_height(len(contract_rows)))
    if not args.keep_html:
        html_path.unlink(missing_ok=True)
    caption = f"UNUSUAL CONTRACTS · top {len(contract_rows)} · vol ≥ OI · {clock}"
    print("CONTRACTS: " + ", ".join(f"{c['symbol']}{c['side'][0]}{c['strike']:g}({c['volume']:,})" for c in contract_rows[:6]))
    if not args.dry_run and token and chat_id:
        sent = send_photo(token, chat_id, png_path, caption) if shot else False
        lines = [caption]
        for i, ct in enumerate(contract_rows, 1):
            ratio = "inf" if ct["ratio"] == float("inf") else f"{ct['ratio']:.1f}"
            lines.append(
                f"{i}. {ct['symbol']} {ct['side']} {ct['expiry']:%b %d} {ct['strike']:g} — "
                f"vol {ct['volume']:,} · OI {ct['oi']:,} · {ratio}x · last ${ct['last']:.2f} · prem {money(ct['premium'])}"
            )
        results.append(send_text(token, chat_id, "\n".join(lines)) and sent)

    for side, rows in (("put", put_rows), ("call", call_rows)):
        html_path = out / f"options-{side}.html"
        png_path = out / f"options-{side}.png"
        html_path.write_text(build_card(rows, side, "options watch", stamp), encoding="utf-8")
        shot = screenshot(cfg["chrome_bin"], html_path, png_path, cfg["card_width"], card_height(len(rows)))
        if not args.keep_html:
            html_path.unlink(missing_ok=True)
        caption = ("PUTS" if side == "put" else "CALLS") + f" · top {len(rows)} · {clock}"
        print(f"{side.upper()}: " + ", ".join(f"{r.symbol}({r.put_volume if side=='put' else r.call_volume:,})" for r in rows[:6]))
        if args.dry_run or not token or not chat_id:
            continue
        sent = send_photo(token, chat_id, png_path, caption) if shot else False
        lines = [caption]
        for i, st in enumerate(rows, 1):
            pcr = "∞" if st.pc_ratio == float("inf") else f"{st.pc_ratio:.2f}"
            avg = st.avg_put_premium() if side == "put" else st.avg_call_premium()
            lines.append(
                f"{i}. {st.symbol} — put {st.put_volume:,} · call {st.call_volume:,} · P/C {pcr} "
                f"· avg {money(avg)} · exp {st.nearest_expiry()}"
            )
        results.append(send_text(token, chat_id, "\n".join(lines)) and sent)
    if results:
        print("telegram:", "sent" if all(results) else "partial/failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
