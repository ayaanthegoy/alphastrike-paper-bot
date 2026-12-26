"""Self-learning pump.fun picker (paper trading only, no wallet, no money).

Every new pump.fun coin that starts rising becomes a "candidate". For EVERY candidate (bought or not)
the bot records what it looked like at that moment (features) and then follows its price for an hour,
working out what each of 12 policies would have made after fees:
    entry:  now  |  dip (wait for a 15-35% pullback + 5% bounce, max 10 min)
    exit:   tp1.3 | tp1.5 | tp2 | hold5 | trail | trailwide
Those results train one ridge-regression model per policy (refit after every finished coin). When a new
candidate appears, the bot predicts each policy's profit and only buys if the best one is predicted to
clear the fees by a margin. Predictions are made BEFORE the outcome is known and scored afterwards
(walk-forward), so the report shows honestly whether the learning works.

Run: py learner_bot.py          Report: py learner_bot.py --report        Files: ./learner/
"""
import collections
import concurrent.futures as cf
import json
import math
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("AWARE_OUT", os.path.join(HERE, "aware"))
import aware_bot as A  # noqa: E402  (RugCheck, cost model, history helpers)
import onchain  # noqa: E402
import wsfeed  # noqa: E402

OUT = os.environ.get("LEARNER_OUT") or os.path.join(HERE, "learner")
os.makedirs(OUT, exist_ok=True)
P = lambda n: os.path.join(OUT, n)
now = time.time
iso = A.iso

CFG = {
    "stake_usd": 1.5, "run_days": 7,
    "trigger": {"min_age_sec": 45, "min_mc": 6000, "max_mc": 60000, "window_sec": 90, "min_gain_pct": 25,
                "min_up_steps": 4},
    "dip": {"min_pct": 15, "max_pct": 35, "bounce_pct": 5, "wait_min": 10},
    "follow_min": 60, "min_samples": 60, "min_edge_pct": 5.0, "ridge": 5.0, "clip": [-100, 150],
    "max_open": 4, "max_shadow": 60,
}
EXITS = {
    "tp1.3": {"tp": 1.3, "sl": 0.80, "max": 10},
    "tp1.5": {"tp": 1.5, "sl": 0.70, "max": 15},
    "tp2": {"tp": 2.0, "sl": 0.60, "max": 30},
    "hold5": {"tp": None, "sl": 0.0, "max": 5},
    "trail": {"tp": None, "sl": 0.75, "max": 45, "trail": [(1.25, 0.82, 1.06), (2.0, 0.75, 1.30)]},
    "trailwide": {"tp": None, "sl": 0.60, "max": 45, "trail": [(1.5, 0.70, 1.10), (3.0, 0.70, 1.80)]},
}
POLICIES = [f"{e}+{x}" for e in ("now", "dip") for x in EXITS]
FEATURES = ["log_mc", "age_min", "gain_pct", "up_steps", "biggest_step", "drawdown", "curve_sol",
            "log_dev_buy", "log_holders", "top1", "top10", "insiders", "rc_score", "creator_rugged",
            "danger_risks", "rc_missing", "log_creator_coins",
            "log_buys_5m", "log_sells_5m", "buy_share_5m", "log_volume_5m", "buy_share_1h", "dex_missing",
            "has_x", "has_telegram", "has_website", "log_description", "meta_missing",
            "net_sol_in_90s", "sell_step_share", "system_holder_pct"]
