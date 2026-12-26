"""'Aware' paper-trading bots. No wallet, no money: every trade is simulated with fees.

Three strategies share one brain (risk checks + smart exits):
  aware-follow  buys EVERY AlphaStrike signal instantly, exits smartly.
  aware-picky   AlphaStrike signals only, but first checks the coin (RugCheck holders/insiders/
                creator history + the first 15 s of price action) and passes if it looks sketchy.
  self-picker   ignores AlphaStrike; watches every new pump.fun coin and buys ones that rise
                in a natural way (many small buys, not one whale) and pass the same checks.

Smart exit ("aware"), checked every 2 s on live on-chain reserves:
  - flash crash: pool liquidity -25% or price -30% inside 8 s  -> out (rug / whale dump)
  - whale/creator dump: a watched top holder sells 40%+ of their bag -> out
  - liquidity drain: pool SOL down 40% from its peak while we hold -> out
  - sell pressure: in profit but sellers outnumber buyers 1.4:1 and price slipping -> take profit
  - adaptive trailing stop: -25% hard stop; after 1.25x trail 18% (floor +6%);
    after 2x trail 25% (floor +30%), so runners can run
  - stall: no real move after 6 min -> out; max hold 45 min

Data (all free): Solana public RPC (pool reserves, holder balances), PumpPortal new-coin feed,
RugCheck reports, DexScreener buy/sell counts. Files go in ./aware/.
Run:  py aware_bot.py        Report: py aware_bot.py --report
"""
import collections
import concurrent.futures as cf
import csv
import json
import math
import os
import re
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import onchain  # noqa: E402
import paper_bot  # noqa: E402  (channel reader + parser only)
import wsfeed  # noqa: E402

CFG = json.load(open(os.path.join(HERE, "aware_config.json"), encoding="utf-8"))
OUT = os.environ.get("AWARE_OUT") or os.path.join(HERE, "aware")
os.makedirs(OUT, exist_ok=True)
P = lambda name: os.path.join(OUT, name)
UA = {"User-Agent": "Mozilla/5.0 (paper-trading research bot)"}
X, R, PK, SF = CFG["exit"], CFG["risk"], CFG["picky"], CFG["self"]
STRATS = ["aware-follow", "aware-picky", "self-picker"]
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
TOKEN_PROGRAMS = ["TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"]

now = time.time
iso = paper_bot.iso
_log_lock = threading.Lock()


