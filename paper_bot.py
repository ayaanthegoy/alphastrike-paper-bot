"""Paper-trade the public AlphaStrike Solana Signals channel. No wallet, no money.

How it works
- Every POLL_SEC it reads the channel's public web page (t.me/s/<channel>), no login.
- The first time a coin address appears in a signal post, every strategy in
  config.json "buys" STAKE_USD at the live DexScreener price seen right then.
- Open positions are re-priced every PRICE_SEC and closed by each strategy's
  own rules (take profit, stop loss, max hold). The channel posts no sells.
- Costs are applied on every trade: % fees each side, slippage each side and
  a fixed network fee per transaction (see config.json).
- "Profit reached" brag posts are logged next to our result for comparison.

Run:    py paper_bot.py            (runs until config end_after_days)
Report: py paper_bot.py --report   (prints summary.txt without running)
Files:  state.json (resume), trades.csv, events.ndjson, summary.txt, bot.log
"""
import csv
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import onchain  # noqa: E402
CFG = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
P = lambda name: os.path.join(HERE, name)
MINT_RE = re.compile(r"\b([1-9A-HJ-NP-Za-km-z]{32,44})\b")
UA = {"User-Agent": "Mozilla/5.0 (paper-trading research bot)"}


def now():
    return time.time()


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def log(msg):
    line = f"{iso(now())}  {msg}"
    print(line, flush=True)
    with open(P("bot.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def event(kind, **kw):
    with open(P("events.ndjson"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": iso(now()), "kind": kind, **kw}) + "\n")


def get(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


# ---------------------------------------------------------------- channel

def read_channel():
    """Return [(post_id:int, posted_iso, text)] for the posts on the public page."""
    page = get(f"https://t.me/s/{CFG['channel']}")
    posts = []
    for block in page.split('class="tgme_widget_message_wrap')[1:]:
        pid = re.search(r'data-post="[^"/]+/(\d+)"', block)
        if not pid:
            continue
        when = re.search(r'<time datetime="([^"]+)"', block)
        body = re.search(r'<div class="tgme_widget_message_text[^>]*>(.*?)</div>', block, re.S)
        text = html.unescape(re.sub(r"<[^>]+>", " ", body.group(1))) if body else ""
        posts.append((int(pid.group(1)), when.group(1) if when else "", re.sub(r"\s+", " ", text).strip()))
    return posts


def post_age(posted):
    try:
        return now() - dt.datetime.fromisoformat(posted).timestamp()
    except (ValueError, TypeError):
        return None


def classify(text):
    """('signal', mint, symbol) | ('claim', mint, multiple) | (None, ...)"""
    low = text.lower()
    m = MINT_RE.search(text)
    if not m:
        return None, None, None
    mint = m.group(1)
    if "profit reached" in low:
        x = re.search(r"x(\d+(?:\.\d+)?)\s*profit", low)
        return "claim", mint, float(x.group(1)) if x else None
    if "top 10" in low:
        return None, None, None
    if "symbol" in low:
        s = re.search(r"symbol\W*\s*([^\s|]+)", text, re.I)
        return "signal", mint, s.group(1) if s else "?"
    return None, None, None


# ---------------------------------------------------------------- prices

def live_prices(mints):
    """On-chain first (seconds-fresh, exact pool price); DexScreener for anything not found."""
    mints = set(mints)
    out = {}
    if not mints:
        return out
    try:
        out = onchain.prices(mints)
    except Exception as e:
        log(f"on-chain price failed: {e}")
    missing = mints - out.keys()
    if missing:
        out.update(prices(missing))
    return out


def prices(mints):
    """{mint: {"price": usd, "mc": usd, "liq": usd, "dex": id}} from DexScreener, best-liquidity pair."""
    out = {}
    mints = list(mints)
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            data = json.loads(get("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(chunk)))
        except Exception as e:
            log(f"price fetch failed: {e}")
            continue
        for pair in data.get("pairs") or []:
            mint = pair.get("baseToken", {}).get("address")
            if mint not in chunk or not pair.get("priceUsd"):
                continue
            liq = (pair.get("liquidity") or {}).get("usd") or 0
            if mint not in out or liq > out[mint]["liq"]:
                out[mint] = {"price": float(pair["priceUsd"]), "mc": pair.get("marketCap"),
                             "liq": liq, "dex": pair.get("dexId")}
    return out


# ---------------------------------------------------------------- trading maths

def open_cost(price):
    c = CFG["costs"]
    spend = CFG["stake_usd"] * (1 - c["fee_pct_each_side"] / 100) - c["network_usd_per_tx"]
    fill = price * (1 + c["slippage_pct_each_side"] / 100)
    return spend / fill  # tokens


def close_value(tokens, price):
    c = CFG["costs"]
    fill = price * (1 - c["slippage_pct_each_side"] / 100)
    return tokens * fill * (1 - c["fee_pct_each_side"] / 100) - c["network_usd_per_tx"]


TRADE_FIELDS = ["strategy", "symbol", "mint", "signal_post", "posted", "entered", "entry_price",
                "entry_mc", "exited", "exit_price", "exit_mc", "reason", "minutes_held",
                "peak_x", "value_out", "pnl_usd", "pnl_pct", "channel_claim_x"]


def write_trade(row):
    new = not os.path.exists(P("trades.csv"))
    with open(P("trades.csv"), "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in TRADE_FIELDS})


# ---------------------------------------------------------------- state

def load_state():
    if os.path.exists(P("state.json")):
        return json.load(open(P("state.json"), encoding="utf-8"))
    return {"started": now(), "seen_posts": [], "seen_mints": [], "pending": {},
            "positions": [], "claims": {}, "skipped": []}


def save_state(st):
    tmp = P("state.json.tmp")
    json.dump(st, open(tmp, "w", encoding="utf-8"))
    os.replace(tmp, P("state.json"))


# ---------------------------------------------------------------- loop steps

def check_channel(st, first_run):
    try:
        posts = read_channel()
    except Exception as e:
        log(f"channel read failed: {e}")
        return
    seen = set(st["seen_posts"])
    for pid, posted, text in sorted(posts):
        if pid in seen:
            continue
        st["seen_posts"].append(pid)
        kind, mint, extra = classify(text)
        if first_run:  # history from before the bot started: never trade it
            if kind == "signal" and mint not in st["seen_mints"]:
                st["seen_mints"].append(mint)
            continue
        if kind == "claim":
            st["claims"][mint] = max(extra or 0, st["claims"].get(mint, 0))
            event("claim", mint=mint, x=extra, post=pid)
        elif kind == "signal":
            if mint in st["seen_mints"]:
                event("repost", mint=mint, symbol=extra, post=pid)
                continue
            st["seen_mints"].append(mint)
            age = post_age(posted)
            if age is not None and age > CFG.get("max_signal_age_sec", 300):
                log(f"SKIP {extra} {mint}: posted {age / 60:.0f} min ago (bot was offline), not a fair entry")
                st["skipped"].append({"mint": mint, "symbol": extra, "post": pid, "reason": "stale (bot offline)"})
                event("skip", mint=mint, symbol=extra, reason="stale", age_sec=round(age))
                continue
            st["pending"][mint] = {"symbol": extra, "post": pid, "posted": posted, "since": now()}
            log(f"SIGNAL {extra} {mint} (post {pid}, posted {posted})")
            event("signal", mint=mint, symbol=extra, post=pid, posted=posted)
    st["seen_posts"] = st["seen_posts"][-500:]


def open_position(st, s, mint, sig, q):
    st["positions"].append({
        "strategy": s["name"], "symbol": sig["symbol"], "mint": mint,
        "signal_post": sig["post"], "posted": sig["posted"], "entered_ts": now(),
        "entry_price": q["price"], "entry_mc": q["mc"], "tokens": open_cost(q["price"]),
        "peak": q["price"], "last": q["price"], "last_mc": q["mc"], "price_source": q["dex"]})


def enter_pending(st, px):
    """Signal strategies buy at the first price seen; spike strategies start watching."""
    for mint, sig in list(st["pending"].items()):
        q = px.get(mint)
        if not q:
            if now() - sig["since"] > CFG["entry_timeout_sec"]:
                log(f"SKIP {sig['symbol']}: no price within {CFG['entry_timeout_sec']} s")
                st["skipped"].append({"mint": mint, **sig, "reason": "no price"})
                event("skip", mint=mint, symbol=sig["symbol"], reason="no price")
                del st["pending"][mint]
            continue
        n = 0
        for s in CFG["strategies"]:
            if s.get("type", "signal") == "signal":
                open_position(st, s, mint, sig, q)
                n += 1
        st.setdefault("watch", {})[mint] = {**sig, "watch_from": now(), "hist": [[now(), q["price"]]],
                                            "done": []}
        lag = now() - sig["since"]
        log(f"ENTER {sig['symbol']} at MC ${q['mc'] or 0:,} ({q['dex']}, {lag:.0f} s after detection) "
            f"x{n} strategies; watching for spikes")
        event("enter", mint=mint, symbol=sig["symbol"], price=q["price"], mc=q["mc"], dex=q["dex"],
              lag_sec=round(lag, 1))
        del st["pending"][mint]


def check_spikes(st, px):
    """Spike strategies: buy when the price jumps jump_pct within window_sec after the post."""
    spikes = [s for s in CFG["strategies"] if s.get("type") == "spike"]
    for mint, w in list(st.get("watch", {}).items()):
        q = px.get(mint)
        if q:
            w["hist"].append([now(), q["price"]])
        keep_sec = max([s["window_sec"] for s in spikes] or [60])
        w["hist"] = [h for h in w["hist"] if now() - h[0] <= keep_sec]
        for s in spikes:
            if s["name"] in w["done"] or not q:
                continue
            base = min(p for t, p in w["hist"] if now() - t <= s["window_sec"])
            if base > 0 and q["price"] / base - 1 >= s["jump_pct"] / 100:
                open_position(st, s, mint, w, q)
                w["done"].append(s["name"])
                log(f"SPIKE [{s['name']}] {w['symbol']} +{100 * (q['price'] / base - 1):.0f}% in "
                    f"{s['window_sec']} s, buy at MC ${q['mc'] or 0:,}")
                event("spike", mint=mint, symbol=w["symbol"], strategy=s["name"], price=q["price"], mc=q["mc"])
        watch_min = max([s["watch_min"] for s in spikes] or [0])
        if now() - w["watch_from"] > watch_min * 60 or len(w["done"]) == len(spikes):
            del st["watch"][mint]


def manage_positions(st, px):
    if not st["positions"]:
        return
    strat = {s["name"]: s for s in CFG["strategies"]}
    keep = []
    for p in st["positions"]:
        q = px.get(p["mint"])
        held_min = (now() - p["entered_ts"]) / 60
        if q:
            p["last"], p["last_mc"] = q["price"], q["mc"]
            p["peak"] = max(p["peak"], q["price"])
        s, x = strat[p["strategy"]], p["last"] / p["entry_price"]
        reason = None
        if x >= s["take_profit_x"]:
            reason = f"take profit {s['take_profit_x']}x"
        elif x <= 1 - s["stop_loss_pct"] / 100:
            reason = f"stop loss -{s['stop_loss_pct']}%"
        elif s.get("trailing_stop_pct") and p["last"] <= p["peak"] * (1 - s["trailing_stop_pct"] / 100):
            reason = f"trailing stop -{s['trailing_stop_pct']}% from peak"
        elif held_min >= s["max_hold_min"]:
            reason = f"time {s['max_hold_min']} min"
        elif not q and held_min >= 30:
            reason = "no price for 30 min (treated as dead)"
            p["last"] = 0.0
        if not reason:
            keep.append(p)
            continue
        value = max(0.0, close_value(p["tokens"], p["last"]))
        pnl = value - CFG["stake_usd"]
        write_trade({**p, "entered": iso(p["entered_ts"]), "exited": iso(now()),
                     "exit_price": p["last"], "exit_mc": p["last_mc"], "reason": reason,
                     "minutes_held": round(held_min, 1), "peak_x": round(p["peak"] / p["entry_price"], 3),
                     "value_out": round(value, 4), "pnl_usd": round(pnl, 4),
                     "pnl_pct": round(100 * pnl / CFG["stake_usd"], 1),
                     "channel_claim_x": st["claims"].get(p["mint"], "")})
        log(f"EXIT [{p['strategy']}] {p['symbol']} {reason}: {pnl:+.2f} USD ({100 * pnl / CFG['stake_usd']:+.0f}%)")
    st["positions"] = keep


# ---------------------------------------------------------------- report

def report(st=None):
    st = st or load_state()
    rows = list(csv.DictReader(open(P("trades.csv"), encoding="utf-8"))) if os.path.exists(P("trades.csv")) else []
    c = CFG["costs"]
    L = [f"AlphaStrike paper-trading report  (generated {iso(now())})",
         f"Running since {iso(st['started'])}  |  stake ${CFG['stake_usd']} per trade per strategy",
         f"Costs: {c['fee_pct_each_side']}% fee + {c['slippage_pct_each_side']}% slippage each side, "
         f"${c['network_usd_per_tx']} network per tx",
         f"Signals traded: {len({r['mint'] for r in rows} | {p['mint'] for p in st['positions']})}  |  "
         f"skipped (no price / posted while offline): {len(st['skipped'])}  |  open positions: {len(st['positions'])}", ""]
    for s in CFG["strategies"]:
        rs = [r for r in rows if r["strategy"] == s["name"]]
        rule = (f"buys on +{s['jump_pct']}% within {s['window_sec']} s (watch {s['watch_min']} min after post), "
                if s.get("type") == "spike" else "buys on the post, ")
        trail = f" / trail -{s['trailing_stop_pct']}%" if s.get("trailing_stop_pct") else ""
        L.append(f"[{s['name']}]  {rule}TP {s['take_profit_x']}x / SL -{s['stop_loss_pct']}%{trail} "
                 f"/ max {s['max_hold_min']} min")
        if not rs:
            L += ["  no closed trades yet", ""]
            continue
        pnl = [float(r["pnl_usd"]) for r in rs]
        wins = sum(1 for v in pnl if v > 0)
        staked = CFG["stake_usd"] * len(rs)
        L += [f"  closed trades {len(rs)}  |  wins {wins} ({100 * wins / len(rs):.0f}%)",
              f"  total P&L {sum(pnl):+.2f} USD on {staked:.2f} staked ({100 * sum(pnl) / staked:+.1f}%)",
              f"  best {max(pnl):+.2f}  |  worst {min(pnl):+.2f}  |  average {sum(pnl) / len(pnl):+.3f}", ""]
    claims = [r for r in rows if r["channel_claim_x"]]
    if claims:
        L.append("Channel 'profit reached' claims vs what we could actually have taken:")
        for r in claims[-15:]:
            L.append(f"  {r['symbol']:<12} claimed x{r['channel_claim_x']:<5} [{r['strategy']}] "
                     f"peak after our entry x{r['peak_x']}, our result {float(r['pnl_pct']):+.0f}%")
    text = "\n".join(L) + "\n"
    open(P("summary.txt"), "w", encoding="utf-8").write(text)
    return text


# ---------------------------------------------------------------- main

def main():
    if "--report" in sys.argv:
        print(report())
        return
    st = load_state()
    first_run = not st["seen_posts"]
    end_ts = st["started"] + CFG["end_after_days"] * 86400
    log(f"start; channel {CFG['channel']}; first run={first_run}; ends {iso(end_ts)}")
    last_poll = last_report = 0
    while now() < end_ts or st["positions"]:
        try:
            if now() - last_poll >= CFG["poll_sec"] and now() < end_ts:
                check_channel(st, first_run)
                first_run = False
                last_poll = now()
            tracked = set(st["pending"]) | set(st.get("watch", {})) | {p["mint"] for p in st["positions"]}
            px = live_prices(tracked) if tracked else {}
            enter_pending(st, px)
            check_spikes(st, px)
            manage_positions(st, px)
            save_state(st)
            if now() - last_report >= 300:
                report(st)
                last_report = now()
        except Exception as e:
            log(f"loop error: {e!r}")
        time.sleep(CFG["price_sec"])
    report(st)
    log("finished")


if __name__ == "__main__":
    main()
