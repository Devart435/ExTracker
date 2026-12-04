#!/usr/bin/env python3
"""
ExTracker Parser v2
-------------------
* сам находит 50 самых богатых и активных китов в TON и 50 в Solana (по реальным свапам за 7 дней);
* следит ТОЛЬКО за сделками (свапы/покупки/продажи на DEX), переводы и прочее игнорируются;
* правильно определяет сторону: BUY = кит купил токен, SELL = кит продал токен;
* пишет сделки в Supabase (whale_transactions), китов - в tracked_whales;
* Solana: webhook Helius (создаётся/обновляется автоматически) + страховочный опрос;
* TON: опрос TonAPI;
* /health, /whales, /recent - диагностика.

ENV (Render):
  SUPABASE_URL, SUPABASE_KEY (service_role), HELIUS_API_KEY, TONAPI_KEY, BOT_TOKEN
  необязательно: MIN_SWAP_USD=1000, WHALES_PER_NETWORK=50, FORCE_DISCOVER=1,
                 DISCOVER_EVERY_H=72, SOL_POLL_SEC=300, ADMIN_KEY, HELIUS_WEBHOOK_SECRET,
                 MIN_VOL7_USD=5000, MIN_SWAPS7=3, MAX_SWAPS_24H=100
"""
import asyncio
import base64
import json
import math
import os
import struct
import sys
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

import aiohttp
from aiohttp import web

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

# ============================ CONFIG ============================
def env(name, default=""):
    return (os.getenv(name) or default).strip()

HELIUS_API_KEY = env("HELIUS_API_KEY")
TONAPI_KEY = env("TONAPI_KEY")
BOT_TOKEN = env("BOT_TOKEN")
SUPABASE_URL = env("SUPABASE_URL").rstrip("/").replace("/rest/v1", "")
SUPABASE_KEY = env("SUPABASE_KEY")
MIN_SWAP_USD = float(env("MIN_SWAP_USD", "1000"))
WHALES_PER_NETWORK = int(env("WHALES_PER_NETWORK", "50"))
DISCOVER_EVERY_H = float(env("DISCOVER_EVERY_H", "72"))
FORCE_DISCOVER = env("FORCE_DISCOVER") == "1"
SOL_POLL_SEC = int(env("SOL_POLL_SEC", "300"))
MIN_VOL7_USD = float(env("MIN_VOL7_USD", "5000"))
MIN_SWAPS7 = int(env("MIN_SWAPS7", "3"))
MAX_SWAPS_24H = int(env("MAX_SWAPS_24H", "100"))
ADMIN_KEY = env("ADMIN_KEY")
WEBHOOK_SECRET = env("HELIUS_WEBHOOK_SECRET")
EXTERNAL_URL = (env("WEBHOOK_BASE_URL") or env("RENDER_EXTERNAL_URL")).rstrip("/")

WSOL = "So11111111111111111111111111111111111111112"
SOL_STABLES = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
}
SYSTEM_PROGRAM = "11111111111111111111111111111111"
TON_STABLE_SYMBOLS = {"USDT", "USD₮", "USDC", "jUSDT", "jUSDC"}
TON_USDT_MASTER = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"

SOL_SEED_MINTS = [
    "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm",  # WIF
    "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",  # BONK
    "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr",  # POPCAT
    "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",   # JUP
    "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3",  # PYTH
    "jtojtomepa8beP8AuQc6eXt5FriJwfFMwQx2v2f9mCL",   # JTO
    "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R",  # RAY
    "MEW1gQWJ3nEXg2qgERiKu7FAFj79PHvQVREQUzScPP5",   # MEW
    "ukHH6c7mMyiWCf1b9pnWe25TSpkDDt3H5pQZgZ74J82",   # BOME
    "6p6xgHyF7AeE6TZkSmFsko444wqoP15icUSqi2jfGiPN",  # TRUMP
    "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump",  # FARTCOIN
    "2zMMhcVQEXDtdE6vsFS7S7D5oUodfJHE8vd1gnBouauv",  # PENGU
]

# ============================ STATE ============================
session = None
SOLANA_WHALES = []          # base58 адреса
TON_WHALES = []             # user-friendly адреса
TON_RAW = {}                # friendly -> raw
price_cache = {"TON": 0.0, "SOL": 0.0, "last_update": 0.0}
seen_tx = deque(maxlen=20000)
seen_tx_set = set()
token_cache = {}
recent = deque(maxlen=50)
metrics = {"solana_events": 0, "solana_saved": 0, "ton_events": 0, "ton_saved": 0, "errors": 0,
           "started_at": datetime.now(timezone.utc).isoformat(), "last_discovery": None, "discovering": False,
           "last_save": None}