PLAIN = {"log_mc": "market cap", "age_min": "coin age", "gain_pct": "size of the rise", "up_steps": "number of buys in the rise",
         "biggest_step": "one big candle", "drawdown": "recent dip", "curve_sol": "SOL in the curve",
         "log_dev_buy": "creator's launch buy", "log_holders": "holder count", "top1": "biggest wallet %",
         "top10": "top-10 wallets %", "insiders": "insider wallets", "rc_score": "RugCheck risk score",
         "creator_rugged": "creator rugged before", "danger_risks": "RugCheck danger flags", "rc_missing": "RugCheck unavailable",
         "log_creator_coins": "creator's previous coins", "log_buys_5m": "buys in last 5 min",
         "log_sells_5m": "sells in last 5 min", "buy_share_5m": "buyer share (5 min)", "log_volume_5m": "volume (5 min)",
         "buy_share_1h": "buyer share (since launch)", "dex_missing": "no DexScreener data", "has_x": "has an X account",
         "has_telegram": "has a Telegram", "has_website": "has a website", "log_description": "description length",
         "meta_missing": "coin info unavailable", "net_sol_in_90s": "net SOL flowing in (90 s)",
         "sell_step_share": "share of moments with net selling", "system_holder_pct": "pump.fun system wallet %"}

_meta_pool = cf.ThreadPoolExecutor(max_workers=3)
_meta = {}
GATEWAYS = ["https://pump.mypinata.cloud/ipfs/", "https://gateway.pinata.cloud/ipfs/"]


def _fetch_meta(uri):
    urls = [g + uri.split("/ipfs/", 1)[1] for g in GATEWAYS] if "/ipfs/" in uri else [uri]
    for u in urls:
        try:
            return A.get_json(u, timeout=10)
        except Exception:
            continue
    return None


def meta_async(mint, uri):
    if mint not in _meta and uri:
        _meta[mint] = _meta_pool.submit(_fetch_meta, uri)
    return _meta.get(mint)


