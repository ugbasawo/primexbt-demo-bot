#!/usr/bin/env python3
"""PrimeXBT PXTrader 2.0 CHALLENGE bot — Ricardo.

Class challenge: $10 -> $100 in one month, starts Mon 2026-12-21.
Strategy (same as paper bot): BTC/ETH/SOL/XRP, 15m EMA50/200 trend
pullback, 1:3 RR, isolated margin, leverage cap 3x, stop-loss always
attached and verified after fill.
Challenge risk profile (Ricardo's chosen settings):
- Risk 5% of balance per trade (starts at $0.50 on $10, scales).
- Max 2 open positions.
- Halt for the day after 2 losses OR a -10% day.
- Stop opening trades at $100 equity (challenge target reached).

ACCOUNT GUARD — two modes, demo is the default:
- MODE=demo (default): refuses to run unless realMoney == false AND
  type == "DEMO" AND accountId starts with "D", both keys bound to
  the same demo account.
- MODE=live: allowed ONLY if ALLOW_LIVE=true AND EXPECTED_ACCOUNT_ID
  exactly matches the metrics accountId AND realMoney == true AND
  type == "LIVE", both keys bound to that same account. Any mismatch
  = refuse to run. This pins the bot to the one challenge account.
- Balance sanity (live): at startup, equity > $50 refuses to place
  orders unless CONFIRM_BALANCE=true (wrong funded account guard;
  also set it once the challenge balance itself passes $50, before
  any restart). Equity < $5 logs a warning (minQty may block trades).
- LIVE=false by default in BOTH modes: dry-run = signals + market
  order impact preview only. No orders, no margin/leverage changes.
  LIVE=true means "orders ON" — on demo that is fake money, on
  MODE=live that is the real challenge account.
- Keys come ONLY from environment variables (Railway Variables):
    PRIMEXBT_READ_KEY_ID, PRIMEXBT_READ_SECRET,
    PRIMEXBT_TRADE_KEY_ID, PRIMEXBT_TRADE_SECRET,
    MODE, LIVE, ALLOW_LIVE, EXPECTED_ACCOUNT_ID, CONFIRM_BALANCE,
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (optional alerts)
  Read key: metrics/settings/quotes/positions/orders/impact.
  Trade key: only placing orders, protection, margin settings, closing.
  Never hardcode keys. Never paste keys in chat or GitHub.
  Secrets are never logged.
- Optional Telegram alerts: set BOTH TELEGRAM_BOT_TOKEN and
  TELEGRAM_CHAT_ID in Railway Variables. If either is unset,
  alerts are silently disabled and trading runs normally.
  The token is never hardcoded or logged.
- Every order carries a clientOrderId. Docs: "No request is safe to
  repeat" — on a timeout the bot checks orders/active + positions
  before doing anything else, and never blindly resends.
- After a fill, TP/SL protection is verified on the position. If it
  cannot be attached and verified, the position is closed immediately
  and the bot halts.

Run `python3 main.py --selftest` for keyless tests (guard unit tests
on fake metrics, public time/bars, strategy dry-run, Ed25519 signing
with a throwaway keypair).
"""
import base64
import datetime
import hashlib
import json
import os
import sys
import time
import uuid
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

import requests
from cryptography.hazmat.primitives.serialization import load_der_private_key

BASE = "https://api.primexbt.com"


def _env_bool(name, default=False):
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() == "true"