def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def is_seen(k):
    return k in seen_tx_set


def mark_seen(k):
    if k in seen_tx_set:
        return
    if len(seen_tx) == seen_tx.maxlen:
        seen_tx_set.discard(seen_tx[0])
    seen_tx.append(k)
    seen_tx_set.add(k)


# ============================ HTTP ============================
class Limiter:
    def __init__(self, interval):
        self.interval, self.t, self.lock = interval, 0.0, None

    async def wait(self):
        if self.lock is None:
            self.lock = asyncio.Lock()
        async with self.lock:
            d = self.t + self.interval - time.monotonic()
            if d > 0:
                await asyncio.sleep(d)
            self.t = time.monotonic()


TON_LIM = Limiter(1.1)
HEL_LIM = Limiter(0.15)


async def http_json(method, url, headers=None, params=None, body=None, limiter=None, retries=3, timeout=25, quiet=False):
    for attempt in range(retries):
        try:
            if limiter:
                await limiter.wait()
            async with session.request(method, url, headers=headers, params=params, json=body,
                                       timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status == 429:
                    await asyncio.sleep(2 + 3 * attempt)
                    continue
                if r.status >= 500:
                    await asyncio.sleep(1 + attempt)
                    continue
                if r.status in (200, 201):
                    return await r.json(content_type=None)
                if not quiet:
                    log(f"⚠️ {method} {url.split('?')[0][:80]} -> HTTP {r.status}: {(await r.text())[:160]}")
                return None
        except Exception as e:
            if attempt == retries - 1 and not quiet:
                log(f"⚠️ {method} {url.split('?')[0][:80]} error: {e}")
            await asyncio.sleep(1 + attempt)
    return None


async def tonapi(path, params=None):
    h = {"Accept": "application/json"}
    if TONAPI_KEY:
        h["Authorization"] = f"Bearer {TONAPI_KEY}"
    return await http_json("GET", f"https://tonapi.io{path}", headers=h, params=params, limiter=TON_LIM)


async def helius(path, params=None):
    p = dict(params or {})
    p["api-key"] = HELIUS_API_KEY
    return await http_json("GET", f"https://api.helius.xyz{path}", params=p, limiter=HEL_LIM)


async def helius_rpc(method, params):
    r = await http_json("POST", f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}",
                        body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, limiter=HEL_LIM)
    return (r or {}).get("result")


# ============================ SUPABASE ============================
def sb_headers(extra=None):
    h = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json"}
    h.update(extra or {})
    return h


async def sb_get(table, params):
    return await http_json("GET", f"{SUPABASE_URL}/rest/v1/{table}", headers=sb_headers(), params=params, quiet=True)


async def sb_write(method, table, rows=None, params=None, prefer="return=minimal"):
    try:
        async with session.request(method, f"{SUPABASE_URL}/rest/v1/{table}", headers=sb_headers({"Prefer": prefer}),
                                   params=params, json=rows, timeout=aiohttp.ClientTimeout(total=30)) as r:
            return r.status, (await r.text())[:300]
    except Exception as e:
        return 0, str(e)


# ============================ PRICES ============================
async def update_prices(force=False):
    if not force and time.time() - price_cache["last_update"] < 60:
        return
    got = False
    d = await http_json("GET", "https://www.okx.com/api/v5/market/tickers", params={"instType": "SPOT"}, quiet=True)
    if d and d.get("code") == "0":
        for t in d.get("data", []):
            if t.get("instId") == "TON-USDT":
                price_cache["TON"] = float(t["last"]); got = True
            elif t.get("instId") == "SOL-USDT":
                price_cache["SOL"] = float(t["last"]); got = True
    if not price_cache["TON"] or not price_cache["SOL"]:
        for sym, k in (("TONUSDT", "TON"), ("SOLUSDT", "SOL")):
            b = await http_json("GET", "https://api.binance.com/api/v3/ticker/price", params={"symbol": sym}, quiet=True)
            if b and b.get("price"):
                price_cache[k] = float(b["price"]); got = True
    if not price_cache["TON"] or not price_cache["SOL"]:
        cg = await http_json("GET", "https://api.coingecko.com/api/v3/simple/price",
                             params={"ids": "the-open-network,solana", "vs_currencies": "usd"}, quiet=True)
        if cg:
            price_cache["TON"] = price_cache["TON"] or float((cg.get("the-open-network") or {}).get("usd", 0))
            price_cache["SOL"] = price_cache["SOL"] or float((cg.get("solana") or {}).get("usd", 0))
            got = True
    if got:
        price_cache["last_update"] = time.time()
        log(f"💰 Цены: TON=${price_cache['TON']:.3f}, SOL=${price_cache['SOL']:.2f}")
    else:
        metrics["errors"] += 1
        log("⚠️ не удалось получить цены TON/SOL")