def dex_stats(mints):
    """{mint: (buys5, sells5, vol5, buys1h, sells1h)} from the busiest DexScreener pair."""
    out = {}
    mints = list(mints)
    for i in range(0, len(mints), 30):
        try:
            data = A.get_json("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(mints[i:i + 30]), timeout=10)
        except Exception:
            continue
        for p in data.get("pairs") or []:
            m = p.get("baseToken", {}).get("address")
            t5, t1 = (p.get("txns") or {}).get("m5") or {}, (p.get("txns") or {}).get("h1") or {}
            row = (t5.get("buys", 0), t5.get("sells", 0), (p.get("volume") or {}).get("m5") or 0,
                   t1.get("buys", 0), t1.get("sells", 0))
            if m in mints and (m not in out or row[3] + row[4] > out[m][3] + out[m][4]):
                out[m] = row
    return out

_log_lock = threading.Lock()


def log(msg):
    line = f"{iso(now())}  {msg}"
    with _log_lock:
        print(line, flush=True)
        with open(P("bot.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")


def pnl_pct(entry, exit_price):
    return 100 * (max(0.0, A.close_value(A.open_cost(entry), exit_price)) - CFG["stake_usd"]) / CFG["stake_usd"]

# ------------------------------------------------------------------ rules shared by simulation and live trading

def exit_hit(rule, entry, peak, price, held_min):
    x, pk = price / entry, peak / entry
    if rule["tp"] and x >= rule["tp"]:
        return f"take profit {rule['tp']}x"
    stop = rule["sl"]
    for at, keep, floor in rule.get("trail", []):
        if pk >= at:
            stop = max(floor, pk * keep)
    if stop and x <= stop:
        return f"stop at {stop:.2f}x (peak {pk:.2f}x)"
    if held_min >= rule["max"]:
        return f"time {rule['max']} min"
    return None


class DipWatch:
    def __init__(self, p0):
        self.high, self.low = p0, None

    def step(self, p):
        """-> 'buy' | 'cancel' | None"""
        d = CFG["dip"]
        self.high = max(self.high, p)
        drop = 1 - p / self.high
        if drop >= d["max_pct"] / 100:
            return "cancel"
        if drop >= d["min_pct"] / 100:
            self.low = min(self.low or p, p)
        if self.low and p >= self.low * (1 + d["bounce_pct"] / 100):
            return "buy"
        return None


def simulate(path, policy):
    """path: [(t, price)] from the trigger. -> pnl % after costs (0 if the entry never happened)."""
    entry_mode, ex = policy.split("+")
    rule = EXITS[ex]
    t0 = path[0][0]
    i0 = None
    if entry_mode == "now":
        i0 = next((i for i, (t, _) in enumerate(path) if t - t0 >= 3), None)
    else:
        dw = DipWatch(path[0][1])
        for i, (t, p) in enumerate(path[1:], 1):
            if t - t0 > CFG["dip"]["wait_min"] * 60:
                break
            s = dw.step(p) if p > 0 else "cancel"
            if s == "cancel":
                break
            if s == "buy":
                i0 = i
                break
    if i0 is None or path[i0][1] <= 0:
        return 0.0
    te, e = path[i0]
    peak = e
    for t, p in path[i0 + 1:]:
        peak = max(peak, p)
        if exit_hit(rule, e, peak, p, (t - te) / 60):
            return pnl_pct(e, p)
    return pnl_pct(e, path[-1][1])

# ------------------------------------------------------------------ ridge regression (pure python)

def solve(M, v):
    n = len(v)
    M = [row[:] + [v[i]] for i, row in enumerate(M)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(M[r][c]))
        M[c], M[piv] = M[piv], M[c]
        if abs(M[c][c]) < 1e-12:
            continue
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]
                for k in range(c, n + 1):
                    M[r][k] -= f * M[c][k]
    return [M[i][n] / M[i][i] if abs(M[i][i]) > 1e-12 else 0.0 for i in range(n)]


class Model:
    def __init__(self):
        self.w, self.mu, self.sd, self.n = {}, None, None, 0

    def fit(self, samples):
        self.n = len(samples)
        if self.n < CFG["min_samples"]:
            return
        X = [s["x"] for s in samples]
        k = len(FEATURES)
        self.mu = [sum(r[j] for r in X) / self.n for j in range(k)]
        self.sd = [max(1e-6, math.sqrt(sum((r[j] - self.mu[j]) ** 2 for r in X) / self.n)) for j in range(k)]
        Z = [[1.0] + [(r[j] - self.mu[j]) / self.sd[j] for j in range(k)] for r in X]
        lo, hi = CFG["clip"]
        ZtZ = [[sum(z[a] * z[b] for z in Z) + (CFG["ridge"] if a == b and a else 0) for b in range(k + 1)]
               for a in range(k + 1)]
        for pol in POLICIES:
            y = [min(hi, max(lo, s["y"][pol])) for s in samples]
            Zty = [sum(z[a] * yy for z, yy in zip(Z, y)) for a in range(k + 1)]
            self.w[pol] = solve(ZtZ, Zty)

    def predict(self, x):
        if self.n < CFG["min_samples"] or not self.w:
            return None
        z = [1.0] + [max(-5.0, min(5.0, (x[j] - self.mu[j]) / self.sd[j])) for j in range(len(FEATURES))]
        return {pol: sum(a * b for a, b in zip(w, z)) for pol, w in self.w.items()}

# ------------------------------------------------------------------ bot

class Learner:
    def __init__(self):
        self.samples = []
        if os.path.exists(P("samples.jsonl")):
            for line in open(P("samples.jsonl"), encoding="utf-8"):
                try:
                    self.samples.append(json.loads(line))
                except ValueError:
                    pass
        self.model = Model()
        self.model.fit(self.samples)
        self.st = json.load(open(P("state.json"), encoding="utf-8")) if os.path.exists(P("state.json")) else \
            {"started": now(), "positions": [], "closed": [], "seen": [], "wf": []}
        self.universe, self.hist = {}, collections.defaultdict(A.Hist)
        self.pending = {}   # waiting for RugCheck
        self.shadow = {}    # following price for labels
        self.armed = {}     # live dip entries
        self.lock = threading.Lock()

    def save(self):
        tmp = P("state.json.tmp")
        json.dump(self.st, open(tmp, "w", encoding="utf-8"))
        os.replace(tmp, P("state.json"))

    def on_feed(self, m):
        if m.get("txType") == "create" and m.get("mint"):
            with self.lock:
                self.universe[m["mint"]] = {"symbol": m.get("symbol", "?"), "curve": m.get("bondingCurveKey"),
                                            "created": now(), "dev_sol": float(m.get("solAmount") or 0),
                                            "uri": m.get("uri") or ""}

    # ---------- universe + triggers
    def poll_universe(self):
        with self.lock:
            for m in [m for m, u in self.universe.items() if now() - u["created"] > 1500]:
                del self.universe[m]
            items = [(m, u) for m, u in self.universe.items() if u.get("curve")]
        sol = onchain.sol_usd()
        if not items or not sol:
            return
        try:
            accs = onchain.accounts([u["curve"] for _, u in items])
        except Exception:
            return
        seen = set(self.st["seen"])
        T = CFG["trigger"]
        for m, u in items:
            c = accs.get(u["curve"])
            if not c or len(c) < 49 or c[48]:
                continue
            vtok, vsol, rsol, supply = (onchain.u64(c, o) for o in (8, 16, 32, 40))
            if not vtok:
                continue
            if abs((vsol - rsol) / 1e9 - 30) > 1.5:  # broken/manipulated curve: price is fake, never study it
                with self.lock:
                    self.universe.pop(m, None)
                continue
            price = (vsol / 1e9) / (vtok / 1e6) * sol
            mc = price * supply / 1e6
            self.hist[m].add(now(), price, rsol)
            age = now() - u["created"]
            if m in seen or m in self.pending or age < T["min_age_sec"] or not (T["min_mc"] <= mc <= T["max_mc"]):
                continue
            w = [x[1] for x in self.hist[m].window(T["window_sec"])]
            if len(w) < 6:
                continue
            lo = min(w)
            gain = w[-1] / lo - 1
            steps = [math.log(b / a) for a, b in zip(w, w[1:]) if a > 0 and b > 0]
            ups = [s for s in steps if s > 0.001]
            if gain < T["min_gain_pct"] / 100 or len(ups) < T["min_up_steps"]:
                continue
            rise = math.log(w[-1] / lo)
            sols = [x[2] for x in self.hist[m].window(T["window_sec"])]
            moves = [b - a for a, b in zip(sols, sols[1:]) if b != a]
            net_in = (sols[-1] - sols[0]) / 1e9
            sell_share = sum(1 for d_ in moves if d_ < 0) / len(moves) if moves else 0.5
            peak, dd = 0, 0
            for _, p, _ in self.hist[m].window(60):
                peak = max(peak, p)
                dd = max(dd, 1 - p / peak)
            self.st["seen"].append(m)
            self.pending[m] = {"t0": now(), "p0": price, "symbol": u["symbol"],
                               "raw": {"mc": mc, "age_min": age / 60, "gain_pct": 100 * gain, "up_steps": len(ups),
                                       "biggest_step": max(ups) / rise if ups and rise > 0 else 1, "drawdown": dd,
                                       "curve_sol": rsol / 1e9, "dev_sol": u["dev_sol"],
                                       "net_in": net_in, "sell_share": sell_share}}
            A.risk_async(m)
            meta_async(m, u.get("uri"))
        self.st["seen"] = self.st["seen"][-5000:]

    def features(self, raw, risk, report, dex=None, meta=None):
        rc = risk or {}
        dangers = len([r for r in (report or {}).get("risks", []) if r.get("level") == "danger"])
        b5, s5, v5, b1, s1 = dex or (0, 0, 0, 0, 0)
        md = meta or {}
        extra = [math.log1p(rc.get("creator_tokens") or 0),
                 math.log1p(b5), math.log1p(s5), b5 / (b5 + s5) if b5 + s5 else 0.5, math.log1p(v5),
                 b1 / (b1 + s1) if b1 + s1 else 0.5, 0.0 if dex else 1.0,
                 1.0 if md.get("twitter") else 0.0, 1.0 if md.get("telegram") else 0.0,
                 1.0 if md.get("website") else 0.0, math.log1p(len(md.get("description") or "")),
                 0.0 if meta else 1.0, raw.get("net_in", 0.0), raw.get("sell_share", 0.5), rc.get("system_pct", 0.0)]
        return [math.log10(max(raw["mc"], 1)), raw["age_min"], raw["gain_pct"], raw["up_steps"], raw["biggest_step"],
                raw["drawdown"], raw["curve_sol"], math.log1p(raw["dev_sol"]), math.log1p(rc.get("holders") or 0),
                rc.get("top1", 0), rc.get("top10", 0), rc.get("insiders", 0), (rc.get("score") or 0) / 100,
                1.0 if any("creator" in r for r in rc.get("reasons", [])) else 0.0, dangers,
                0.0 if risk else 1.0] + extra

    def decide(self):
        ready = []
        for m, c in self.pending.items():
            fut, mf = A._rc_cache.get(m), _meta.get(m)
            waiting = (fut and not fut.done()) or (mf and not mf.done())
            if not waiting or now() - c["t0"] >= 20:
                ready.append(m)
        dex = dex_stats(ready) if ready else {}
        for m in ready:
            c = self.pending.pop(m)
            fut, mf = A._rc_cache.get(m), _meta.get(m)
            risk = fut.result() if fut and fut.done() and not fut.exception() else None
            meta = mf.result() if mf and mf.done() and not mf.exception() else None
            x = self.features(c["raw"], risk, None, dex.get(m), meta if isinstance(meta, dict) else None)
            if risk:
                x[14] = len([r for r in risk["reasons"] if not r.startswith("one wallet") and not r.startswith("top 10")])
            pred = self.model.predict(x)
            choice = None
            if pred:
                best = max(pred, key=pred.get)
                if pred[best] >= CFG["min_edge_pct"]:
                    choice = best
            if len(self.shadow) < CFG["max_shadow"]:
                self.shadow[m] = {"t0": c["t0"], "path": [(c["t0"], c["p0"])], "x": x, "symbol": c["symbol"],
                                  "pred": pred, "choice": choice, "last_px": now()}
            if not choice:
                continue
            open_n = len(self.st["positions"]) + len(self.armed)
            if open_n >= CFG["max_open"]:
                log(f"SKIP {c['symbol']}: wanted {choice} (pred {pred[choice]:+.0f}%) but max open reached")
                continue
            note = f"predicted {pred[choice]:+.0f}% with {choice} (model trained on {self.model.n} coins)"
            if choice.startswith("now"):
                q = self.price_cache.get(m)
                if q:
                    self.open_pos(m, c["symbol"], q["price"], choice, note)
            else:
                self.armed[m] = {"symbol": c["symbol"], "policy": choice, "t0": now(), "dw": DipWatch(c["p0"]),
                                 "note": note}
                log(f"ARMED {c['symbol']} {m}: {note}; waiting for dip")

    # ---------- live trading
    def open_pos(self, m, symbol, price, policy, note):
        self.st["positions"].append({"mint": m, "symbol": symbol, "policy": policy, "entry": price, "peak": price,
                                     "last": price, "t": now(), "note": note})
        log(f"BUY {symbol} {m} [{policy}] - {note}")

    def manage(self, px):
        for m, a in list(self.armed.items()):
            q = px.get(m)
            if now() - a["t0"] > CFG["dip"]["wait_min"] * 60:
                del self.armed[m]
                log(f"CANCEL {a['symbol']}: no dip in time")
                continue
            if not q:
                continue
            s = a["dw"].step(q["price"])
            if s == "cancel":
                del self.armed[m]
                log(f"CANCEL {a['symbol']}: dumped instead of dipping")
            elif s == "buy" and len(self.st["positions"]) < CFG["max_open"]:
                del self.armed[m]
                self.open_pos(m, a["symbol"], q["price"], a["policy"], a["note"] + "; bought the dip")
        keep = []
        for p in self.st["positions"]:
            q = px.get(p["mint"])
            if q:
                p["last"] = q["price"]
                p["peak"] = max(p["peak"], q["price"])
            held = (now() - p["t"]) / 60
            reason = exit_hit(EXITS[p["policy"].split("+")[1]], p["entry"], p["peak"], p["last"], held)
            if not q and held > 10:
                p["last"], reason = 0.0, "no price for 10 min (dead)"
            if not reason:
                keep.append(p)
                continue
            pnl = pnl_pct(p["entry"], p["last"])
            self.st["closed"].append({"symbol": p["symbol"], "mint": p["mint"], "policy": p["policy"], "pnl_pct": round(pnl, 1),
                                      "pnl_usd": round(pnl * CFG["stake_usd"] / 100, 3), "reason": reason,
                                      "peak_x": round(p["peak"] / p["entry"], 2), "t": iso(now()), "note": p["note"]})
            log(f"SELL {p['symbol']} [{p['policy']}] {reason}: {pnl:+.0f}% ({pnl * CFG['stake_usd'] / 100:+.2f} USD)")
        self.st["positions"] = keep

    # ---------- labels
    def follow(self, px):
        for m, s in list(self.shadow.items()):
            q = px.get(m)
            if q:
                s["path"].append((now(), q["price"]))
                s["last_px"] = now()
            dead = now() - s["last_px"] > 600
            if now() - s["t0"] < CFG["follow_min"] * 60 and not dead:
                continue
            path = s["path"] + ([(now(), 0.0)] if dead else [])
            y = {pol: round(simulate(path, pol), 2) for pol in POLICIES}
            sample = {"t": iso(s["t0"]), "mint": m, "symbol": s["symbol"], "x": s["x"], "y": y,
                      "pred": {k: round(v, 1) for k, v in s["pred"].items()} if s["pred"] else None,
                      "choice": s["choice"]}
            if s["choice"]:
                self.st["wf"].append({"t": sample["t"], "symbol": s["symbol"], "policy": s["choice"],
                                      "pred": round(s["pred"][s["choice"]], 1), "actual": y[s["choice"]]})
            with open(P("samples.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(sample) + "\n")
            self.samples.append(sample)
            del self.shadow[m]
            self.model.fit(self.samples)
            best = max(y, key=y.get)
            log(f"LEARNED {s['symbol']}: best policy {best} {y[best]:+.0f}%, now+trail {y['now+trail']:+.0f}%, "
                f"dip+tp1.5 {y['dip+tp1.5']:+.0f}%  (samples {len(self.samples)})")

    # ---------- report
    def report(self):
        L = [f"SELF-LEARNING picker report  (generated {iso(now())})",
             f"Running since {iso(self.st['started'])}  |  paper only, ${CFG['stake_usd']} per trade, fees+slippage included",
             f"Coins studied: {len(self.samples)}  |  being followed now: {len(self.shadow)}  |  "
             "model " + ("ACTIVE" if self.model.n >= CFG["min_samples"] else
                         "warming up (%d/%d coins)" % (self.model.n, CFG["min_samples"])), ""]
        cl = self.st["closed"]
        if cl:
            pnl = [c["pnl_usd"] for c in cl]
            wins = sum(v > 0 for v in pnl)
            L.append(f"LIVE paper trades: {len(cl)} | wins {wins} ({100 * wins / len(cl):.0f}%) | P&L {sum(pnl):+.2f} USD on "
                     f"{CFG['stake_usd'] * len(cl):.2f} ({100 * sum(pnl) / (CFG['stake_usd'] * len(cl)):+.1f}%)")
            for c in cl[-8:]:
                L.append(f"  {c['symbol']:<12} {c['policy']:<14} {c['pnl_pct']:+6.0f}%  peak {c['peak_x']}x  {c['reason']}")
        else:
            L.append("LIVE paper trades: none yet" + ("" if self.model.n >= CFG["min_samples"] else " (still learning)"))
        L.append(f"Open: {len(self.st['positions'])}, waiting for dip: {len(self.armed)}")
        wf = self.st["wf"]
        if wf:
            act = [w["actual"] for w in wf]
            L += ["", f"Honest scorecard (predicted before the result was known): {len(wf)} calls, "
                      f"average predicted {sum(w['pred'] for w in wf) / len(wf):+.1f}%, actual {sum(act) / len(act):+.1f}% per trade",
                  f"  last 10 calls actual average: {sum(act[-10:]) / len(act[-10:]):+.1f}%"]
        if self.samples:
            n = len(self.samples)
            L += ["", f"What each policy would have made per coin, averaged over all {n} coins studied (after fees):"]
            avg = {pol: sum(s["y"][pol] for s in self.samples) / n for pol in POLICIES}
            for pol in sorted(POLICIES, key=lambda p: -avg[p]):
                traded = [s["y"][pol] for s in self.samples if s["y"][pol] != 0]
                wr = sum(v > 0 for v in traded) / len(traded) * 100 if traded else 0
                L.append(f"  {pol:<15} {avg[pol]:+6.1f}%   (entered {len(traded)}, win rate {wr:.0f}%)")
        if self.model.w:
            best = max(POLICIES, key=lambda p: sum(s["y"][p] for s in self.samples))
            w = self.model.w[best][1:]
            top = sorted(range(len(FEATURES)), key=lambda j: -abs(w[j]))[:5]
            L += ["", f"What it has learned so far (for {best}; + means more profit, - means less):"]
            for j in top:
                L.append(f"  higher {PLAIN[FEATURES[j]]:<28} {'+' if w[j] > 0 else '-'}{abs(w[j]):.1f}% per typical step")
        text = "\n".join(L) + "\n"
        open(P("summary.txt"), "w", encoding="utf-8").write(text)
        return text

    def run(self):
        end = self.st["started"] + CFG["run_days"] * 86400
        log(f"start; {len(self.samples)} samples loaded; ends {iso(end)}")
        feed = wsfeed.Feed(self.on_feed, log=log).start()
        feed.subscribe_new()
        last = collections.defaultdict(float)
        self.price_cache = {}
        while now() < end or self.st["positions"]:
            try:
                t = now()
                if t - last["uni"] >= 5 and t < end:
                    self.poll_universe()
                    last["uni"] = t
                tracked = set(self.shadow) | set(self.armed) | set(self.pending) | {p["mint"] for p in self.st["positions"]}
                px = {}
                if tracked:
                    try:
                        px = onchain.prices(tracked)
                    except Exception as e:
                        log(f"price read failed: {e}")
                self.price_cache = px
                if t < end:
                    self.decide()
                self.manage(px)
                self.follow(px)
                self.save()
                if t - last["rep"] >= 300:
                    live = set(self.universe) | tracked
                    for m in [m for m in self.hist if m not in live]:
                        del self.hist[m]
                    self.report()
                    log(f"heartbeat: universe {len(self.universe)}, following {len(self.shadow)}, samples {len(self.samples)}, "
                        f"feed {'up' if feed.connected else 'DOWN'}")
                    last["rep"] = t
            except Exception as e:
                log(f"loop error: {e!r}")
            time.sleep(2)
        self.report()
        log("finished")


if __name__ == "__main__":
    b = Learner()
    print(b.report()) if "--report" in sys.argv else b.run()
