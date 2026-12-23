"""Paper-only intraday bot for Nifty 100. No broker login, no orders."""
import io, os, sys, datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo
import pandas as pd, requests, yfinance as yf

VERSION = "v1"
CAPITAL, RISK, DAY_LOSS = 100000, 500, 1500
MAX_TRADES, MAX_PICKS = 3, 5
MAX_POSITION = CAPITAL // MAX_TRADES
MIN_VALUE = 100e7          # average daily traded value: Rs 100 crore
MIN_VOL, MIN_RANGE = 1.2, 1.0
BROKERAGE, TAX, SLIP = 20, 0.0004, 0.0005   # estimates, per order / per side
LISTS = ["https://niftyindices.com/IndexConstituent/ind_nifty100list.csv",
         "https://nsearchives.nseindia.com/content/indices/ind_nifty100list.csv"]

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).parent
LOGS = ROOT / "logs"


def now():
    return dt.datetime.now(IST)


def log(day, text):
    line = f"{now():%Y-%m-%d %H:%M:%S} IST [{VERSION}] {text}"
    print(line)
    (LOGS / day).mkdir(parents=True, exist_ok=True)
    with open(LOGS / day / "actions.log", "a") as f:
        f.write(line + "\n")


def telegram(text):
    r = requests.post(
        f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage",
        data={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text[:4000]}, timeout=30)
    if not r.ok:   # do not print the URL, it holds the token
        raise RuntimeError(f"Telegram send failed: {r.status_code}")


def symbols(day):
    cache = ROOT / "nifty100.csv"
    for url in LISTS:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            r.raise_for_status()
            table = pd.read_csv(io.StringIO(r.text))
            if len(table) >= 95 and "Symbol" in table:
                table.to_csv(cache, index=False)
                log(day, f"Nifty 100 list downloaded: {len(table)} shares")
                return list(table.Symbol)
        except Exception as e:
            log(day, f"List download failed ({type(e).__name__}) from {url}")
    if cache.exists():
        log(day, "WARNING: using saved Nifty 100 list")
        return list(pd.read_csv(cache).Symbol)
    raise RuntimeError("Could not get the Nifty 100 list")


def screen(df):
    """One share's numbers from completed days only."""
    value = (df.Close * df.Volume).iloc[-20:].mean()
    prev = df.Close.shift()
    true_range = pd.concat([df.High - df.Low, (df.High - prev).abs(),
                            (df.Low - prev).abs()], axis=1).max(axis=1)
    row = {
        "data_date": str(df.index[-1].date()),
        "close": round(df.Close.iloc[-1], 2),
        "value_cr": round(value / 1e7),
        "above_50avg": bool(df.Close.iloc[-1] > df.Close.iloc[-50:].mean()),
        "vol_ratio": round(df.Volume.iloc[-1] / df.Volume.iloc[-21:-1].mean(), 2),
        "range_ratio": round(true_range.iloc[-1] / true_range.iloc[-15:-1].mean(), 2),
    }
    fails = []
    if value < MIN_VALUE: fails.append("low traded value")
    if not row["above_50avg"]: fails.append("below 50-day average")
    if not row["vol_ratio"] >= MIN_VOL: fails.append("volume not high")
    if not row["range_ratio"] >= MIN_RANGE: fails.append("movement not high")
    row["score"] = round(row["vol_ratio"] * row["range_ratio"], 2)
    row["reason"] = "; ".join(fails) or "passed all checks"
    row["eligible"] = not fails
    return row


def morning(day):
    path = LOGS / day / "watchlist.csv"
    if path.exists():
        log(day, "Watchlist already saved, not changed")
        return
    names = symbols(day)
    data = yf.download([s + ".NS" for s in names], period="1y", interval="1d",
                       group_by="ticker", auto_adjust=True, progress=False)
    rows = []
    for s in names:
        try:
            df = data[s + ".NS"].dropna()
            df = df[df.index.strftime("%Y-%m-%d") < day]
            if len(df) < 60:
                raise ValueError("not enough history")
            rows.append({"symbol": s, **screen(df)})
        except Exception as e:
            rows.append({"symbol": s, "eligible": False, "reason": f"data error: {e}"})
    table = pd.DataFrame(rows)
    good = table.dropna(subset=["data_date"]) if "data_date" in table else table.iloc[0:0]
    if len(good) < 0.9 * len(names):
        raise RuntimeError(f"Price data for only {len(good)} of {len(names)} shares")
    latest = good.data_date.max()
    stale = table.data_date != latest
    table.loc[stale, "eligible"] = False
    table.loc[stale & table.data_date.notna(), "reason"] = "old data"
    picks = table[table.eligible.astype(bool)].sort_values("score", ascending=False).head(MAX_PICKS)
    table["picked"] = table.symbol.isin(picks.symbol)
    table["saved_at"] = f"{now():%Y-%m-%d %H:%M:%S}"
    table["version"] = VERSION
    path.parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(path, index=False)
    late = "" if f"{now():%H:%M}" < "09:15" else "\nNOTE: saved after market open"
    lines = [f"{r.symbol}: close {r.close}, volume x{r.vol_ratio}, range x{r.range_ratio}"
             for r in picks.itertuples()] or ["No share passed. No trade today."]
    log(day, f"Watchlist saved: {list(picks.symbol)} (prices up to {latest})")
    telegram(f"PAPER watchlist {day}\nPrices up to {latest}\n" + "\n".join(lines) + late)