# ============================ TON ADDRESSES ============================
def crc16_xmodem(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def to_raw(addr: str) -> str:
    """любой формат TON-адреса -> raw '0:hex' (нижний регистр)"""
    addr = (addr or "").strip()
    if not addr:
        return ""
    if ":" in addr:
        wc, h = addr.split(":", 1)
        return f"{int(wc)}:{h.lower()}"
    try:
        s = addr.replace("-", "+").replace("_", "/")
        b = base64.b64decode(s + "=" * (-len(s) % 4))
        if len(b) == 36:
            wc = struct.unpack("b", b[1:2])[0]
            return f"{wc}:{b[2:34].hex()}"
    except Exception:
        pass
    return addr


def to_friendly(raw: str, bounceable=False) -> str:
    try:
        wc, h = raw.split(":", 1)
        data = bytes([0x11 if bounceable else 0x51, int(wc) & 0xFF]) + bytes.fromhex(h)
        data += crc16_xmodem(data).to_bytes(2, "big")
        return base64.urlsafe_b64encode(data).decode()
    except Exception:
        return raw


# ============================ TON: парсинг свапов ============================
def _ton_is_stable(m):
    return bool(m) and (m.get("symbol") in TON_STABLE_SYMBOLS)


def _ton_units(amount, master):
    try:
        return int(amount or 0) / (10 ** int((master or {}).get("decimals", 9)))
    except Exception:
        return 0.0


def ton_event_trades(event, wallet_raw=None, ton_price=None):
    """Возвращает список сделок кита из события TonAPI. Только JettonSwap.
    BUY  = кит купил токен (отдал TON/стейбл), SELL = кит продал токен (получил TON/стейбл)."""
    out = []
    if not event or event.get("in_progress"):
        return out
    ton_price = ton_price or price_cache["TON"]
    eid, ts, idx = event.get("event_id", ""), event.get("timestamp") or int(time.time()), 0
    for a in event.get("actions", []):
        if a.get("type") != "JettonSwap" or a.get("status", "ok") != "ok":
            continue
        sw = a.get("JettonSwap") or {}
        if wallet_raw:
            uw = (sw.get("user_wallet") or {}).get("address", "")
            if to_raw(uw) != wallet_raw:
                continue
        ton_in = int(sw.get("ton_in") or 0)      # сколько TON кит ОТДАЛ
        ton_out = int(sw.get("ton_out") or 0)    # сколько TON кит ПОЛУЧИЛ
        jin, jout = sw.get("jetton_master_in"), sw.get("jetton_master_out")
        trade = None
        if ton_in > 0 and jout:
            usd = ton_in / 1e9 * ton_price
            if _ton_is_stable(jout):
                trade = ("SELL", "TON", "", usd)                       # TON -> стейбл: кит продал TON
            else:
                trade = ("BUY", jout, None, usd)                       # TON -> токен: кит купил токен
        elif ton_out > 0 and jin:
            usd = ton_out / 1e9 * ton_price
            if _ton_is_stable(jin):
                trade = ("BUY", "TON", "", usd)                        # стейбл -> TON: кит купил TON
            else:
                trade = ("SELL", jin, None, usd)                       # токен -> TON: кит продал токен
        elif jin and jout:
            if _ton_is_stable(jin) and not _ton_is_stable(jout):
                trade = ("BUY", jout, None, _ton_units(sw.get("amount_in"), jin))
            elif _ton_is_stable(jout) and not _ton_is_stable(jin):
                trade = ("SELL", jin, None, _ton_units(sw.get("amount_out"), jout))
        if not trade:
            continue
        action, tok, ca, usd = trade
        if isinstance(tok, dict):
            symbol = tok.get("symbol") or tok.get("name") or "UNKNOWN"
            ca = to_friendly(to_raw(tok.get("address", "")), bounceable=True) if tok.get("address") else ""
        else:
            symbol = tok
        out.append({"action": action, "token": str(symbol)[:24], "ca": ca or "", "usd": float(usd), "network": "TON",
                    "tx_hash": eid if idx == 0 else f"{eid}:{idx}", "ts": int(ts)})
        idx += 1
    return out


# ============================ SOLANA: парсинг свапов ============================
def sol_swap_trade(tx, wallet, sol_price=None):
    """Возвращает сделку кита из enhanced-транзакции Helius (только SWAP) или None."""
    if not tx or tx.get("transactionError"):
        return None
    if tx.get("type") != "SWAP":
        return None
    sol_price = sol_price or price_cache["SOL"]
    tok = defaultdict(float)
    for tr in tx.get("tokenTransfers") or []:
        m, amt = tr.get("mint"), tr.get("tokenAmount") or 0
        if not m:
            continue
        if tr.get("toUserAccount") == wallet:
            tok[m] += float(amt)
        if tr.get("fromUserAccount") == wallet:
            tok[m] -= float(amt)
    native = 0.0
    for acc in tx.get("accountData") or []:
        if acc.get("account") == wallet:
            native = (acc.get("nativeBalanceChange") or 0) / 1e9
            break
    if tx.get("feePayer") == wallet:
        native += (tx.get("fee") or 0) / 1e9          # убираем комиссию, она не часть сделки
    quote_sol = native + tok.get(WSOL, 0.0)
    stable_net = sum(tok.get(m, 0.0) for m in SOL_STABLES)
    quote_usd = quote_sol * sol_price + stable_net     # <0 если кит заплатил, >0 если получил
    others = {m: d for m, d in tok.items() if m != WSOL and m not in SOL_STABLES and abs(d) > 0}
    if len(others) != 1:
        return None
    mint, delta = next(iter(others.items()))
    if delta > 0 and quote_usd < 0:
        action, usd = "BUY", -quote_usd
    elif delta < 0 and quote_usd > 0:
        action, usd = "SELL", quote_usd
    else:
        return None
    return {"action": action, "mint": mint, "usd": float(usd), "network": "Solana",
            "tx_hash": tx.get("signature", ""), "ts": int(tx.get("timestamp") or time.time())}


async def get_token_ticker(mint):
    c = token_cache.get(mint)
    if c and time.time() - c["ts"] < 6 * 3600:
        return c["symbol"]
    d = await http_json("GET", f"https://api.dexscreener.com/latest/dex/tokens/{mint}", quiet=True, retries=2)
    sym = None
    try:
        pairs = (d or {}).get("pairs") or []
        pairs = [p for p in pairs if (p.get("baseToken") or {}).get("address") == mint] or pairs
        if pairs:
            sym = (pairs[0].get("baseToken") or {}).get("symbol")
    except Exception:
        pass
    sym = sym or (mint[:4] + "…" + mint[-3:])
    token_cache[mint] = {"symbol": sym, "ts": time.time()}
    return sym


# ============================ СОХРАНЕНИЕ / АЛЕРТЫ ============================
async def save_trade(t, wallet):
    """t: {action, token, ca, usd, network, tx_hash, ts}"""
    if t["usd"] < MIN_SWAP_USD or not t.get("tx_hash"):
        return False
    key = t["tx_hash"]
    if is_seen(key):
        return False
    mark_seen(key)
    row = {"wallet": wallet, "action": t["action"], "amount": round(t["usd"], 2), "token": t["token"],
           "network": t["network"], "tx_hash": key, "contract_address": t.get("ca", ""),
           "created_at": datetime.fromtimestamp(t["ts"], timezone.utc).isoformat()}
    st, txt = await sb_write("POST", "whale_transactions", row, {"on_conflict": "tx_hash"}, "resolution=ignore-duplicates,return=minimal")
    if st == 400 and "42P10" in txt:        # нет unique-индекса -> пишем без on_conflict
        st, txt = await sb_write("POST", "whale_transactions", row)
    if st in (200, 201, 204):
        metrics["solana_saved" if t["network"] == "Solana" else "ton_saved"] += 1
        metrics["last_save"] = datetime.now(timezone.utc).isoformat()
        recent.appendleft({**row})
        log(f"✅ {t['network']} {wallet[:6]}… {t['action']} {t['token']} ${t['usd']:,.0f}")
        asyncio.create_task(send_alert(t["action"], wallet, t["usd"], t["token"], t["network"]))
        return True
    if st == 409:
        return False
    metrics["errors"] += 1
    log(f"⚠️ save HTTP {st}: {txt}")
    return False


_alert_sem = None


async def send_alert(action, wallet, amount, token, network):
    global _alert_sem
    if not BOT_TOKEN:
        return
    if _alert_sem is None:
        _alert_sem = asyncio.Semaphore(20)
    emoji, verb = ("🟢", "КУПИЛ") if action == "BUY" else ("🔴", "ПРОДАЛ")
    text = (f"{emoji} <b>КИТ {verb}</b>\n\nТокен: ${token}\nСеть: {network}\nСумма: ${amount:,.0f}\n"
            f"Кошелёк: <code>{wallet[:6]}…{wallet[-4:]}</code>")
    users, off = [], 0
    while True:
        chunk = await http_json("GET", f"{SUPABASE_URL}/rest/v1/users", headers=sb_headers(), quiet=True,
                                params={"is_active": "eq.true", "min_amount": f"lte.{amount}", "max_amount": f"gte.{amount}",
                                        "select": "chat_id", "limit": 1000, "offset": off})
        if not chunk:
            break
        users.extend(chunk)
        if len(chunk) < 1000:
            break
        off += 1000

    async def one(cid):
        async with _alert_sem:
            try:
                await session.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                   json={"chat_id": cid, "text": text, "parse_mode": "HTML"})
            except Exception as e:
                log(f"⚠️ alert {cid}: {e}")
    await asyncio.gather(*[one(u["chat_id"]) for u in users if u.get("chat_id")])