LIVE = _env_bool("LIVE")                    # orders ON (vs dry-run)
MODE = os.environ.get("MODE", "demo").strip().lower()   # demo | live
ALLOW_LIVE = _env_bool("ALLOW_LIVE")        # extra unlock for MODE=live
EXPECTED_ACCOUNT_ID = os.environ.get("EXPECTED_ACCOUNT_ID", "").strip()
CONFIRM_BALANCE = _env_bool("CONFIRM_BALANCE")
READ_KEY_ID = os.environ.get("PRIMEXBT_READ_KEY_ID", "")
READ_SECRET = os.environ.get("PRIMEXBT_READ_SECRET", "")
TRADE_KEY_ID = os.environ.get("PRIMEXBT_TRADE_KEY_ID", "")
TRADE_SECRET = os.environ.get("PRIMEXBT_TRADE_SECRET", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

BASES = ["BTC", "ETH", "SOL", "XRP"]   # resolved to e.g. BTC/USDT via settings
RR = 3.0
RISK_PCT = 0.05            # 5% of balance/trade = $0.50 on the $10 start
MAX_OPEN = 2
DAILY_LIMIT = -0.10        # halt the day at -10%
MAX_DAILY_LOSSES = 2       # ... or after 2 losing trades, whichever first
TARGET_EQUITY = 100.0      # challenge target: stop opening trades here
MAX_LEVERAGE = 3
POLL_SECONDS = 60

# Route paths under /v3/trading. The docs page renders most paths only
# in its OpenAPI spec; the ones marked * are confirmed in the docs text,
# the rest follow the same naming pattern (see README "docs notes").
# Read routes fall back to an alternate path on 404 only.
ROUTES = {
    "time": "/v3/trading/time",                              # * GET, no key
    "bars": "/v3/trading/bars",                              # * GET, no key
    "metrics": "/v3/trading/metrics",                        # * GET, read
    "settings": "/v3/trading/instruments/settings",          # POST, read
    "settings_alt": "/v3/trading/settings",
    "quotes": "/v3/trading/quotes",                          # POST, read
    "quotes_alt": "/v3/trading/instruments/quotes",
    "positions": "/v3/trading/positions",                    # GET, read
    "orders_active": "/v3/trading/orders/active",            # GET, read
    "market_impact": "/v3/trading/orders/market/impact",     # * POST, read
    "market_place": "/v3/trading/orders/market/place",       # * POST, trade
    "protective_set": "/v3/trading/positions/id/protective-order/set",  # * POST, trade
    "position_close": "/v3/trading/positions/id/close",      # POST, trade
    "margin_settings": "/v3/trading/margin/settings",        # POST, read
    "margin_change": "/v3/trading/margin/change",            # POST, trade
    "margin_change_alt": "/v3/trading/margin/settings/change",
}


def log(*a):
    print(datetime.datetime.now(datetime.timezone.utc).isoformat(), *a, flush=True)


_last_error_alert = 0.0


def notify(text):
    """Send a Telegram alert if configured. Never raises, never logs
    the bot token (it is part of the request URL, so exception text
    is deliberately not logged). Returns True if sent."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=10)
        if r.status_code != 200:
            log(f"Telegram alert failed: HTTP {r.status_code}")
            return False
        return True
    except Exception as e:
        log(f"Telegram alert failed: {type(e).__name__}")
        return False


def notify_error(text):
    """Error alert, throttled to at most one per 30 minutes."""
    global _last_error_alert
    now = time.time()
    if now - _last_error_alert < 30 * 60:
        return False
    _last_error_alert = now
    return notify(text)


class ApiError(Exception):
    def __init__(self, status, code, description):
        super().__init__(f"HTTP {status} {code}: {description}")
        self.status, self.code, self.description = status, code, description


class PrimeXBT:
    """Signed REST client. Secrets are Ed25519 PKCS#8 DER, base64."""

    def __init__(self):
        self.session = requests.Session()
        self._keys = {}
        for name, kid, secret in (("read", READ_KEY_ID, READ_SECRET),
                                  ("trade", TRADE_KEY_ID, TRADE_SECRET)):
            kid = (kid or "").strip().strip('"').strip("'")
            secret = (secret or "").strip().strip('"').strip("'")
            secret = "".join(secret.split())
            if kid and secret:
                print(f"Loading {name} key: id starts {kid[:4]!r} "
                      f"len {len(kid)}; secret starts {secret[:4]!r} "
                      f"len {len(secret)}", flush=True)
                self._keys[name] = (kid, load_der_private_key(
                    base64.b64decode(secret), password=None))
                print(f"{name} key loaded OK", flush=True)

    def has(self, name):
        return name in self._keys

    @staticmethod
    def sign(private_key, method, path, query, timestamp_ms, body_bytes):
        """Five-line string: method/path/query/timestamp/sha256(body)."""
        signed = "\n".join([method.upper(), path, query, str(timestamp_ms),
                            hashlib.sha256(body_bytes).hexdigest()])
        return base64.b64encode(private_key.sign(signed.encode())).decode()

    def public_get(self, path, params=None):
        r = self.session.get(BASE + path, params=params, timeout=20)
        return self._unwrap(r)

    def call(self, key_name, method, path, body=None, query=""):
        if key_name not in self._keys:
            raise ApiError(0, "NO_KEY", f"{key_name} key env vars not set")
        kid, private_key = self._keys[key_name]
        payload = json.dumps(body).encode() if body is not None else b""
        ts = int(time.time() * 1000)
        headers = {
            "X-API-KEY": kid,
            "X-API-TIMESTAMP": str(ts),
            "X-API-SIGNATURE": self.sign(private_key, method, path, query, ts, payload),
        }
        if payload:
            headers["Content-Type"] = "application/json"
        url = BASE + path + (("?" + query) if query else "")
        r = self.session.request(method.upper(), url,
                                 data=payload or None, headers=headers, timeout=20)
        return self._unwrap(r)

    @staticmethod
    def _unwrap(r):
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400:
            raise ApiError(r.status_code, data.get("code", "?"),
                           data.get("description", r.text[:200]))
        return data

    def read_with_fallback(self, route_key, method="POST", body=None):
        try:
            return self.call("read", method, ROUTES[route_key], body)
        except ApiError as e:
            alt = ROUTES.get(route_key + "_alt")
            if e.status == 404 and alt:
                log(f"route {ROUTES[route_key]} 404, trying {alt}")
                return self.call("read", method, alt, body)
            raise

    # --- typed wrappers -------------------------------------------------
    def metrics(self, key_name="read"):
        return self.call(key_name, "GET", ROUTES["metrics"])

    def settings(self, symbols):
        return self.read_with_fallback("settings", "POST", {"symbols": symbols})

    def quotes(self, symbols):
        return self.read_with_fallback("quotes", "POST", {"symbols": symbols})

    def positions(self):
        return self.call("read", "GET", ROUTES["positions"]).get("positions", [])

    def active_orders(self):
        return self.call("read", "GET", ROUTES["orders_active"]).get("orders", [])

    def market_impact(self, body):
        return self.call("read", "POST", ROUTES["market_impact"], body)

    def market_place(self, body):
        return self.call("trade", "POST", ROUTES["market_place"], body)

    def protective_set(self, position_id, kind, price):
        return self.call("trade", "POST", ROUTES["protective_set"],
                         {"positionId": position_id, "type": kind, "price": price})

    def close_position(self, position_id, client_order_id):
        return self.call("trade", "POST", ROUTES["position_close"],
                         {"positionId": position_id,
                          "clientOrderId": client_order_id})

    def set_margin(self, symbol, leverage):
        body = {"symbol": symbol, "marginType": "ISOLATED", "leverage": leverage}
        try:
            return self.call("trade", "POST", ROUTES["margin_change"], body)
        except ApiError as e:
            if e.status == 404:
                return self.call("trade", "POST", ROUTES["margin_change_alt"], body)
            raise

    def bars(self, symbol, limit=300):
        return self.public_get(ROUTES["bars"],
                               {"symbol": symbol, "barSize": "15M",
                                "limit": limit}).get("bars", [])


def check_metrics(m, mode, allow_live, expected_account_id):
    """Pure guard check on a metrics dict. Returns list of problems
    (empty = allowed). Kept pure so --selftest can unit-test it."""
    problems = []
    if mode == "demo":
        if m.get("realMoney") is not False:
            problems.append(f"realMoney={m.get('realMoney')!r} (want false)")
        if m.get("type") != "DEMO":
            problems.append(f"type={m.get('type')!r} (want DEMO)")
        if not str(m.get("accountId", "")).startswith("D"):
            problems.append("accountId does not start with D")
    elif mode == "live":
        if not allow_live:
            problems.append("ALLOW_LIVE is not true")
        if not expected_account_id:
            problems.append("EXPECTED_ACCOUNT_ID env var not set")
        elif m.get("accountId") != expected_account_id:
            problems.append("accountId does not match EXPECTED_ACCOUNT_ID")
        if m.get("realMoney") is not True:
            problems.append(f"realMoney={m.get('realMoney')!r} (want true)")
        if m.get("type") != "LIVE":
            problems.append(f"type={m.get('type')!r} (want LIVE)")
    else:
        problems.append(f"MODE={mode!r} (want 'demo' or 'live')")
    return problems


def check_balance(equity, mode, confirm_balance):
    """Live-mode balance sanity. Returns (problems, warnings)."""
    problems, warnings = [], []
    if mode == "live":
        if equity > 50 and not confirm_balance:
            problems.append(
                f"live equity {equity:.2f} > 50 at startup and "
                "CONFIRM_BALANCE is not true — wrong funded account? "
                "If this IS the challenge account (or the balance grew "
                "past $50), set CONFIRM_BALANCE=true and redeploy.")
        if equity < 5:
            warnings.append(
                f"live equity {equity:.2f} < 5 — instrument minQty may "
                "block every trade at 5% risk sizing.")
    return problems, warnings


def verify_account(api, mode=None, allow_live=None, expected_account_id=None,
                   confirm_balance=None):
    """Refuse to run unless the keys are bound to the account MODE
    demands (see module docstring). Returns metrics dict."""
    mode = MODE if mode is None else mode
    allow_live = ALLOW_LIVE if allow_live is None else allow_live
    expected_account_id = (EXPECTED_ACCOUNT_ID if expected_account_id is None
                           else expected_account_id)
    confirm_balance = CONFIRM_BALANCE if confirm_balance is None else confirm_balance
    m = api.metrics("read")
    problems = check_metrics(m, mode, allow_live, expected_account_id)
    if problems:
        raise SystemExit(f"REFUSING TO RUN — MODE={mode} guard failed "
                         "for read key: " + "; ".join(problems))
    if api.has("trade"):
        t = api.metrics("trade")
        t_problems = check_metrics(t, mode, allow_live, expected_account_id)
        if t_problems or t.get("accountId") != m.get("accountId"):
            raise SystemExit("REFUSING TO RUN — trade key is not bound to "
                             "the same account as the read key"
                             + (": " + "; ".join(t_problems) if t_problems else "."))
    equity = float(m.get("equity") or m.get("balance") or 0)
    b_problems, b_warnings = check_balance(equity, mode, confirm_balance)
    for w in b_warnings:
        log("WARNING:", w)
    if b_problems and LIVE:
        raise SystemExit("REFUSING TO PLACE ORDERS — " + "; ".join(b_problems))
    if b_problems:
        log("WARNING (dry-run, would refuse orders):", "; ".join(b_problems))
    log("=" * 60)
    log(f"ACCOUNT VERIFIED  MODE={mode}  type={m.get('type')}  "
        f"realMoney={m.get('realMoney')}  accountId={m.get('accountId')}  "
        f"currency={m.get('currency')}  equity={equity:.2f}  "
        f"balance={m.get('balance')}")
    log(f"ORDERS={'ON (LIVE=true)' if LIVE else 'OFF — dry-run (LIVE=false)'}"
        f"  risk/trade={RISK_PCT:.0%} (~{equity * RISK_PCT:.2f})  RR=1:{RR:g}  "
        f"maxOpen={MAX_OPEN}  halt: {MAX_DAILY_LOSSES} losses or "
        f"{DAILY_LIMIT:.0%} day  target={TARGET_EQUITY:g}  lev<={MAX_LEVERAGE}x")
    log("=" * 60)
    return m


def resolve_symbols(api):
    """Map BTC -> BTC/USDT (preferred) or BTC/USD using settings.
    Returns {base: settings_dict}. Falls back to /USDT names keyless."""
    candidates = [f"{b}/{q}" for b in BASES for q in ("USDT", "USD", "USDC")]
    found = {}
    if api.has("read"):
        try:
            data = api.settings(candidates)
            for s in data.get("symbols", []):
                base = s.get("base") or s["symbol"].split("/")[0]
                quote = s.get("quote") or s["symbol"].split("/")[-1]
                if base not in BASES:
                    continue
                rank = {"USDT": 0, "USD": 1, "USDC": 2}.get(quote, 3)
                if base not in found or rank < found[base][0]:
                    found[base] = (rank, s)
            found = {b: s for b, (_, s) in found.items()}
        except Exception as e:
            log("settings lookup failed, using default /USDT symbols:", repr(e))
    for b in BASES:
        found.setdefault(b, {"symbol": f"{b}/USDT", "base": b, "quote": "USDT",
                             "minQty": None, "qtyStep": None,
                             "minPriceStep": None, "maxLeverage": None})
    for b, s in found.items():
        log(f"instrument {b} -> {s['symbol']} minQty={s.get('minQty')} "
            f"qtyStep={s.get('qtyStep')} maxLeverage={s.get('maxLeverage')}")
    return found


def ema(vals, n):
    k = 2 / (n + 1)
    e = vals[0]
    out = []
    for v in vals:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def signal(bars, server_now_ms):
    """Same rules as paper_bot.py, on the latest CLOSED 15m bar."""
    bars = [b for b in bars if b["time"] + 15 * 60 * 1000 <= server_now_ms]
    if len(bars) < 220:
        return None
    o = [float(b["open"]) for b in bars]
    h = [float(b["high"]) for b in bars]
    l = [float(b["low"]) for b in bars]
    c = [float(b["close"]) for b in bars]
    e50, e200 = ema(c, 50), ema(c, 200)
    i = len(c) - 1
    up = c[i] > e200[i] and e50[i] > e200[i]
    down = c[i] < e200[i] and e50[i] < e200[i]
    if up and min(l[i - 4:i + 1]) <= e50[i] * 1.002 and c[i] > e50[i] \
            and c[i] > o[i] and c[i] > c[i - 1]:
        side, entry, stop = "BUY", c[i], min(l[i - 4:i + 1]) * 0.999
    elif down and max(h[i - 4:i + 1]) >= e50[i] * 0.998 and c[i] < e50[i] \
            and c[i] < o[i] and c[i] < c[i - 1]:
        side, entry, stop = "SELL", c[i], max(h[i - 4:i + 1]) * 1.001
    else:
        return None
    dist = abs(entry - stop)
    if not (0.001 <= dist / entry <= 0.03):
        return None
    target = entry + RR * dist if side == "BUY" else entry - RR * dist
    return {"side": side, "entry": entry, "stop": stop, "target": target,
            "dist": dist, "candle_ts": int(bars[i]["time"])}


def floor_step(value, step):
    if not step:
        return float(value)
    d = (Decimal(str(value)) / Decimal(str(step))).to_integral_value(
        rounding=ROUND_DOWN) * Decimal(str(step))
    return float(d)


def round_price(value, step):
    if not step:
        return float(value)
    return float((Decimal(str(value)) / Decimal(str(step))).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP) * Decimal(str(step)))


