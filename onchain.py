"""Read pump.fun coin prices straight from Solana (public RPC), standard library only.

- Before graduation: the coin's bonding-curve account (PDA ["bonding-curve", mint] of the
  pump.fun program). Price = virtual SOL / virtual tokens, same maths as HypedCoin's recorder.
- After graduation: the canonical PumpSwap pool (PDA ["pool", 0u16, pool-authority, mint, WSOL]
  of the PumpSwap program). Price = SOL in the pool's vault / tokens in the pool's vault.
SOL/USD comes from DexScreener once a minute.
"""
import base64
import hashlib
import json
import time
import urllib.request

RPC = "https://api.mainnet-beta.solana.com"
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL = "So11111111111111111111111111111111111111112"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
UA = {"User-Agent": "Mozilla/5.0 (paper-trading research bot)", "Content-Type": "application/json"}

# ------------------------------------------------------------------ base58 / PDA

def b58decode(s):
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def b58encode(b):
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


_P = 2 ** 255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _on_curve(b32):
    """True if 32 bytes decode to a point on ed25519 (PDAs must NOT be)."""
    y = int.from_bytes(b32, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    u, v = (y * y - 1) % _P, (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0:
        return not (b32[31] >> 7)
    return pow(x2, (_P - 1) // 2, _P) == 1


def find_pda(seeds, program):
    prog = b58decode(program)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + prog + b"ProgramDerivedAddress").digest()
        if not _on_curve(h):
            return b58encode(h)
    raise ValueError("no PDA")


_pda_cache = {}


def addresses(mint):
    if mint not in _pda_cache:
        m = b58decode(mint)
        curve = find_pda([b"bonding-curve", m], PUMP)
        authority = find_pda([b"pool-authority", m], PUMP)
        pool = find_pda([b"pool", (0).to_bytes(2, "little"), b58decode(authority), m, b58decode(WSOL)], PUMPSWAP)
        _pda_cache[mint] = (curve, pool)
    return _pda_cache[mint]

# ------------------------------------------------------------------ RPC

def rpc(method, params, timeout=8):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC, data=body, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read())
    if "error" in out:
        raise RuntimeError(out["error"].get("message"))
    return out["result"]


def accounts(keys):
    """{key: bytes or None}, 100 per call."""
    res = {}
    for i in range(0, len(keys), 100):
        chunk = keys[i:i + 100]
        vals = rpc("getMultipleAccounts", [chunk, {"encoding": "base64", "commitment": "confirmed"}])["value"]
        for k, v in zip(chunk, vals):
            res[k] = base64.b64decode(v["data"][0]) if v else None
    return res


_sol = {"usd": None, "t": 0}


def sol_usd():
    if time.time() - _sol["t"] > 60 or _sol["usd"] is None:
        try:
            req = urllib.request.Request("https://api.dexscreener.com/latest/dex/tokens/" + WSOL, headers=UA)
            pairs = json.loads(urllib.request.urlopen(req, timeout=10).read()).get("pairs") or []
            best = max((p for p in pairs if p.get("baseToken", {}).get("address") == WSOL and p.get("priceUsd")),
                       key=lambda p: (p.get("liquidity") or {}).get("usd", 0))
            _sol.update(usd=float(best["priceUsd"]), t=time.time())
        except Exception:
            pass
    return _sol["usd"]

# ------------------------------------------------------------------ prices

def u64(b, o):
    return int.from_bytes(b[o:o + 8], "little")


def prices(mints):
    """{mint: {"price", "mc", "liq", "dex"}} in USD for coins found on chain."""
    mints = list(mints)
    sol = sol_usd()
    if not mints or not sol:
        return {}
    pdas = {m: addresses(m) for m in mints}
    accs = accounts([a for m in mints for a in pdas[m]])
    out, vaults = {}, {}
    for m in mints:
        curve, pool = (accs.get(a) for a in pdas[m])
        if curve and len(curve) >= 49 and not curve[48]:  # still on the bonding curve
            vtok, vsol, supply = u64(curve, 8), u64(curve, 16), u64(curve, 40)
            if vtok:
                px = (vsol / 1e9) / (vtok / 1e6) * sol
                out[m] = {"price": px, "mc": round(px * supply / 1e6), "liq": round(u64(curve, 32) / 1e9 * sol * 2),
                          "dex": "pump-curve"}
        elif pool and len(pool) >= 203:  # graduated: read the pool's two vaults
            vaults[m] = (b58encode(pool[139:171]), b58encode(pool[171:203]))
    if vaults:
        va = accounts([v for pair in vaults.values() for v in pair])
        for m, (bv, qv) in vaults.items():
            b, q = va.get(bv), va.get(qv)
            if b and q and len(b) >= 72 and len(q) >= 72 and u64(b, 64):
                base, quote = u64(b, 64) / 1e6, u64(q, 64) / 1e9
                px = quote / base * sol
                out[m] = {"price": px, "mc": round(px * 1e9), "liq": round(quote * sol * 2), "dex": "pumpswap"}
    return out


if __name__ == "__main__":  # quick check against DexScreener: python onchain.py <mint> [...]
    import sys
    print(json.dumps(prices(sys.argv[1:]), indent=1))
