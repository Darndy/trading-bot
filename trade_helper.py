"""
Trade helper for My Signals  (Bitget USDT futures + Hyperliquid perpetuals)

What it does
- Places REAL orders on your exchange account when the My Signals page (open on THIS computer) asks it to.
- Every trade gets a stop loss on the exchange at the moment it opens, plus the take-profit orders.
- It can move the stop (breakeven / trailing), close part or all of a trade, and close everything at once.

Safety
- Your API keys stay in trade_config.json on this computer. They are never sent to the page or anywhere else
  except the exchange itself.
- It only listens on this computer (127.0.0.1). The page must send the pairing code shown in this window,
  and the request must come from your site's address (allowed_origins in trade_config.json).
- Hard limits in trade_config.json are enforced here, whatever the page asks: max leverage, max position size,
  max open positions, and a stop loss is required on every trade.
- Use exchange keys that can TRADE but NOT WITHDRAW. On Hyperliquid use an API wallet (it can't move funds out).
- Close this window to stop all automatic trading immediately. Open trades keep their stop loss and targets on
  the exchange.
"""
import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0"
PORT = 8788
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "trade_config.json")
LOG_PATH = os.path.join(HERE, "trade_log.txt")

DEFAULT_CONFIG = {
    "pairing_code": "",
    "allowed_origins": ["https://billowing-waterfall-98eb.godonudaniel.workers.dev", "null"],
    "bitget": {"api_key": "", "api_secret": "", "passphrase": ""},
    "hyperliquid": {"account_address": "", "api_wallet_private_key": ""},
    "limits": {"max_leverage": 5, "max_position_usd": 300, "max_open_positions": 3, "margin_mode": "isolated"},
}

_lock = threading.Lock()


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_config():
    if not os.path.exists(CONFIG_PATH):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg["pairing_code"] = secrets.token_hex(4).upper()
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        return cfg, True
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    changed = False
    for k, v in DEFAULT_CONFIG.items():
        if k not in cfg:
            cfg[k] = v
            changed = True
        elif isinstance(v, dict):
            for k2, v2 in v.items():
                if k2 not in cfg[k]:
                    cfg[k][k2] = v2
                    changed = True
    if not cfg.get("pairing_code"):
        cfg["pairing_code"] = secrets.token_hex(4).upper()
        changed = True
    if changed:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    return cfg, False


CFG, CREATED = load_config()


class TradeError(Exception):
    pass


def dec_round(x, places):
    q = 10 ** places
    return math.floor(x * q + 1e-9) / q


def fmt(x, places):
    return f"{x:.{max(0, places)}f}"