def load_state():
    if os.path.exists(STATE_FILE):
        return json.load(open(STATE_FILE))
    return {"day": None, "day_start_equity": None, "traded_candles": {},
            "halted": False, "day_losses": 0, "known_positions": {}}


def save_state(s):
    json.dump(s, open(STATE_FILE, "w"), indent=2)


def position_upl(pos):
    for k in ("upl", "unrealizedPnl", "unrealisedPnl", "pnl", "profit"):
        if pos.get(k) is not None:
            try:
                return float(pos[k])
            except (TypeError, ValueError):
                pass
    return None


def update_loss_tracking(state, positions):
    """Count today's losing closes. A position that disappears since
    last poll counts as a loss if its last seen unrealised P&L was
    negative (near stop-loss); a take-profit close is positive.
    Returns losses counted this poll."""
    known = state.setdefault("known_positions", {})
    current = {}
    for p in positions:
        pid = str(p.get("id") or p.get("positionId") or p.get("symbol"))
        current[pid] = {"symbol": p.get("symbol"), "upl": position_upl(p)}
    losses = 0
    for pid, old in known.items():
        if pid not in current:
            if old.get("upl") is not None and old["upl"] < 0:
                losses += 1
                log(f"position closed at a loss: {old.get('symbol')} "
                    f"last upl {old['upl']:.2f}")
                notify(f"🔴 Position closed at a LOSS: {old.get('symbol')} "
                       f"approx P&L ${old['upl']:.2f} "
                       f"(losses today: {state.get('day_losses', 0) + losses}"
                       f"/{MAX_DAILY_LOSSES})")
            elif old.get("upl") is not None and old["upl"] > 0:
                log(f"position closed: {old.get('symbol')} "
                    f"last upl {old['upl']}")
                notify(f"🟢 Position closed in PROFIT: {old.get('symbol')} "
                       f"approx P&L ${old['upl']:.2f}")
            else:
                log(f"position closed: {old.get('symbol')} "
                    f"last upl {old.get('upl')}")
                notify(f"⚪ Position closed: {old.get('symbol')} "
                       f"(approx P&L {old.get('upl')})")
    state["known_positions"] = current
    if losses:
        state["day_losses"] = state.get("day_losses", 0) + losses
    return losses