# ============================ КИТЫ В БД ============================
async def load_whales_from_db():
    global SOLANA_WHALES, TON_WHALES, TON_RAW
    d = await sb_get("tracked_whales", {"select": "address,network", "limit": 1000})
    if d is None:
        log("⚠️ не удалось прочитать tracked_whales")
        return
    SOLANA_WHALES = sorted({w["address"] for w in d if w.get("network") == "Solana"})
    TON_WHALES = sorted({w["address"] for w in d if w.get("network") == "TON"})
    TON_RAW = {a: to_raw(a) for a in TON_WHALES}
    log(f"✅ Киты в базе: {len(SOLANA_WHALES)} Solana, {len(TON_WHALES)} TON")


async def seed_seen():
    d = await sb_get("whale_transactions", {"select": "tx_hash", "order": "created_at.desc", "limit": 5000})
    for r in d or []:
        if r.get("tx_hash"):
            mark_seen(r["tx_hash"])
    log(f"🧠 Загружено {len(seen_tx_set)} уже известных tx")


async def store_whales(network, ranked):
    """ranked: [{address, score, vol7, n7, bal}] - перезаписывает китов этой сети"""
    rows = [{"address": w["address"], "network": network, "name": f"Whale #{i + 1}", "score": round(w["score"], 2),
             "volume_7d": round(w["vol7"], 2), "swaps_7d": w["n7"], "balance_usd": round(w["bal"], 2),
             "updated_at": datetime.now(timezone.utc).isoformat()} for i, w in enumerate(ranked)]
    if not rows:
        return
    await sb_write("DELETE", "tracked_whales", params={"network": f"eq.{network}"})
    st, txt = await sb_write("POST", "tracked_whales", rows)
    if st not in (200, 201, 204):       # колонок score/volume_7d может не быть - пишем минимум
        slim = [{"address": r["address"], "network": network, "name": r["name"]} for r in rows]
        st, txt = await sb_write("POST", "tracked_whales", slim)
    log(f"💾 tracked_whales[{network}] = {len(rows)} (HTTP {st})")