def log(msg):
    line = f"{iso(now())}  {msg}"
    with _log_lock:
        print(line, flush=True)
        with open(P("bot.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")


def event(kind, **kw):
    with _log_lock, open(P("events.ndjson"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": iso(now()), "kind": kind, **kw}) + "\n")


def get_json(url, timeout=20):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read())

# ------------------------------------------------------------------ cost model (same as main bot)

def open_cost(price):
    c = CFG["costs"]
    return (CFG["stake_usd"] * (1 - c["fee_pct_each_side"] / 100) - c["network_usd_per_tx"]) / \
        (price * (1 + c["slippage_pct_each_side"] / 100))


def close_value(tokens, price):
    c = CFG["costs"]
    return tokens * price * (1 - c["slippage_pct_each_side"] / 100) * (1 - c["fee_pct_each_side"] / 100) \
        - c["network_usd_per_tx"]

# ------------------------------------------------------------------ RugCheck (rate-limited, async)

_rc_pool = cf.ThreadPoolExecutor(max_workers=2)
_rc_lock = threading.Lock()
_rc_last = [0.0]
_rc_cache = {}


def _rugcheck(mint):
    for attempt in range(3):
        with _rc_lock:
            wait = 1.5 - (now() - _rc_last[0])
            if wait > 0:
                time.sleep(wait)
            _rc_last[0] = now()
        try:
            return get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", timeout=20)
        except Exception as e:
            err = e
            time.sleep(3 * (attempt + 1))
    raise err


def risk_async(mint):
    if mint not in _rc_cache:
        _rc_cache[mint] = _rc_pool.submit(lambda: assess(mint, _rugcheck(mint)))
    return _rc_cache[mint]


def ata(owner, mint, program):
    return onchain.find_pda([onchain.b58decode(owner), onchain.b58decode(program), onchain.b58decode(mint)],
                            ATA_PROGRAM)


# Wallets that hold a big slice of EVERY new pump.fun coin (pump.fun system accounts, not whales).
SYSTEM_HOLDERS = {"BwWK17cbHxwWBKZkUYvzxLcNQ1YVyaFezduWbtm2de6s"}
_big_owner_mints = collections.defaultdict(set)


def assess(mint, d):
    """Turn a RugCheck report into pass reasons + the wallets to watch while we hold."""
    known = d.get("knownAccounts") or {}
    kind = lambda h: (known.get(h.get("owner")) or known.get(h.get("address")) or {}).get("type", "")
    for h in d.get("topHolders") or []:  # learn new system accounts: same wallet with 20%+ in 3+ coins
        if float(h.get("pct") or 0) >= 20 and h.get("owner"):
            _big_owner_mints[h["owner"]].add(mint)
            if len(_big_owner_mints[h["owner"]]) >= 3:
                SYSTEM_HOLDERS.add(h["owner"])
    system_pct = sum(float(h.get("pct") or 0) for h in d.get("topHolders") or [] if h.get("owner") in SYSTEM_HOLDERS)
    holders = [h for h in (d.get("topHolders") or []) if kind(h) != "AMM" and h.get("owner") not in SYSTEM_HOLDERS]
    pcts = [float(h.get("pct") or 0) for h in holders]
    reasons = []
    for r in d.get("risks") or []:
        name = r.get("name", "")
        if "rug" in name.lower():
            reasons.append(f"creator: {name.lower()}")
        elif system_pct >= 20 and name.lower() in ("single holder ownership", "high holder concentration",
                                                  "top 10 holders high ownership", "high ownership"):
            continue  # caused by the pump.fun system wallet; real concentration is checked below
        elif r.get("level") == "danger" and name not in R["benign_risks"]:
            reasons.append(name.lower())
    if pcts and max(pcts) > R["max_single_holder_pct"]:
        reasons.append(f"one wallet holds {max(pcts):.0f}%")
    if sum(pcts[:10]) > R["max_top10_pct"]:
        reasons.append(f"top 10 wallets hold {sum(pcts[:10]):.0f}%")
    ins = int(d.get("graphInsidersDetected") or 0)
    if ins >= R["max_insiders"]:
        reasons.append(f"{ins} linked insider wallets")
    if d.get("rugged"):
        reasons.append("rugcheck marks it rugged")
    watch = {h["address"]: float(h.get("pct") or 0) for h in holders
             if float(h.get("pct") or 0) >= X["whale_min_hold_pct"] and h.get("address")}
    creator = d.get("creator")
    if creator and float(d.get("creatorBalance") or 0) > 0:
        prog = d.get("tokenProgram") if d.get("tokenProgram") in TOKEN_PROGRAMS else TOKEN_PROGRAMS[0]
        try:
            watch.setdefault(ata(creator, mint, prog), 0.0)
        except Exception:
            pass
    return {"reasons": sorted(set(reasons)), "watch": watch, "creator": creator, "insiders": ins,
            "top1": round(max(pcts), 1) if pcts else 0, "top10": round(sum(pcts[:10]), 1),
            "score": d.get("score_normalised"), "holders": d.get("totalHolders"),
            "creator_tokens": len(d.get("creatorTokens") or []), "system_pct": round(system_pct, 1)}

# ------------------------------------------------------------------ DexScreener buy/sell counts

def dex_flow(mints):
    out = {}
    mints = list(mints)
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            data = get_json("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(chunk), timeout=15)
        except Exception:
            continue
        for pr in data.get("pairs") or []:
            m = pr.get("baseToken", {}).get("address")
            if m in chunk:
                t = (pr.get("txns") or {}).get("m5") or {}
                liq = (pr.get("liquidity") or {}).get("usd") or 0
                if m not in out or liq > out[m]["liq"]:
                    out[m] = {"buys": t.get("buys", 0), "sells": t.get("sells", 0), "liq": liq,
                              "h1": (pr.get("priceChange") or {}).get("h1")}
    return out

# ------------------------------------------------------------------ price history helpers

class Hist:
    def __init__(self, keep=180):
        self.d = collections.deque()
        self.keep = keep

    def add(self, t, price, liq):
        self.d.append((t, price, liq))
        while self.d and t - self.d[0][0] > self.keep:
            self.d.popleft()

    def window(self, sec):
        t0 = now() - sec
        return [x for x in self.d if x[0] >= t0]


def flash_crash(h):
    w = h.window(X["flash_window_sec"])
    if len(w) < 2:
        return None
    pmax, lmax = max(x[1] for x in w), max(x[2] for x in w)
    p, l = w[-1][1], w[-1][2]
    if lmax and l <= lmax * (1 - X["flash_liq_drop_pct"] / 100):
        return f"flash crash: liquidity -{100 * (1 - l / lmax):.0f}% in {X['flash_window_sec']} s"
    if pmax and p <= pmax * (1 - X["flash_price_drop_pct"] / 100):
        return f"flash crash: price -{100 * (1 - p / pmax):.0f}% in {X['flash_window_sec']} s"
    return None


def natural_rise(h):
    """Did the price climb through many small steps (organic) rather than one whale candle?"""
    w = h.window(SF["window_sec"])
    if len(w) < 8:
        return False, "not enough history"
    ps = [x[1] for x in w]
    lo = min(ps)
    gain = ps[-1] / lo - 1 if lo else 0
    if gain < SF["min_gain_pct"] / 100:
        return False, f"gain {100 * gain:.0f}%"
    steps = [math.log(b / a) for a, b in zip(ps, ps[1:]) if a > 0 and b > 0]
    ups = [s for s in steps if s > 0.001]
    rise = math.log(ps[-1] / lo)
    share = max(ups) / rise if ups and rise > 0 else 1
    peak, dd = 0, 0
    for _, p, _ in h.window(60):
        peak = max(peak, p)
        dd = max(dd, 1 - p / peak)
    if len(ups) < SF["min_up_steps"]:
        return False, f"only {len(ups)} up-steps"
    if share > SF["max_biggest_step_share"]:
        return False, f"one candle = {100 * share:.0f}% of the move"
    if dd > SF["max_recent_drawdown_pct"] / 100:
        return False, f"drawdown {100 * dd:.0f}%"
    return True, f"+{100 * gain:.0f}% in {SF['window_sec']} s over {len(ups)} up-steps, biggest {100 * share:.0f}%"

# ------------------------------------------------------------------ bot

class Bot:
    def __init__(self):
        self.st = self.load()
        self.hist = collections.defaultdict(Hist)
        self.flow = {}
        self.universe = {}   # self-picker: mint -> {symbol, curve, created, dev_sol, state}
        self.vetting = {}    # aware-picky: mint -> {...}
        self.checking = {}   # self-picker rugcheck in flight
        self.shadow = {}     # passed coins we keep pricing for 15 min to judge the pass
        self.watch_bal = {}  # (mint, account) -> first balance
        self.lock = threading.Lock()
        self.flash_cache = {}

    # ---------- state
    def load(self):
        if os.path.exists(P("state.json")):
            return json.load(open(P("state.json"), encoding="utf-8"))
        return {"started": now(), "seen_posts": [], "seen_mints": [], "positions": [], "passes": [],
                "self_considered": [], "self_rejects": {}}

    def save(self):
        tmp = P("state.json.tmp")
        json.dump(self.st, open(tmp, "w", encoding="utf-8"))
        os.replace(tmp, P("state.json"))

    # ---------- new-coin feed (self-picker universe)
    def on_feed(self, m):
        if m.get("txType") != "create" or not m.get("mint"):
            return
        with self.lock:
            self.universe[m["mint"]] = {"symbol": m.get("symbol", "?"), "curve": m.get("bondingCurveKey"),
                                        "created": now(), "dev_sol": float(m.get("solAmount") or 0)}

    # ---------- channel
    def check_channel(self, first_run):
        try:
            posts = paper_bot.read_channel()
        except Exception as e:
            log(f"channel read failed: {e}")
            return
        seen = set(self.st["seen_posts"])
        for pid, posted, text in sorted(posts):
            if pid in seen:
                continue
            self.st["seen_posts"].append(pid)
            kind, mint, sym = paper_bot.classify(text)
            if kind != "signal":
                continue
            if first_run or mint in self.st["seen_mints"]:
                if mint not in self.st["seen_mints"]:
                    self.st["seen_mints"].append(mint)
                continue
            self.st["seen_mints"].append(mint)
            age = paper_bot.post_age(posted)
            if age is not None and age > 300:
                log(f"SKIP {sym} {mint}: posted {age / 60:.0f} min ago (bot was offline)")
                event("skip", mint=mint, symbol=sym, reason="stale", age_sec=round(age))
                continue
            log(f"SIGNAL {sym} {mint} (post {pid})")
            event("signal", mint=mint, symbol=sym, post=pid, posted=posted)
            self.vetting[mint] = {"symbol": sym, "post": pid, "since": now(), "p0": None, "follow_done": False}
            risk_async(mint)
        self.st["seen_posts"] = self.st["seen_posts"][-500:]

    # ---------- positions
    def open(self, strategy, mint, symbol, q, note, risk=None):
        self.st["positions"].append({
            "strategy": strategy, "symbol": symbol, "mint": mint, "entered_ts": now(),
            "entry_price": q["price"], "entry_mc": q["mc"], "entry_liq": q["liq"], "tokens": open_cost(q["price"]),
            "peak": q["price"], "peak_liq": q["liq"], "last": q["price"], "last_mc": q["mc"], "note": note,
            "watch": (risk or {}).get("watch", {})})
        log(f"BUY [{strategy}] {symbol} at MC ${q['mc'] or 0:,} - {note}")
        event("buy", strategy=strategy, mint=mint, symbol=symbol, price=q["price"], mc=q["mc"], note=note)

    def close(self, p, reason, held_min):
        value = max(0.0, close_value(p["tokens"], p["last"]))
        pnl = value - CFG["stake_usd"]
        row = {"strategy": p["strategy"], "symbol": p["symbol"], "mint": p["mint"],
               "entered": iso(p["entered_ts"]), "entry_mc": p["entry_mc"], "exited": iso(now()),
               "exit_mc": p["last_mc"], "reason": reason, "minutes_held": round(held_min, 1),
               "peak_x": round(p["peak"] / p["entry_price"], 3), "exit_x": round(p["last"] / p["entry_price"], 3),
               "pnl_usd": round(pnl, 4), "pnl_pct": round(100 * pnl / CFG["stake_usd"], 1), "entry_note": p["note"]}
        new = not os.path.exists(P("trades.csv"))
        with open(P("trades.csv"), "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)
        log(f"SELL [{p['strategy']}] {p['symbol']} {reason}: {pnl:+.2f} USD ({100 * pnl / CFG['stake_usd']:+.0f}%), "
            f"peak {row['peak_x']}x")
        event("sell", **row)

    def exit_reason(self, p, q, held_min, dumped):
        e = p["entry_price"]
        x, peak_x = p["last"] / e, p["peak"] / e
        f = self.flash_cache.get(p["mint"])
        if f:
            return f
        if dumped and p["last"] <= p["peak"] * X["whale_confirm_off_peak"]:
            return dumped + f" and price {100 * (p['last'] / p['peak'] - 1):.0f}% off peak"
        if q and p["peak_liq"] and q["liq"] <= p["peak_liq"] * (1 - X["liq_drain_pct"] / 100):
            return f"liquidity drained -{100 * (1 - q['liq'] / p['peak_liq']):.0f}% from peak"
        if peak_x >= X["trail_2_at_x"]:
            stop = max(X["trail_2_floor_x"], peak_x * X["trail_2_keep"])
        elif peak_x >= X["trail_1_at_x"]:
            stop = max(X["trail_1_floor_x"], peak_x * X["trail_1_keep"])
        else:
            stop = X["hard_stop_x"]
        if x <= stop:
            return f"{'trailing' if peak_x >= X['trail_1_at_x'] else 'hard'} stop at {stop:.2f}x (peak {peak_x:.2f}x)"
        fl = self.flow.get(p["mint"])
        if fl and x >= X["sell_pressure_min_x"] and fl["sells"] >= X["sell_pressure_ratio"] * max(1, fl["buys"]) \
                and p["last"] <= p["peak"] * X["sell_pressure_off_peak"]:
            return f"sell pressure ({fl['sells']} sells vs {fl['buys']} buys in 5 min) - taking profit"
        if held_min >= X["stall_min"] and peak_x < X["stall_peak_x"]:
            return f"no momentum after {X['stall_min']} min"
        if held_min >= X["max_hold_min"]:
            return f"max hold {X['max_hold_min']} min"
        if not q and held_min >= 10:
            p["last"] = 0.0
            return "no price for 10 min (dead)"
        return None

    def check_whales(self):
        """Balances of watched top holders / creator for every open position."""
        keys = sorted({(p["mint"], a) for p in self.st["positions"] for a in p.get("watch", {})})
        if not keys:
            return {}
        try:
            accs = onchain.accounts([a for _, a in keys])
        except Exception:
            return {}
        dumped = {}
        for mint, a in keys:
            b = accs.get(a)
            bal = onchain.u64(b, 64) if b and len(b) >= 72 else 0
            first = self.watch_bal.setdefault((mint, a), bal)
            if first and bal <= first * (1 - X["whale_dump_pct"] / 100):
                pct = next((p["watch"][a] for p in self.st["positions"] if p["mint"] == mint and a in p["watch"]), 0)
                who = "creator" if pct == 0 else f"top holder ({pct:.1f}%)"
                dumped[mint] = f"{who} sold {100 * (1 - bal / first):.0f}% of their bag"
        for mint in {m for m, _ in keys}:
            pairs = [(self.watch_bal[(mint, a)], accs.get(a)) for m2, a in keys if m2 == mint]
            first = sum(f for f, _ in pairs)
            nowb = sum(onchain.u64(b, 64) if b and len(b) >= 72 else 0 for _, b in pairs)
            if first and nowb <= first * (1 - X["watched_total_drop_pct"] / 100) and mint not in dumped:
                dumped[mint] = f"top holders sold {100 * (1 - nowb / first):.0f}% combined"
        return dumped

    def manage(self, px, dumped):
        keep = []
        for p in self.st["positions"]:
            q = px.get(p["mint"])
            held = (now() - p["entered_ts"]) / 60
            if q:
                p["last"], p["last_mc"] = q["price"], q["mc"]
                p["peak"] = max(p["peak"], q["price"])
                p["peak_liq"] = max(p["peak_liq"] or 0, q["liq"] or 0)
            # attach whale watch list once RugCheck answers (aware-follow buys before it does)
            if not p.get("watch"):
                fut = _rc_cache.get(p["mint"])
                if fut and fut.done() and not fut.exception():
                    p["watch"] = fut.result()["watch"]
            reason = self.exit_reason(p, q, held, dumped.get(p["mint"]))
            if reason:
                self.close(p, reason, held)
            else:
                keep.append(p)
        self.st["positions"] = keep

    # ---------- aware-follow + aware-picky
    def handle_signals(self, px):
        for mint, v in list(self.vetting.items()):
            q = px.get(mint)
            age = now() - v["since"]
            if q and v["p0"] is None:
                v["p0"] = q["price"]
            if q and not v["follow_done"]:
                self.open("aware-follow", mint, v["symbol"], q, f"AlphaStrike post, {age:.0f} s after detection")
                v["follow_done"] = True
            if age < PK["confirm_sec"]:
                continue
            fut = _rc_cache.get(mint)
            if (not fut or not fut.done()) and age < PK["give_up_sec"]:
                continue
            reasons = []
            if not fut or not fut.done() or fut.exception():
                reasons.append("could not verify holders (RugCheck unavailable)")
                risk = None
            else:
                risk = fut.result()
                reasons += risk["reasons"]
            if not q or not v["p0"]:
                reasons.append("no price")
            else:
                w = [x[1] for x in self.hist[mint].window(age + 2)]
                early_low = min(w) if w else q["price"]
                xnow = q["price"] / v["p0"]
                if early_low <= v["p0"] * (1 - PK["max_early_drop_pct"] / 100):
                    reasons.append(f"dumped {100 * (1 - early_low / v['p0']):.0f}% right after the post")
                if xnow >= PK["max_already_up_x"]:
                    reasons.append(f"already +{100 * (xnow - 1):.0f}% since post - too late")
                elif xnow < PK["min_now_vs_post_x"]:
                    reasons.append(f"falling since post ({100 * (xnow - 1):+.0f}%)")
                fl = self.flow.get(mint)
                if fl and fl["sells"] > PK["max_sell_buy_ratio"] * max(1, fl["buys"]):
                    reasons.append(f"more sellers than buyers ({fl['sells']} vs {fl['buys']})")
            if reasons:
                log(f"PASS [aware-picky] {v['symbol']}: {'; '.join(reasons)}")
                self.st["passes"].append({"mint": mint, "symbol": v["symbol"], "t": now(), "reasons": reasons,
                                          "p0": v["p0"], "risk": {k: risk[k] for k in ("top1", "top10", "insiders",
                                                                                         "score", "holders")} if risk else None})
                event("pass", strategy="aware-picky", mint=mint, symbol=v["symbol"], reasons=reasons)
                if v["p0"]:
                    self.shadow[mint] = {"p0": v["p0"], "until": now() + 900, "lo": v["p0"], "hi": v["p0"]}
            else:
                self.open("aware-picky", mint, v["symbol"], q,
                          f"passed checks (top1 {risk['top1']}%, top10 {risk['top10']}%, insiders {risk['insiders']}), "
                          f"{100 * (q['price'] / v['p0'] - 1):+.0f}% since post", risk)
            del self.vetting[mint]

    # ---------- self-picker
    def poll_universe(self):
        with self.lock:
            for m in [m for m, u in self.universe.items()
                      if now() - u["created"] > SF["max_age_min"] * 60 and m not in self.checking]:
                del self.universe[m]
            items = [(m, u) for m, u in self.universe.items() if u.get("curve")]
        if not items:
            return
        sol = onchain.sol_usd()
        try:
            accs = onchain.accounts([u["curve"] for _, u in items])
        except Exception:
            return
        for m, u in items:
            c = accs.get(u["curve"])
            if not c or len(c) < 49 or not sol:
                continue
            if c[48]:  # graduated while we watched: drop from universe
                with self.lock:
                    self.universe.pop(m, None)
                continue
            vtok, vsol, rsol, supply = onchain.u64(c, 8), onchain.u64(c, 16), onchain.u64(c, 32), onchain.u64(c, 40)
            if not vtok:
                continue
            price = (vsol / 1e9) / (vtok / 1e6) * sol
            u["q"] = {"price": price, "mc": round(price * supply / 1e6), "liq": round(rsol / 1e9 * sol * 2),
                      "dex": "pump-curve", "rsol": rsol / 1e9}
            self.hist[m].add(now(), price, u["q"]["liq"])
            if now() - u["created"] > 300 and u["q"]["mc"] < 5000:  # dead on arrival
                with self.lock:
                    self.universe.pop(m, None)

    def pick(self):
        open_self = sum(1 for p in self.st["positions"] if p["strategy"] == "self-picker")
        considered = set(self.st["self_considered"])
        # armed coins: rose naturally, now wait for a pullback and a bounce before buying
        for m, c in list(self.checking.items()):
            u = self.universe.get(m, {})
            h = self.hist[m].d
            fut = _rc_cache.get(m)
            reason = None
            if not h or not u:
                reason = "left the curve / no price"
            else:
                p, liq = h[-1][1], h[-1][2]
                c["high"] = max(c["high"], p)
                c["peak_liq"] = max(c["peak_liq"], liq)
                drop = 1 - p / c["high"]
                if fut.done() and (fut.exception() or fut.result()["reasons"]):
                    reason = "; ".join(fut.result()["reasons"]) if not fut.exception() else "rugcheck unavailable"
                elif drop >= SF["dip_max_pct"] / 100:
                    reason = f"dumped {100 * drop:.0f}% after the spike"
                elif now() - c["t"] > SF["dip_wait_min"] * 60:
                    reason = "no pullback in time"
                else:
                    if drop >= SF["dip_min_pct"] / 100:
                        c["low"] = min(c["low"] or p, p)
                    if c["low"] and p >= c["low"] * (1 + SF["bounce_pct"] / 100) and fut.done() \
                            and liq >= c["peak_liq"] * SF["min_liq_vs_peak"] and open_self < SF["max_open"]:
                        risk = fut.result()
                        dip = 100 * (1 - c["low"] / c["high"])
                        q = dict(u["q"], price=p, liq=liq, mc=round(p * 1e9))
                        self.open("self-picker", m, u["symbol"], q,
                                  f"{c['why']}; bought the dip -{dip:.0f}% from high, bounce +"
                                  f"{100 * (p / c['low'] - 1):.0f}%; top10 {risk['top10']}%, insiders "
                                  f"{risk['insiders']}, dev buy {u['dev_sol']:.2f} SOL", risk)
                        open_self += 1
                        del self.checking[m]
                        continue
            if reason:
                for r in reason.split("; "):
                    key = re.sub(r"\d+", "N", r)
                    self.st["self_rejects"][key] = self.st["self_rejects"].get(key, 0) + 1
                event("self-reject", mint=m, symbol=u.get("symbol"), reasons=[reason])
                del self.checking[m]
        if len(self.checking) >= SF["max_armed"] or open_self >= SF["max_open"]:
            return
        with self.lock:
            uni = list(self.universe.items())
        for m, u in uni:
            q = u.get("q")
            if not q or m in considered or m in self.checking:
                continue
            age = now() - u["created"]
            if age < SF["min_age_sec"] or not (SF["min_mc_usd"] <= q["mc"] <= SF["max_mc_usd"]):
                continue
            if q["rsol"] < SF["min_curve_sol"]:
                continue
            ok, why = natural_rise(self.hist[m])
            if not ok:
                continue
            self.st["self_considered"].append(m)
            if u["dev_sol"] > SF["max_dev_buy_sol"]:
                self.st["self_rejects"]["big dev buy"] = self.st["self_rejects"].get("big dev buy", 0) + 1
                event("self-reject", mint=m, symbol=u["symbol"], reasons=[f"dev bought {u['dev_sol']:.1f} SOL"])
                continue
            log(f"ARMED [self-picker] {u['symbol']} {m} MC ${q['mc']:,}: {why} - waiting for a dip")
            self.checking[m] = {"t": now(), "high": q["price"], "low": None, "peak_liq": q["liq"], "why": why}
            risk_async(m)
            if len(self.checking) >= SF["max_armed"]:
                break
        self.st["self_considered"] = self.st["self_considered"][-3000:]

    # ---------- passes: what happened to the coins we skipped?
    def update_shadow(self, px):
        for m, s in list(self.shadow.items()):
            q = px.get(m)
            if q:
                s["lo"], s["hi"] = min(s["lo"], q["price"]), max(s["hi"], q["price"])
            if now() > s["until"]:
                for ps in self.st["passes"]:
                    if ps["mint"] == m and "after15" not in ps:
                        ps["after15"] = {"low_x": round(s["lo"] / s["p0"], 3), "high_x": round(s["hi"] / s["p0"], 3),
                                         "end_x": round((q["price"] if q else 0) / s["p0"], 3)}
                del self.shadow[m]

    # ---------- report
    def report(self):
        rows = list(csv.DictReader(open(P("trades.csv"), encoding="utf-8"))) if os.path.exists(P("trades.csv")) else []
        L = [f"AWARE bots v2 paper-trading report  (generated {iso(now())})",
             f"Running since {iso(self.st['started'])}  |  ${CFG['stake_usd']} per trade, fees+slippage included",
             f"Open positions: {len(self.st['positions'])}", ""]
        desc = {"aware-follow": "every AlphaStrike signal, smart exits",
                "aware-picky": "AlphaStrike signals that pass the sketchiness checks, smart exits",
                "self-picker": "its own picks from new pump.fun coins: natural rise, then buys the dip-and-bounce"}
        for s in STRATS:
            rs = [r for r in rows if r["strategy"] == s]
            L.append(f"[{s}]  {desc[s]}")
            if rs:
                pnl = [float(r["pnl_usd"]) for r in rs]
                wins = sum(v > 0 for v in pnl)
                staked = CFG["stake_usd"] * len(rs)
                L += [f"  trades {len(rs)} | wins {wins} ({100 * wins / len(rs):.0f}%) | P&L {sum(pnl):+.2f} USD on "
                      f"{staked:.2f} ({100 * sum(pnl) / staked:+.1f}%) | best {max(pnl):+.2f} worst {min(pnl):+.2f}"]
                ex = collections.Counter(r["reason"].split(" (")[0].split(":")[0].split(" -")[0] for r in rs)
                L.append("  exits: " + ", ".join(f"{k} x{v}" for k, v in ex.most_common()))
            else:
                L.append("  no closed trades yet")
            if s == "aware-picky" and self.st["passes"]:
                L.append(f"  passed on {len(self.st['passes'])} signals:")
                for ps in self.st["passes"][-12:]:
                    a = ps.get("after15")
                    res = (f" -> next 15 min: low {a['low_x']}x, high {a['high_x']}x, end {a['end_x']}x" if a else "")
                    L.append(f"    {ps['symbol']:<12} {'; '.join(ps['reasons'])}{res}")
            if s == "self-picker" and self.st["self_rejects"]:
                L.append(f"  candidates that rose naturally: {len(self.st['self_considered'])}; rejected because: " +
                         ", ".join(f"{k} x{v}" for k, v in sorted(self.st["self_rejects"].items(), key=lambda kv: -kv[1])))
            L.append("")
        text = "\n".join(L) + "\n"
        open(P("summary.txt"), "w", encoding="utf-8").write(text)
        return text

    # ---------- main loop
    def run(self):
        first_run = not self.st["seen_posts"]
        end_ts = self.st["started"] + CFG["end_after_days"] * 86400
        log(f"start; first run={first_run}; ends {iso(end_ts)}")
        feed = wsfeed.Feed(self.on_feed, log=log).start()
        feed.subscribe_new()
        last = collections.defaultdict(float)
        self.flash_cache = {}
        while now() < end_ts or self.st["positions"]:
            try:
                t = now()
                if t - last["chan"] >= 15 and t < end_ts:
                    self.check_channel(first_run)
                    first_run = False
                    last["chan"] = t
                tracked = set(self.vetting) | set(self.shadow) | set(self.checking) | {p["mint"] for p in self.st["positions"]}
                px = {}
                if tracked:
                    try:
                        px = onchain.prices(tracked)
                    except Exception as e:
                        log(f"price read failed: {e}")
                    for m, q in px.items():
                        self.hist[m].add(now(), q["price"], q["liq"])
                self.flash_cache = {m: flash_crash(self.hist[m]) for m in tracked}
                if t - last["flow"] >= 10:
                    fl_mints = set(self.vetting) | {p["mint"] for p in self.st["positions"]}
                    if fl_mints:
                        self.flow.update(dex_flow(fl_mints))
                    last["flow"] = t
                dumped = {}
                if t - last["whale"] >= 6:
                    dumped = self.check_whales()
                    last["whale"] = t
                if t < end_ts:
                    self.handle_signals(px)
                self.manage(px, dumped)
                self.update_shadow(px)
                if t - last["uni"] >= SF["universe_poll_sec"] and t < end_ts:
                    self.poll_universe()
                    self.pick()
                    last["uni"] = t
                self.save()
                if t - last["report"] >= 300:
                    live = set(self.universe) | tracked | set(self.checking)
                    for m in [m for m in self.hist if m not in live]:
                        del self.hist[m]
                    self.report()
                    last["report"] = t
                    log(f"heartbeat: universe {len(self.universe)} new coins, feed "
                        f"{'up' if feed.connected else 'DOWN'}, open {len(self.st['positions'])}")
            except Exception as e:
                log(f"loop error: {e!r}")
            time.sleep(2)
        self.report()
        log("finished")


if __name__ == "__main__":
    b = Bot()
    if "--report" in sys.argv:
        print(b.report())
    elif "--test-signal" in sys.argv:  # inject a fake signal for a coin to test the pipeline
        m = sys.argv[sys.argv.index("--test-signal") + 1]
        b.vetting[m] = {"symbol": "TEST", "post": 0, "since": now(), "p0": None, "follow_done": False}
        risk_async(m)
        b.run()
    else:
        b.run()