def protection_ok(pos, sig, price_step):
    tol = max((price_step or 0) * 2, sig["entry"] * 0.001)
    sl, tp = pos.get("stopLossPrice"), pos.get("takeProfitPrice")
    return (sl is not None and tp is not None
            and abs(float(sl) - sig["stop"]) <= tol
            and abs(float(tp) - sig["target"]) <= tol)


def find_position(api, symbol, client_order_id=None):
    """Position for symbol; if client_order_id given, also check active
    orders for it (timeout recovery). Returns (position, order_found)."""
    order_found = False
    if client_order_id:
        for o in api.active_orders():
            if o.get("clientOrderId") == client_order_id:
                order_found = True
    for p in api.positions():
        if p.get("symbol") == symbol:
            return p, order_found
    return None, order_found


def ensure_protection(api, symbol, sig, spec):
    """Verify TP/SL on the open position; attach if missing; if still
    unverified, close immediately and halt. Returns True if protected."""
    step = spec.get("minPriceStep")
    pos = None
    for _ in range(5):
        pos, _ = find_position(api, symbol)
        if pos and protection_ok(pos, sig, step):
            log(f"protection verified {symbol} SL={pos['stopLossPrice']} "
                f"TP={pos['takeProfitPrice']}")
            return True
        time.sleep(2)
    if pos is None:
        log(f"WARNING {symbol}: no position found after order — treating "
            "as not filled; will not retry this candle.")
        return False
    log(f"{symbol} position {pos['id']} missing/mismatched protection "
        f"(SL={pos.get('stopLossPrice')} TP={pos.get('takeProfitPrice')}); "
        "attaching now.")
    try:
        api.protective_set(pos["id"], "STOP_LOSS", round_price(sig["stop"], step))
        api.protective_set(pos["id"], "TAKE_PROFIT", round_price(sig["target"], step))
    except Exception as e:
        log("protective set failed:", repr(e))
    for _ in range(5):
        pos2, _ = find_position(api, symbol)
        if pos2 and protection_ok(pos2, sig, step):
            log(f"protection attached+verified {symbol}")
            return True
        time.sleep(2)
    log(f"CRITICAL {symbol}: protection could not be verified — "
        "closing position immediately and halting bot.")
    notify(f"🚨 CRITICAL: {symbol} stop-loss/take-profit could not be "
           "verified. Closing the position immediately and halting "
           "the bot. Check the PrimeXBT app now.")
    try:
        api.close_position(pos["id"], f"pxbot-close-{uuid.uuid4().hex[:12]}")
    except Exception as e:
        log("CRITICAL close also failed, close manually in app NOW:", repr(e))
        notify(f"🚨🚨 CRITICAL: emergency close of {symbol} FAILED. "
               "Close it manually in the PrimeXBT app NOW.")
    return False