# ============================ ПОИСК КИТОВ: TON ============================
def ton_stats(events, wallet_raw, now=None):
    now = now or time.time()
    n7 = n24 = 0
    vol7 = 0.0
    for ev in events or []:
        for t in ton_event_trades(ev, wallet_raw):
            if now - t["ts"] <= 7 * 86400:
                n7 += 1; vol7 += t["usd"]
            if now - t["ts"] <= 86400:
                n24 += 1
    return n7, n24, vol7


def rank_whales(cands):
    ok = [c for c in cands if c["n7"] >= MIN_SWAPS7 and c["vol7"] >= MIN_VOL7_USD and c["n24"] <= MAX_SWAPS_24H]
    for c in ok:
        c["score"] = c["vol7"] + 0.3 * c["bal"]
    ok.sort(key=lambda c: c["score"], reverse=True)
    return ok[:WHALES_PER_NETWORK]


async def discover_ton():
    log("🔎 TON: ищу китов…")
    jettons = await tonapi("/v2/jettons", {"limit": 100, "offset": 0})
    masters = [TON_USDT_MASTER]
    for j in sorted((jettons or {}).get("jettons", []), key=lambda x: x.get("holders_count", 0), reverse=True):
        meta = j.get("metadata") or {}
        if j.get("verification") == "blacklist" or not meta.get("address") or meta.get("symbol") in TON_STABLE_SYMBOLS:
            continue
        masters.append(meta["address"])
        if len(masters) >= 16:
            break
    cands = {}
    for m in masters:
        h = await tonapi(f"/v2/jettons/{m}/holders", {"limit": 100, "offset": 0})
        for it in (h or {}).get("addresses", []):
            ow = it.get("owner") or {}
            if not ow.get("is_wallet") or ow.get("name") or ow.get("is_scam"):
                continue
            raw = to_raw(ow.get("address", ""))
            if not raw:
                continue
            c = cands.setdefault(raw, {"hits": 0, "usdt": 0.0})
            c["hits"] += 1
            if m == TON_USDT_MASTER:
                c["usdt"] = max(c["usdt"], int(it.get("balance") or 0) / 1e6)
    order = sorted(cands.items(), key=lambda kv: (kv[1]["hits"], kv[1]["usdt"]), reverse=True)[:240]
    log(f"🔎 TON: кандидатов {len(order)}")
    await update_prices(True)
    good, done = [], 0
    for raw, info in order:
        ev = await tonapi(f"/v2/accounts/{raw}/events", {"limit": 100, "subject_only": "true", "start_date": int(time.time() - 7 * 86400)})
        n7, n24, vol7 = ton_stats((ev or {}).get("events"), raw)
        done += 1
        if n7 >= MIN_SWAPS7 and vol7 >= MIN_VOL7_USD and n24 <= MAX_SWAPS_24H:
            acc = await tonapi(f"/v2/accounts/{raw}")
            bal = int((acc or {}).get("balance") or 0) / 1e9 * price_cache["TON"] + info["usdt"]
            good.append({"address": to_friendly(raw), "raw": raw, "n7": n7, "n24": n24, "vol7": vol7, "bal": bal})
        if done % 25 == 0 and len(good) >= 10:     # промежуточное сохранение: слежка стартует раньше
            ranked = rank_whales(good)
            await store_whales("TON", ranked); await load_whales_from_db()
            log(f"🔎 TON: проверено {done}/{len(order)}, подходящих {len(good)}")
    ranked = rank_whales(good)
    await store_whales("TON", ranked)
    return ranked