# ------------------------------------------------------------------ Bitget (USDT-M futures, API v2)
class Bitget:
    BASE = "https://api.bitget.com"
    PT = "USDT-FUTURES"

    def __init__(self, c):
        self.key, self.secret, self.pp = c.get("api_key", ""), c.get("api_secret", ""), c.get("passphrase", "")
        self.contracts = {}
        self.contracts_at = 0

    def ready(self):
        return bool(self.key and self.secret and self.pp)

    def _req(self, method, path, params=None, body=None, signed=True):
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        data = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"Content-Type": "application/json", "locale": "en-US", "User-Agent": "MySignals-helper"}
        if signed:
            ts = str(int(time.time() * 1000))
            pre = ts + method.upper() + path + q + data
            sig = base64.b64encode(hmac.new(self.secret.encode(), pre.encode(), hashlib.sha256).digest()).decode()
            headers.update({"ACCESS-KEY": self.key, "ACCESS-SIGN": sig, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": self.pp})
        req = urllib.request.Request(self.BASE + path + q, data=data.encode() if data else None, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                j = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                j = json.loads(e.read())
            except Exception:
                raise TradeError(f"Bitget HTTP {e.code}")
        if str(j.get("code")) != "00000":
            raise TradeError(f"Bitget: {j.get('msg') or j.get('code')}")
        return j.get("data")

    def contract(self, sym):
        if time.time() - self.contracts_at > 3600 or sym not in self.contracts:
            for c in self._req("GET", "/api/v2/mix/market/contracts", {"productType": self.PT}, signed=False):
                self.contracts[c["baseCoin"]] = c
            self.contracts_at = time.time()
        if sym not in self.contracts:
            raise TradeError(f"{sym} is not a Bitget USDT futures market")
        return self.contracts[sym]

    def price(self, sym):
        d = self._req("GET", "/api/v2/mix/market/ticker", {"symbol": sym + "USDT", "productType": self.PT}, signed=False)
        return float(d[0]["lastPr"])

    def round_px(self, sym, px):
        c = self.contract(sym)
        places = int(c.get("pricePlace", 4))
        step = float(c.get("priceEndStep", 1) or 1) / (10 ** places)
        return fmt(round(round(px / step) * step, places), places)

    def round_sz(self, sym, sz):
        c = self.contract(sym)
        places = int(c.get("volumePlace", 0))
        mult = float(c.get("sizeMultiplier", 0) or 0)
        if mult > 0:
            sz = math.floor(sz / mult + 1e-9) * mult
        sz = dec_round(sz, places)
        return sz, fmt(sz, places), float(c.get("minTradeNum", 0) or 0)

    def pos_mode(self, sym):
        d = self._req("GET", "/api/v2/mix/account/account", {"symbol": sym + "USDT", "productType": self.PT, "marginCoin": "USDT"})
        return "hedge" if d.get("posMode") == "hedge_mode" else "one_way"

    def account(self):
        d = self._req("GET", "/api/v2/mix/account/accounts", {"productType": self.PT})
        a = next((x for x in d if x.get("marginCoin") == "USDT"), d[0] if d else {})
        eq = float(a.get("usdtEquity") or a.get("accountEquity") or 0)
        return {"equity": eq, "available": float(a.get("crossedMaxAvailable") or a.get("available") or 0)}

    def positions(self):
        d = self._req("GET", "/api/v2/mix/position/all-position", {"productType": self.PT, "marginCoin": "USDT"}) or []
        out = []
        for p in d:
            sz = float(p.get("total") or 0)
            if sz <= 0:
                continue
            out.append({"sym": p["symbol"].replace("USDT", ""), "side": "long" if p.get("holdSide") == "long" else "short", "size": sz,
                        "entry": float(p.get("openPriceAvg") or 0), "upnl": float(p.get("unrealizedPL") or 0), "lev": float(p.get("leverage") or 0),
                        "liq": float(p.get("liquidationPrice") or 0)})
        return out

    def _hold(self, mode, side):
        return ("long" if side == "long" else "short") if mode == "hedge" else ("buy" if side == "long" else "sell")

    def open(self, sym, side, stop, tps, fr, risk_usd, lev, cid, lim):
        mode = self.pos_mode(sym)
        sym_u = sym + "USDT"
        try:
            self._req("POST", "/api/v2/mix/account/set-margin-mode", body={"symbol": sym_u, "productType": self.PT, "marginCoin": "USDT", "marginMode": lim["margin_mode"]})
        except TradeError:
            pass  # already set, or a position is open
        lb = {"symbol": sym_u, "productType": self.PT, "marginCoin": "USDT", "leverage": str(int(lev))}
        if mode == "hedge" and lim["margin_mode"] == "isolated":
            lb["holdSide"] = "long" if side == "long" else "short"
        self._req("POST", "/api/v2/mix/account/set-leverage", body=lb)
        px = self.price(sym)
        d = 1 if side == "long" else -1
        if d * (px - stop) <= 0:
            raise TradeError(f"price {px} is already past the stop {stop}")
        size = risk_usd / abs(px - stop)
        size = min(size, lim["max_position_usd"] / px)
        acct = self.account()
        size = min(size, acct["available"] * lev * 0.9 / px)
        sz, sz_s, min_sz = self.round_sz(sym, size)
        if sz <= 0 or sz < min_sz:
            raise TradeError(f"position too small for {sym} (minimum {min_sz}); raise the risk per trade or the max position size")
        body = {"symbol": sym_u, "productType": self.PT, "marginMode": lim["margin_mode"], "marginCoin": "USDT", "size": sz_s,
                "side": "buy" if side == "long" else "sell", "orderType": "market", "clientOid": cid[:40],
                "presetStopLossPrice": self.round_px(sym, stop)}
        if mode == "hedge":
            body["tradeSide"] = "open"
        o = self._req("POST", "/api/v2/mix/order/place-order", body=body)
        log(f"BITGET OPEN {side} {sym} size {sz_s} ~{px} stop {stop} order {o.get('orderId')}")
        time.sleep(1.0)
        fill = px
        try:
            for p in self.positions():
                if p["sym"] == sym and p["side"] == side:
                    fill = p["entry"] or px
        except TradeError:
            pass
        placed, left = [], sz
        hold = self._hold(mode, side)
        for j, tp in enumerate(tps):
            part = left if j == len(tps) - 1 else sz * fr[j]
            part, part_s, _ = self.round_sz(sym, min(part, left))
            if part <= 0 or part < min_sz:
                continue
            try:
                r = self._req("POST", "/api/v2/mix/order/place-tpsl-order", body={"marginCoin": "USDT", "productType": self.PT, "symbol": sym_u,
                    "planType": "profit_plan", "triggerPrice": self.round_px(sym, tp), "triggerType": "mark_price", "executePrice": "0",
                    "holdSide": hold, "size": part_s})
                placed.append({"tp": j + 1, "price": tp, "size": part, "id": r.get("orderId")})
                left -= part
            except TradeError as e:
                log(f"BITGET TP{j+1} not placed for {sym}: {e}")
        return {"fill": fill, "size": sz, "tps": placed, "pos_mode": mode}

    def _plans(self, sym):
        d = self._req("GET", "/api/v2/mix/order/orders-plan-pending", {"productType": self.PT, "symbol": sym + "USDT", "planType": "profit_loss"}) or {}
        return d.get("entrustedList") or []

    def move_stop(self, sym, side, stop):
        mode = self.pos_mode(sym)
        sl = [p for p in self._plans(sym) if p.get("planType") in ("pos_loss", "loss_plan")]
        if sl:
            p = sl[0]
            self._req("POST", "/api/v2/mix/order/modify-tpsl-order", body={"orderId": p["orderId"], "marginCoin": "USDT", "productType": self.PT,
                "symbol": sym + "USDT", "triggerPrice": self.round_px(sym, stop), "triggerType": "mark_price", "executePrice": "0",
                "size": "" if p.get("planType") == "pos_loss" else p.get("size", "")})
        else:
            self._req("POST", "/api/v2/mix/order/place-tpsl-order", body={"marginCoin": "USDT", "productType": self.PT, "symbol": sym + "USDT",
                "planType": "pos_loss", "triggerPrice": self.round_px(sym, stop), "triggerType": "mark_price", "executePrice": "0",
                "holdSide": self._hold(mode, side)})
        log(f"BITGET STOP {sym} -> {stop}")
        return {"stop": stop}

    def close(self, sym, side, pct):
        mode = self.pos_mode(sym)
        pos = next((p for p in self.positions() if p["sym"] == sym and (not side or p["side"] == side)), None)
        if not pos:
            return {"closed": 0, "note": "no open position"}
        if pct >= 99.9:
            body = {"symbol": sym + "USDT", "productType": self.PT}
            if mode == "hedge":
                body["holdSide"] = pos["side"]
            self._req("POST", "/api/v2/mix/order/close-positions", body=body)
            try:
                self._req("POST", "/api/v2/mix/order/cancel-plan-order", body={"symbol": sym + "USDT", "productType": self.PT, "marginCoin": "USDT", "planType": "profit_loss"})
            except TradeError:
                pass
            log(f"BITGET CLOSE ALL {sym}")
            return {"closed": pos["size"]}
        sz, sz_s, _ = self.round_sz(sym, pos["size"] * pct / 100)
        body = {"symbol": sym + "USDT", "productType": self.PT, "marginMode": CFG["limits"]["margin_mode"], "marginCoin": "USDT", "size": sz_s, "orderType": "market"}
        if mode == "hedge":
            body.update({"side": "buy" if pos["side"] == "long" else "sell", "tradeSide": "close"})
        else:
            body.update({"side": "sell" if pos["side"] == "long" else "buy", "reduceOnly": "YES"})
        self._req("POST", "/api/v2/mix/order/place-order", body=body)
        log(f"BITGET CLOSE {pct}% {sym}")
        return {"closed": sz}

    def close_all(self):
        n = 0
        for p in self.positions():
            self.close(p["sym"], p["side"], 100)
            n += 1
        return {"closed_positions": n}


# ------------------------------------------------------------------ Hyperliquid (official Python SDK)
class Hyperliquid:
    def __init__(self, c):
        self.addr = (c.get("account_address") or "").strip()
        self.pk = (c.get("api_wallet_private_key") or "").strip()
        self.ex = None
        self.info = None
        self.meta = {}
        self.err = None

    def ready(self):
        return bool(self.addr and self.pk)

    def _init(self):
        if self.ex:
            return
        try:
            import eth_account
            from hyperliquid.exchange import Exchange
            from hyperliquid.info import Info
            from hyperliquid.utils import constants
        except ImportError:
            raise TradeError("the Hyperliquid library is missing: run  pip install hyperliquid-python-sdk  (the start file does it)")
        wallet = eth_account.Account.from_key(self.pk)
        self.info = Info(constants.MAINNET_API_URL, skip_ws=True)
        self.ex = Exchange(wallet, constants.MAINNET_API_URL, account_address=self.addr)
        for u in self.info.meta()["universe"]:
            self.meta[u["name"]] = u

    @staticmethod
    def _ok(r, what):
        if not isinstance(r, dict) or r.get("status") != "ok":
            raise TradeError(f"Hyperliquid {what}: {r}")
        sts = (((r.get("response") or {}).get("data") or {}).get("statuses")) or []
        for s in sts:
            if isinstance(s, dict) and s.get("error"):
                raise TradeError(f"Hyperliquid {what}: {s['error']}")
        return sts

    def szd(self, sym):
        if sym not in self.meta:
            raise TradeError(f"{sym} is not a Hyperliquid perpetual")
        return int(self.meta[sym]["szDecimals"])

    def round_px(self, sym, px):
        return round(float(f"{px:.5g}"), max(0, 6 - self.szd(sym)))

    def price(self, sym):
        return float(self.info.all_mids()[sym])

    def account(self):
        self._init()
        st = self.info.user_state(self.addr)
        ms = st.get("marginSummary") or {}
        eq = float(ms.get("accountValue") or 0)
        return {"equity": eq, "available": float(st.get("withdrawable") or eq)}

    def positions(self):
        self._init()
        out = []
        for ap in self.info.user_state(self.addr).get("assetPositions", []):
            p = ap.get("position") or {}
            szi = float(p.get("szi") or 0)
            if szi == 0:
                continue
            out.append({"sym": p["coin"], "side": "long" if szi > 0 else "short", "size": abs(szi), "entry": float(p.get("entryPx") or 0),
                        "upnl": float(p.get("unrealizedPnl") or 0), "lev": float((p.get("leverage") or {}).get("value") or 0),
                        "liq": float(p.get("liquidationPx") or 0)})
        return out

    def open(self, sym, side, stop, tps, fr, risk_usd, lev, cid, lim):
        self._init()
        szd = self.szd(sym)
        maxlev = int(self.meta[sym].get("maxLeverage", lev))
        lev = max(1, min(int(lev), maxlev))
        self._ok(self.ex.update_leverage(lev, sym, lim["margin_mode"] != "isolated"), "leverage")
        px = self.price(sym)
        d = 1 if side == "long" else -1
        if d * (px - stop) <= 0:
            raise TradeError(f"price {px} is already past the stop {stop}")
        size = risk_usd / abs(px - stop)
        size = min(size, lim["max_position_usd"] / px)
        size = min(size, self.account()["available"] * lev * 0.9 / px)
        sz = dec_round(size, szd)
        if sz <= 0 or sz * px < 10:
            raise TradeError(f"position too small for {sym} (Hyperliquid's minimum is $10); raise the risk per trade or the max position size")
        sts = self._ok(self.ex.market_open(sym, side == "long", sz, None, 0.01), "entry")
        fill = px
        for s in sts:
            if isinstance(s, dict) and s.get("filled"):
                fill = float(s["filled"].get("avgPx") or px)
                sz = float(s["filled"].get("totalSz") or sz)
        log(f"HYPERLIQUID OPEN {side} {sym} size {sz} at {fill} stop {stop}")
        spx = self.round_px(sym, stop)
        self._ok(self.ex.order(sym, side != "long", sz, spx, {"trigger": {"triggerPx": spx, "isMarket": True, "tpsl": "sl"}}, reduce_only=True), "stop loss")
        placed, left = [], sz
        for j, tp in enumerate(tps):
            part = left if j == len(tps) - 1 else dec_round(sz * fr[j], szd)
            part = min(part, left)
            if part <= 0 or part * tp < 10:
                continue
            tpx = self.round_px(sym, tp)
            try:
                self._ok(self.ex.order(sym, side != "long", part, tpx, {"trigger": {"triggerPx": tpx, "isMarket": True, "tpsl": "tp"}}, reduce_only=True), f"TP{j+1}")
                placed.append({"tp": j + 1, "price": tp, "size": part})
                left = dec_round(left - part, szd)
            except TradeError as e:
                log(f"HYPERLIQUID TP{j+1} not placed for {sym}: {e}")
        return {"fill": fill, "size": sz, "tps": placed}

    def _stop_orders(self, sym):
        out = []
        for o in self.info.frontend_open_orders(self.addr):
            if o.get("coin") == sym and o.get("isTrigger") and "Stop" in (o.get("orderType") or ""):
                out.append(o)
        return out

    def move_stop(self, sym, side, stop):
        self._init()
        pos = next((p for p in self.positions() if p["sym"] == sym), None)
        if not pos:
            return {"note": "no open position"}
        spx = self.round_px(sym, stop)
        self._ok(self.ex.order(sym, pos["side"] != "long", pos["size"], spx, {"trigger": {"triggerPx": spx, "isMarket": True, "tpsl": "sl"}}, reduce_only=True), "new stop")
        for o in self._stop_orders(sym):
            if abs(float(o.get("triggerPx") or 0) - spx) > 1e-12:
                try:
                    self.ex.cancel(sym, o["oid"])
                except Exception:
                    pass
        log(f"HYPERLIQUID STOP {sym} -> {spx}")
        return {"stop": spx}

    def close(self, sym, side, pct):
        self._init()
        pos = next((p for p in self.positions() if p["sym"] == sym), None)
        if not pos:
            return {"closed": 0, "note": "no open position"}
        sz = pos["size"] if pct >= 99.9 else dec_round(pos["size"] * pct / 100, self.szd(sym))
        self._ok(self.ex.market_close(sym, sz, None, 0.01), "close")
        if pct >= 99.9:
            for o in self.info.open_orders(self.addr):
                if o.get("coin") == sym:
                    try:
                        self.ex.cancel(sym, o["oid"])
                    except Exception:
                        pass
        log(f"HYPERLIQUID CLOSE {pct}% {sym}")
        return {"closed": sz}

    def close_all(self):
        n = 0
        for p in self.positions():
            self.close(p["sym"], p["side"], 100)
            n += 1
        return {"closed_positions": n}


EX = {"bitget_f": Bitget(CFG.get("bitget", {})), "hl_f": Hyperliquid(CFG.get("hyperliquid", {}))}
DONE = {}  # client ids already handled (no double orders)


def handle(path, q, body):
    lim = CFG["limits"]
    if path == "/status":
        out = {}
        for k, e in EX.items():
            if not e.ready():
                out[k] = {"ready": False}
                continue
            try:
                out[k] = {"ready": True, **e.account(), "positions": e.positions()}
            except Exception as ex:
                out[k] = {"ready": True, "error": str(ex)}
        return {"ok": True, "limits": lim, "exchanges": out}
    ex = body.get("ex")
    if ex not in EX:
        raise TradeError("unknown exchange")
    e = EX[ex]
    if not e.ready():
        raise TradeError(f"{ex}: no API key in trade_config.json")
    sym = str(body.get("sym", "")).upper().replace("USDT", "") if ex == "bitget_f" else str(body.get("sym", ""))
    if path == "/open":
        cid = str(body.get("id") or "")
        if cid and cid in DONE:
            return {"ok": True, "duplicate": True, **DONE[cid]}
        side = body.get("side")
        stop = float(body.get("stop") or 0)
        tps = [float(x) for x in body.get("tps") or []]
        fr = [float(x) for x in body.get("fr") or []] or [1 / max(1, len(tps))] * len(tps)
        risk = float(body.get("risk_usd") or 0)
        lev = min(float(body.get("lev") or 1), float(lim["max_leverage"]))
        if side not in ("long", "short") or stop <= 0 or risk <= 0:
            raise TradeError("a side, a stop loss and a risk amount are required")
        if len(e.positions()) >= int(lim["max_open_positions"]):
            raise TradeError(f"already {lim['max_open_positions']} open positions (max_open_positions in trade_config.json)")
        if any(p["sym"] == sym for p in e.positions()):
            raise TradeError(f"{sym} already has an open position")
        r = e.open(sym, side, stop, tps, fr, risk, lev, (cid or secrets.token_hex(8)).replace("|", "-"), lim)
        if cid:
            DONE[cid] = r
        return {"ok": True, **r}
    if path == "/move_stop":
        return {"ok": True, **e.move_stop(sym, body.get("side"), float(body["stop"]))}
    if path == "/close":
        return {"ok": True, **e.close(sym, body.get("side"), float(body.get("pct") or 100))}
    if path == "/close_all":
        return {"ok": True, **e.close_all()}
    raise TradeError("unknown request")


class Handler(BaseHTTPRequestHandler):
    def _origin_ok(self):
        o = self.headers.get("Origin")
        return o is None or o in CFG["allowed_origins"] or o.startswith("http://127.0.0.1") or o.startswith("http://localhost")

    def _cors(self):
        o = self.headers.get("Origin")
        if o and self._origin_ok():
            self.send_header("Access-Control-Allow-Origin", o)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Pair")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def _run(self, method):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/ping":
            return self._send(200, {"ok": True, "version": VERSION, "exchanges": {k: e.ready() for k, e in EX.items()}})
        if not self._origin_ok():
            log(f"REFUSED request from {self.headers.get('Origin')}")
            return self._send(403, {"ok": False, "error": "this site is not in allowed_origins (trade_config.json)"})
        if self.headers.get("X-Pair", "") != CFG["pairing_code"]:
            return self._send(401, {"ok": False, "error": "wrong pairing code"})
        body = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._send(400, {"ok": False, "error": "bad request"})
        try:
            with _lock:  # one trading action at a time
                return self._send(200, handle(u.path, urllib.parse.parse_qs(u.query), body))
        except TradeError as e:
            log(f"ERROR {u.path} {body.get('sym', '')}: {e}")
            return self._send(200, {"ok": False, "error": str(e)})
        except Exception as e:
            log(f"ERROR {u.path}: {e}\n{traceback.format_exc()}")
            return self._send(200, {"ok": False, "error": f"helper error: {e}"})

    def do_GET(self):
        self._run("GET")

    def do_POST(self):
        self._run("POST")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Port {PORT} is already in use. The trade helper may already be running in another window.")
        input("Press Enter to close...")
        raise SystemExit(1)
    print("=" * 64)
    print("  Trade helper for My Signals is running   (version " + VERSION + ")")
    print("  Pairing code:  " + CFG["pairing_code"] + "   <- type this into the page, Live trading")
    for k, e in EX.items():
        print(f"  {('Bitget futures' if k == 'bitget_f' else 'Hyperliquid'):15s}: {'API key found' if e.ready() else 'no API key yet (edit trade_config.json)'}")
    L = CFG["limits"]
    print(f"  Limits: max leverage {L['max_leverage']}x, max position ${L['max_position_usd']}, max {L['max_open_positions']} open")
    if CREATED:
        print("\n  trade_config.json was just created next to this file. Open it with Notepad,")
        print("  paste your API keys, save, then close and restart this window.")
    print("  Close this window to stop trading. Open trades keep their stop and targets.")
    print("=" * 64)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