def place(api, spec, sig, equity, state):
    symbol = spec["symbol"]
    risk_usd = equity * RISK_PCT
    qty = floor_step(risk_usd / sig["dist"], spec.get("qtyStep"))
    min_qty = spec.get("minQty")
    if qty <= 0 or (min_qty and qty < float(min_qty)):
        log(f"SKIP {symbol}: qty {qty} below minQty {min_qty} "
            f"(risk ${risk_usd:.2f}, dist {sig['dist']:.6g})")
        return False
    step = spec.get("minPriceStep")
    client_id = f"pxbot-{sig['candle_ts']}-{uuid.uuid4().hex[:8]}"[:36]
    body = {"symbol": symbol, "side": sig["side"], "qty": qty,
            "takeProfit": round_price(sig["target"], step),
            "stopLoss": round_price(sig["stop"], step),
            "clientOrderId": client_id}
    impact = api.market_impact(body)
    log(f"IMPACT {symbol} {sig['side']} qty={qty} price={impact.get('price')} "
        f"margin={impact.get('marginImpact')} fee={impact.get('fee')} "
        f"lev={impact.get('leverage')} SLpl={impact.get('stopLossPl')} "
        f"TPpl={impact.get('takeProfitPl')} resolution={impact.get('resolution')}")
    if impact.get("resolutionLevel") == "ERROR":
        log(f"SKIP {symbol}: impact resolution ERROR")
        return False
    sl_pl = impact.get("stopLossPl")
    if sl_pl is not None and abs(float(sl_pl)) > risk_usd * 1.5:
        log(f"SKIP {symbol}: impact stop-loss P&L {sl_pl} exceeds "
            f"1.5x planned risk ${risk_usd:.2f} (currency/unit mismatch?)")
        return False
    if not LIVE:
        log(f"DRY-RUN would place {json.dumps(body)} risk=${risk_usd:.2f}")
        notify(f"🧪 DRY-RUN would place: {symbol} {sig['side']} "
               f"qty {qty} @ ~{sig['entry']:.6g} "
               f"stop {sig['stop']:.6g} target {sig['target']:.6g} "
               f"risk ${risk_usd:.2f} (no order placed)")
        return True
    if not api.has("trade"):
        log("ERROR LIVE=true but trade key env vars missing; not placing.")
        return False
    lev = min(MAX_LEVERAGE, int(spec["maxLeverage"])) \
        if spec.get("maxLeverage") else MAX_LEVERAGE
    try:
        api.set_margin(symbol, lev)
        log(f"margin set {symbol} ISOLATED {lev}x")
    except Exception as e:
        log(f"SKIP {symbol}: could not set isolated {lev}x margin:", repr(e))
        return False
    try:
        resp = api.market_place(body)
        log(f"ORDER {symbol} accepted orderId={resp.get('orderId')} "
            f"clientOrderId={client_id}")
        notify(f"📈 ORDER PLACED: {symbol} {sig['side']} qty {qty} "
               f"@ ~{sig['entry']:.6g} stop {sig['stop']:.6g} "
               f"target {sig['target']:.6g} risk ${risk_usd:.2f} "
               f"(MODE={MODE})")
    except (requests.Timeout, requests.ConnectionError) as e:
        # No request is safe to repeat: check before anything else.
        log(f"order request timed out ({e!r}); checking orders/positions, "
            "NOT resending.")
        time.sleep(3)
        pos, order_found = find_position(api, symbol, client_id)
        if pos is None and not order_found:
            log(f"{symbol}: no order/position found after timeout; "
                "skipping this candle (no retry).")
            return True  # mark candle traded to avoid a duplicate attempt
        log(f"{symbol}: order/position exists after timeout; verifying "
            "protection.")
        notify(f"⚠️ {symbol} {sig['side']} order request timed out but "
               f"the order/position exists (qty {qty} @ ~{sig['entry']:.6g}, "
               f"stop {sig['stop']:.6g}, target {sig['target']:.6g}, "
               f"risk ${risk_usd:.2f}). Verifying protection; "
               "not resending.")
    if not ensure_protection(api, symbol, sig, spec):
        state["halted"] = True
        save_state(state)
        raise SystemExit("HALTED: protection failure (see log). "
                         "Fix manually, then delete state.json halted flag.")
    return True