# ============================ ПОИСК КИТОВ: SOLANA ============================
async def sol_candidate_mints():
    mints = list(SOL_SEED_MINTS)
    for url in ("https://api.dexscreener.com/token-boosts/top/v1", "https://api.dexscreener.com/token-profiles/latest/v1"):
        d = await http_json("GET", url, quiet=True, retries=2)
        for it in (d if isinstance(d, list) else [])[:25]:
            if it.get("chainId") == "solana" and it.get("tokenAddress") and it["tokenAddress"] not in mints:
                mints.append(it["tokenAddress"])
    return mints[:40]


async def discover_solana():
    log("🔎 Solana: ищу китов…")
    if not HELIUS_API_KEY:
        log("⚠️ нет HELIUS_API_KEY"); return []
    owners = defaultdict(int)
    for mint in await sol_candidate_mints():
        res = await helius_rpc("getTokenLargestAccounts", [mint])
        accs = [x["address"] for x in (res or {}).get("value", [])][:20]
        if not accs:
            continue
        info = await helius_rpc("getMultipleAccounts", [accs, {"encoding": "jsonParsed"}])
        for a in (info or {}).get("value", []) or []:
            try:
                o = a["data"]["parsed"]["info"]["owner"]
                owners[o] += 1
            except Exception:
                pass
    lst = list(owners)
    wallets = {}
    for i in range(0, len(lst), 100):          # оставляем только настоящие кошельки (не пулы/программы)
        chunk = lst[i:i + 100]
        info = await helius_rpc("getMultipleAccounts", [chunk, {"encoding": "base64"}])
        for addr, a in zip(chunk, (info or {}).get("value", []) or []):
            if a and a.get("owner") == SYSTEM_PROGRAM and (a.get("lamports") or 0) >= 100_000_000:
                wallets[addr] = a["lamports"] / 1e9
    order = sorted(wallets, key=lambda w: (owners[w], wallets[w]), reverse=True)[:240]
    log(f"🔎 Solana: кандидатов {len(order)}")
    await update_prices(True)
    good, done, now = [], 0, time.time()
    for w in order:
        txs = await helius(f"/v0/addresses/{w}/transactions", {"type": "SWAP", "limit": 100})
        n7 = n24 = 0; vol7 = 0.0
        for tx in txs or []:
            t = sol_swap_trade(tx, w)
            if not t:
                continue
            if now - t["ts"] <= 7 * 86400:
                n7 += 1; vol7 += t["usd"]
            if now - t["ts"] <= 86400:
                n24 += 1
        done += 1
        if n7 >= MIN_SWAPS7 and vol7 >= MIN_VOL7_USD and n24 <= MAX_SWAPS_24H:
            good.append({"address": w, "n7": n7, "n24": n24, "vol7": vol7, "bal": wallets[w] * price_cache["SOL"]})
        if done % 25 == 0 and len(good) >= 10:
            await store_whales("Solana", rank_whales(good)); await load_whales_from_db(); await sync_helius_webhook()
            log(f"🔎 Solana: проверено {done}/{len(order)}, подходящих {len(good)}")
    ranked = rank_whales(good)
    await store_whales("Solana", ranked)
    return ranked