def simulate(symbol, bars):
    """Find the first breakout and follow it to its exit. Returns one record."""
    times = bars.index.strftime("%H:%M")
    first = bars[times < "09:30"]
    if len(first) < 3:
        return {"symbol": symbol, "status": "skipped", "note": "opening candles missing"}
    high, low = first.High.max(), first.Low.min()
    base = {"symbol": symbol, "range_high": round(high, 2), "range_low": round(low, 2)}
    for i in range(3, len(bars) - 1):
        if times[i + 1] > "14:30":
            break
        if bars.Close.iloc[i] > high:
            break
    else:
        return {**base, "status": "no entry", "note": "no breakout"}
    if not (bars.Close.iloc[i] > high and times[i + 1] <= "14:30"):
        return {**base, "status": "no entry", "note": "no breakout before 14:30"}
    j = i + 1
    entry = bars.Open.iloc[j] * (1 + SLIP)
    if entry <= low:
        return {**base, "status": "skipped", "note": "price opened below stop"}
    target = entry + 2 * (entry - low)
    qty = int(min(RISK // (entry - low), MAX_POSITION // entry))
    if qty < 1:
        return {**base, "status": "skipped", "note": "one share is over the risk or size limit"}
    for k in range(j, len(bars)):
        bar = bars.iloc[k]
        if bar.Low <= low:                    # stop is checked first, to be strict
            price, why = min(bar.Open, low), "stop"
        elif bar.High >= target:
            price, why = max(bar.Open, target), "target"
        elif times[k] >= "15:10":
            price, why = bar.Close, "time exit"
        else:
            continue
        price *= 1 - SLIP
        costs = 2 * BROKERAGE + TAX * qty * (entry + price)
        return {**base, "status": "traded", "note": why, "qty": qty,
                "entry_time": times[j], "entry": round(entry, 2), "stop": round(low, 2),
                "target": round(target, 2), "exit_time": times[k], "exit": round(price, 2),
                "costs": round(costs, 2), "net": round(qty * (price - entry) - costs, 2)}
    raise RuntimeError(f"{symbol}: candles end before the exit time")


def apply_limits(records):
    """Take trades in time order and apply the daily limits."""
    taken = []
    for r in sorted((r for r in records if r["status"] == "traded"),
                    key=lambda r: r["entry_time"]):
        lost = -sum(t["net"] for t in taken if t["exit_time"] < r["entry_time"])
        if len(taken) >= MAX_TRADES:
            r.update(status="skipped", note="3 trades already taken")
        elif lost >= DAY_LOSS:
            r.update(status="skipped", note="daily loss limit reached")
        else:
            taken.append(r)
            continue
        r.pop("net")
    return taken


def evening(day):
    folder = LOGS / day
    if (folder / "trades.csv").exists():
        log(day, "Result already saved, not changed")
        return
    if f"{now():%H:%M}" < "15:45":
        log(day, "Too early: run the evening step after 15:45 IST")
        return
    index = yf.Ticker("^NSEI").history(period="5d", interval="5m")
    if not (index.index.strftime("%Y-%m-%d") == day).any():
        log(day, "No index candles today: market closed or data missing")
        telegram(f"{day}: no market data. Holiday, or the data source failed.")
        return
    if not (folder / "watchlist.csv").exists():
        raise RuntimeError("No morning watchlist for today, so no paper trades")
    watch = pd.read_csv(folder / "watchlist.csv")
    records = []
    for s in watch[watch.picked].symbol:
        bars = yf.Ticker(s + ".NS").history(period="5d", interval="5m").dropna(
            subset=["Open", "High", "Low", "Close"])
        bars = bars[bars.index.strftime("%Y-%m-%d") == day]
        records.append(simulate(s, bars))
    taken = apply_limits(records)
    for r in records:
        log(day, f"{r['symbol']}: {r['status']} - {r['note']}")
    columns = ["symbol", "status", "note", "range_high", "range_low", "qty", "entry_time",
               "entry", "stop", "target", "exit_time", "exit", "costs", "net"]
    pd.DataFrame(records, columns=columns).to_csv(folder / "trades.csv", index=False)
    net = round(sum(t["net"] for t in taken), 2)
    results = LOGS / "results.csv"
    old = pd.read_csv(results) if results.exists() else pd.DataFrame()
    row = pd.DataFrame([{"date": day, "version": VERSION, "trades": len(taken),
                         "wins": sum(t["net"] > 0 for t in taken), "net_rs": net}])
    allrows = pd.concat([old, row], ignore_index=True)
    allrows.to_csv(results, index=False)
    lines = [f"{r['symbol']}: {r['note']}" + (f", Rs {r['net']}" if "net" in r else "")
             for r in records] or ["No picks today."]
    text = (f"PAPER result {day}\n" + "\n".join(lines) +
            f"\nToday: Rs {net}\nTotal: Rs {round(allrows.net_rs.sum(), 2)}"
            f"\nMarket days logged: {len(allrows)} of 15")
    if len(allrows) >= 15:
        text += "\nReview is due."
    telegram(text)


if __name__ == "__main__":
    mode, today = sys.argv[1], f"{now():%Y-%m-%d}"
    try:
        log(today, f"Start: {mode}")
        {"morning": morning, "evening": evening}[mode](today)
    except Exception as e:
        log(today, f"ERROR in {mode}: {type(e).__name__}: {e}")
        try:
            telegram(f"BOT ERROR ({mode}) {today}: {e}")
        finally:
            raise