def main():
    log(f"PrimeXBT CHALLENGE bot starting. MODE={MODE} "
        f"ORDERS={'ON' if LIVE else 'OFF (dry-run)'}")
    if MODE not in ("demo", "live"):
        raise SystemExit(f"MODE={MODE!r} invalid; set MODE=demo or MODE=live.")
    if MODE == "live" and not ALLOW_LIVE:
        raise SystemExit("MODE=live but ALLOW_LIVE is not true; refusing.")
    api = PrimeXBT()
    if not api.has("read"):
        raise SystemExit("Read key env vars missing "
                         "(PRIMEXBT_READ_KEY_ID / PRIMEXBT_READ_SECRET).")
    if LIVE and not api.has("trade"):
        raise SystemExit("LIVE=true but trade key env vars missing.")
    metrics = verify_account(api)
    specs = resolve_symbols(api)
    symbols = ", ".join(specs[b]["symbol"] for b in BASES)
    log("symbols: " + symbols)
    equity = float(metrics.get("equity") or metrics.get("balance") or 0)
    notify(f"🤖 PrimeXBT challenge bot started. MODE={MODE} "
           f"orders {'ON' if LIVE else 'OFF (dry-run)'} "
           f"equity ${equity:.2f} symbols: {symbols}")
    state = load_state()
    if state.get("halted"):
        notify("🚨 Bot refused to start: state.json halted flag is set. "
               "Check the log / PrimeXBT app before restarting.")
        raise SystemExit("state.json says halted=true; refusing to run.")
    while True:
        try:
            server_now = api.public_get(ROUTES["time"])["serverTime"]
            metrics = api.metrics("read")
            equity = float(metrics.get("equity") or metrics.get("balance") or 0)
            today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
            if state["day"] != today:
                state.update(day=today, day_start_equity=equity, day_losses=0,
                             halt_alerted=False)
                log(f"New day {today}. Equity {equity:.2f}")
            day_pnl = (equity - state["day_start_equity"]) / state["day_start_equity"] \
                if state["day_start_equity"] else 0
            positions = api.positions()
            update_loss_tracking(state, positions)
            open_syms = {p["symbol"] for p in positions}
            target_hit = equity >= TARGET_EQUITY
            halted = (day_pnl <= DAILY_LIMIT
                      or state.get("day_losses", 0) >= MAX_DAILY_LOSSES)
            log(f"equity {equity:.2f} day {day_pnl:+.2%} "
                f"losses {state.get('day_losses', 0)}/{MAX_DAILY_LOSSES} "
                f"open {len(positions)} halted {halted} "
                f"target_hit {target_hit} MODE {MODE} LIVE {LIVE}")
            if halted and not state.get("halt_alerted"):
                state["halt_alerted"] = True
                notify(f"⛔ Daily halt: equity ${equity:.2f}, "
                       f"day {day_pnl:+.2%}, losses "
                       f"{state.get('day_losses', 0)}/{MAX_DAILY_LOSSES}. "
                       "No new trades today.")
            if target_hit:
                log(f"TARGET REACHED: equity {equity:.2f} >= "
                    f"{TARGET_EQUITY:g}. No new trades will be opened.")
                if not state.get("target_alerted"):
                    state["target_alerted"] = True
                    notify(f"🏆 TARGET REACHED: equity ${equity:.2f} "
                           f">= ${TARGET_EQUITY:g}. No new trades "
                           "will be opened.")
                if not positions:
                    save_state(state)
                    log("No open positions. Challenge target done — "
                        "bot stopping. Screenshot this log for Muse.")
                    return
            if not target_hit and not halted and len(positions) < MAX_OPEN:
                for base in BASES:
                    spec = specs[base]
                    if spec["symbol"] in open_syms:
                        continue
                    sig = signal(api.bars(spec["symbol"]), server_now)
                    if not sig:
                        continue
                    if state["traded_candles"].get(base) == sig["candle_ts"]:
                        continue
                    log(f"SIGNAL {spec['symbol']} {sig['side']} @ {sig['entry']} "
                        f"stop {sig['stop']:.6g} target {sig['target']:.6g}")
                    notify(f"🔎 Signal: {spec['symbol']} {sig['side']} "
                           f"@ {sig['entry']:.6g} stop {sig['stop']:.6g} "
                           f"target {sig['target']:.6g}")
                    if place(api, spec, sig, equity, state):
                        state["traded_candles"][base] = sig["candle_ts"]
                        if len(positions) + 1 >= MAX_OPEN:
                            break
            save_state(state)
        except SystemExit:
            raise
        except Exception as e:
            log("ERROR:", repr(e))
            notify_error(f"⚠️ Bot error (MODE={MODE}): {type(e).__name__}: "
                         f"{e}. Bot keeps running; next error alert "
                         "in at most 30 minutes.")
        time.sleep(POLL_SECONDS)