async def discover_all():
    if metrics["discovering"]:
        return
    metrics["discovering"] = True
    try:
        await asyncio.gather(discover_ton(), discover_solana(), return_exceptions=True)
        await load_whales_from_db()
        await sync_helius_webhook()
        metrics["last_discovery"] = datetime.now(timezone.utc).isoformat()
        log("🏁 Поиск китов завершён")
    except Exception as e:
        metrics["errors"] += 1
        log(f"❌ discover: {e}")
    finally:
        metrics["discovering"] = False


# ============================ SOLANA: webhook Helius + опрос ============================
async def sync_helius_webhook():
    if not (HELIUS_API_KEY and EXTERNAL_URL and SOLANA_WHALES):
        if SOLANA_WHALES and not EXTERNAL_URL:
            log("ℹ️ нет WEBHOOK_BASE_URL/RENDER_EXTERNAL_URL - webhook не настраиваю, работает опрос")
        return
    url = f"{EXTERNAL_URL}/helius_webhook"
    base = "https://api.helius.xyz/v0/webhooks"
    lst = await http_json("GET", base, params={"api-key": HELIUS_API_KEY}, quiet=True)
    body = {"webhookURL": url, "transactionTypes": ["SWAP"], "accountAddresses": SOLANA_WHALES, "webhookType": "enhanced"}
    if WEBHOOK_SECRET:
        body["authHeader"] = WEBHOOK_SECRET
    mine = next((w for w in (lst or []) if w.get("webhookURL") == url), None)
    if mine:
        r = await http_json("PUT", f"{base}/{mine['webhookID']}", params={"api-key": HELIUS_API_KEY}, body=body, quiet=True)
        log(f"🔗 Helius webhook обновлён ({len(SOLANA_WHALES)} адресов): {'ok' if r else 'ошибка'}")
    else:
        r = await http_json("POST", base, params={"api-key": HELIUS_API_KEY}, body=body, quiet=True)
        log(f"🔗 Helius webhook создан ({len(SOLANA_WHALES)} адресов): {'ok' if r else 'ошибка'}")


async def process_sol_tx(tx, wallet):
    metrics["solana_events"] += 1
    t = sol_swap_trade(tx, wallet)
    if not t:
        return
    t["token"] = await get_token_ticker(t["mint"])
    t["ca"] = t["mint"]
    await save_trade(t, wallet)


async def handle_helius_webhook(request):
    try:
        if WEBHOOK_SECRET and request.headers.get("Authorization") != WEBHOOK_SECRET:
            return web.Response(status=401)
        data = await request.json()
        if not isinstance(data, list):
            return web.Response(status=200)
        await update_prices()
        whales = set(SOLANA_WHALES)
        for tx in data:
            involved = {tx.get("feePayer")} | {a.get("account") for a in tx.get("accountData") or []}
            involved |= {x.get("fromUserAccount") for x in tx.get("tokenTransfers") or []}
            involved |= {x.get("toUserAccount") for x in tx.get("tokenTransfers") or []}
            for w in involved & whales:
                await process_sol_tx(tx, w)
    except Exception as e:
        metrics["errors"] += 1
        log(f"❌ webhook: {e}")
    return web.Response(status=200)


async def sol_poll_loop():
    await asyncio.sleep(30)
    while True:
        if SOLANA_WHALES and HELIUS_API_KEY:
            await update_prices()
            for w in list(SOLANA_WHALES):
                txs = await helius(f"/v0/addresses/{w}/transactions", {"type": "SWAP", "limit": 10})
                for tx in reversed(txs or []):
                    if tx.get("signature") and not is_seen(tx["signature"]):
                        await process_sol_tx(tx, w)
        await asyncio.sleep(SOL_POLL_SEC)


# ============================ TON: опрос ============================
async def ton_listen_loop():
    await update_prices()
    while True:
        if not TON_WHALES:
            await asyncio.sleep(20)
            continue
        await update_prices()
        for wallet in list(TON_WHALES):
            raw = TON_RAW.get(wallet) or to_raw(wallet)
            d = await tonapi(f"/v2/accounts/{raw}/events", {"limit": 10, "subject_only": "true"})
            for ev in reversed((d or {}).get("events", [])):
                metrics["ton_events"] += 1
                if ev.get("event_id") and is_seen(ev["event_id"]):
                    continue
                for t in ton_event_trades(ev, raw):
                    await save_trade(t, wallet)
                if ev.get("event_id") and not ev.get("in_progress"):
                    mark_seen(ev["event_id"])
        await asyncio.sleep(5)


# ============================ WEB ============================
async def handle_health(request):
    return web.json_response({
        "status": "ok", **{k: metrics[k] for k in ("started_at", "last_discovery", "discovering", "last_save", "errors",
                                                   "solana_events", "solana_saved", "ton_events", "ton_saved")},
        "solana_whales": len(SOLANA_WHALES), "ton_whales": len(TON_WHALES), "seen_tx": len(seen_tx_set),
        "price_sol": price_cache["SOL"], "price_ton": price_cache["TON"], "min_swap_usd": MIN_SWAP_USD,
        "helius": bool(HELIUS_API_KEY), "tonapi": bool(TONAPI_KEY), "webhook_url": f"{EXTERNAL_URL}/helius_webhook" if EXTERNAL_URL else None})


async def handle_whales(request):
    return web.json_response({"solana": SOLANA_WHALES, "ton": TON_WHALES})


async def handle_recent(request):
    return web.json_response(list(recent))


async def handle_discover(request):
    if ADMIN_KEY and request.query.get("key") != ADMIN_KEY:
        return web.Response(status=403, text="forbidden")
    asyncio.create_task(discover_all())
    return web.json_response({"started": True})


async def handle_root(request):
    return web.Response(text="ExTracker Parser v2 is running")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_root)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/whales", handle_whales)
    app.router.add_get("/recent", handle_recent)
    app.router.add_get("/discover", handle_discover)
    app.router.add_post("/helius_webhook", handle_helius_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8080))).start()
    log("✅ Веб-сервер: /, /health, /whales, /recent, /discover, /helius_webhook")


async def main():
    global session
    log("🚀 СТАРТ ПАРСЕРА v2")
    for name, val in (("SUPABASE_URL", SUPABASE_URL), ("SUPABASE_KEY", SUPABASE_KEY), ("HELIUS_API_KEY", HELIUS_API_KEY), ("TONAPI_KEY", TONAPI_KEY)):
        if not val:
            log(f"⚠️ не задана переменная {name}")
    log(f"⚙️ MIN_SWAP_USD=${MIN_SWAP_USD:.0f}, китов на сеть: {WHALES_PER_NETWORK}")
    session = aiohttp.ClientSession()
    try:
        await start_web_server()
        await update_prices(True)
        await seed_seen()
        await load_whales_from_db()
        asyncio.create_task(ton_listen_loop())
        asyncio.create_task(sol_poll_loop())
        if FORCE_DISCOVER or len(TON_WHALES) < WHALES_PER_NETWORK or len(SOLANA_WHALES) < WHALES_PER_NETWORK:
            asyncio.create_task(discover_all())
        else:
            await sync_helius_webhook()
        last = time.time()
        while True:
            await asyncio.sleep(60)
            await update_prices()
            await load_whales_from_db()
            if time.time() - last > DISCOVER_EVERY_H * 3600:
                last = time.time()
                asyncio.create_task(discover_all())
    finally:
        if session and not session.closed:
            await session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("⛔ Остановлено вручную")