def selftest():
    print("== account guard unit tests (fake metrics, no keys) ==")
    demo_m = {"realMoney": False, "type": "DEMO", "accountId": "D123456",
              "currency": "USD", "equity": 10, "balance": 10}
    live_m = {"realMoney": True, "type": "LIVE", "accountId": "L123456",
              "currency": "USDC", "equity": 10, "balance": 10}

    class FakeApi:
        def __init__(self, m):
            self.m = m
        def has(self, name):
            return True
        def metrics(self, key_name="read"):
            return dict(self.m)

    def expect_refused(label, fn):
        try:
            fn()
        except SystemExit as e:
            print(f"  refused OK: {label} -> {e}")
            return
        raise AssertionError(f"guard FAILED to refuse: {label}")

    verify_account(FakeApi(demo_m), mode="demo", allow_live=False,
                   expected_account_id="", confirm_balance=False)
    print("  allowed OK: demo account in MODE=demo")
    expect_refused("live account in MODE=demo",
                   lambda: verify_account(FakeApi(live_m), mode="demo",
                                          allow_live=False,
                                          expected_account_id="",
                                          confirm_balance=False))
    expect_refused("MODE=live without ALLOW_LIVE",
                   lambda: verify_account(FakeApi(live_m), mode="live",
                                          allow_live=False,
                                          expected_account_id="L123456",
                                          confirm_balance=False))
    expect_refused("MODE=live, account mismatch",
                   lambda: verify_account(FakeApi(live_m), mode="live",
                                          allow_live=True,
                                          expected_account_id="L999999",
                                          confirm_balance=False))
    expect_refused("MODE=live, EXPECTED_ACCOUNT_ID unset",
                   lambda: verify_account(FakeApi(live_m), mode="live",
                                          allow_live=True,
                                          expected_account_id="",
                                          confirm_balance=False))
    expect_refused("MODE=live but demo metrics",
                   lambda: verify_account(FakeApi(demo_m), mode="live",
                                          allow_live=True,
                                          expected_account_id="D123456",
                                          confirm_balance=False))
    verify_account(FakeApi(live_m), mode="live", allow_live=True,
                   expected_account_id="L123456", confirm_balance=False)
    print("  allowed OK: live account with ALLOW_LIVE + exact account match")
    probs, warns = check_balance(500, "live", False)
    assert probs, "balance guard failed: equity 500 live unconfirmed"
    print("  refused OK: live equity 500 without CONFIRM_BALANCE")
    probs, warns = check_balance(500, "live", True)
    assert not probs
    probs, warns = check_balance(3, "live", False)
    assert warns and not probs
    print("  warning OK: live equity 3 (minQty risk)")
    probs, warns = check_balance(10000, "demo", False)
    assert not probs and not warns
    print("  allowed OK: demo equity ignored by balance guard")
    # loss tracking: position disappears with negative last upl = loss
    st = {"day_losses": 0, "known_positions": {}}
    update_loss_tracking(st, [{"id": "1", "symbol": "BTC/USDT", "upl": -0.48}])
    update_loss_tracking(st, [])
    assert st["day_losses"] == 1, st
    update_loss_tracking(st, [{"id": "2", "symbol": "ETH/USDT", "upl": 1.40}])
    update_loss_tracking(st, [])
    assert st["day_losses"] == 1, st
    print("  loss tracking OK: -upl close counts, +upl close does not")
    print("== telegram notify tests (mocked, no network) ==")
    global TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, _last_error_alert
    _saved_tg = (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, _last_error_alert)
    _real_post = requests.post
    calls = []

    class FakeResp:
        status_code = 200

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json, timeout))
        return FakeResp()

    try:
        TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID = "", ""
        requests.post = fake_post
        assert notify("hello") is False and not calls
        print("  disabled OK: env unset -> no request, returns False")
        TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID = "TESTTOKEN", "12345"
        assert notify("hello Ricardo") is True
        url, payload, timeout = calls[-1]
        assert url == ("https://api.telegram.org/botTESTTOKEN"
                       "/sendMessage"), url
        assert payload == {"chat_id": "12345", "text": "hello Ricardo"}
        assert timeout == 10
        print("  payload OK: sendMessage chat_id+text, timeout 10")

        def boom(url, json=None, timeout=None):
            raise requests.ConnectionError("boom " + url)
        requests.post = boom
        assert notify("x") is False
        print("  error swallowed OK: exception -> False, no crash")
        requests.post = fake_post
        _last_error_alert = 0.0
        before = len(calls)
        assert notify_error("err1") is True
        assert notify_error("err2") is False
        assert len(calls) == before + 1
        print("  throttle OK: second error alert within 30 min suppressed")
    finally:
        requests.post = _real_post
        (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
         _last_error_alert) = _saved_tg
    print("== signing test (throwaway Ed25519 keypair) ==")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding, PrivateFormat, NoEncryption, load_der_private_key)
    priv = Ed25519PrivateKey.generate()
    der_b64 = base64.b64encode(priv.private_bytes(
        Encoding.DER, PrivateFormat.PKCS8, NoEncryption())).decode()
    loaded = load_der_private_key(base64.b64decode(der_b64), password=None)
    body = json.dumps({"symbol": "BTC/USDT", "side": "BUY", "qty": 0.001}).encode()
    sig = PrimeXBT.sign(loaded, "POST", "/v3/trading/orders/market/place",
                        "", 1764580000123, body)
    signed = "\n".join(["POST", "/v3/trading/orders/market/place", "",
                        "1764580000123", hashlib.sha256(body).hexdigest()])
    priv.public_key().verify(base64.b64decode(sig), signed.encode())
    print("signing OK: five-line string verifies against public key")
    print("== public endpoints (no keys) ==")
    api = PrimeXBT()
    t = api.public_get(ROUTES["time"])
    print("time:", t)
    for sym in ("BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT"):
        bars = api.bars(sym, limit=300)
        sig = signal(bars, t["serverTime"]) if bars else None
        last = bars[-1] if bars else None
        print(f"{sym}: {len(bars)} bars, last close "
              f"{last['close'] if last else None}, signal: {sig}")
    print("selftest done (no orders placed, no keys used)")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        main()
