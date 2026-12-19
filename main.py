#!/usr/bin/env python3
"""PrimeXBT PXTrader 2.0 Challenge Bot — Ricardo."""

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
    return os.getenv(name, str(default)).strip().lower() == "true"


LIVE = _env_bool("LIVE")
MODE = os.getenv("MODE", "demo").strip().lower()
ALLOW_LIVE = _env_bool("ALLOW_LIVE")
EXPECTED_ACCOUNT_ID = os.getenv("EXPECTED_ACCOUNT_ID", "").strip()
CONFIRM_BALANCE = _env_bool("CONFIRM_BALANCE")


# ==========================================
# PRIMEXBT API CREDENTIALS
# ==========================================

READ_KEY_ID = os.getenv("pxk_tNvMGVfGD64SeTaNnPzezC", "")
READ_SECRET = os.getenv("MC4CAQAwBQYDK2VwBCIEIOe50WFemgnKJ6tiW9Yc8HRRbXFHkmKStnD0uCLrbjY/", "")

TRADE_KEY_ID = os.getenv("TRADE_KEY_ID", "")
TRADE_SECRET = os.getenv("TRADE_SECRET", "")


# ==========================================
# TELEGRAM CREDENTIALS
# ==========================================

TELEGRAM_BOT_TOKEN = os.getenv("9079796256:AAHHcx10K5CZrx3j4pcXoDuFYul6y-c1fLk", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")


# ==========================================
# TRADING STRATEGY CONFIGURATION
# ==========================================

STATE_FILE = os.getenv("STATE_FILE", "state.json")

BASES = ["BTC", "ETH", "SOL", "XRP"]

RR = 3.0
RISK_USD = 0.50
MAX_OPEN = 2
DAILY_LIMIT = -1.50
MAX_DAILY_LOSSES = 3
TARGET_EQUITY = 100.0
MAX_LEVERAGE = 3
POLL_SECONDS = 60


ROUTES = {
    "time": "/v3/trading/time",
    "bars": "/v3/trading/bars",
    "metrics": "/v3/trading/metrics",
    "settings": "/v3/trading/instruments/settings",
    "settings_alt": "/v3/trading/settings",
    "quotes": "/v3/trading/quotes",
    "quotes_alt": "/v3/trading/instruments/quotes",
    "positions": "/v3/trading/positions",
    "orders_active": "/v3/trading/orders/active",
    "market_impact": "/v3/trading/orders/market/impact",
    "market_place": "/v3/trading/orders/market/place",
    "protective_set": "/v3/trading/positions/id/protective-order/set",
    "position_close": "/v3/trading/positions/id/close",
    "margin_settings": "/v3/trading/margin/settings",
    "margin_change": "/v3/trading/margin/change",
    "margin_change_alt": "/v3/trading/margin/settings/change",
}


def log(*a):
    print(
        datetime.datetime.now(datetime.timezone.utc).isoformat(),
        *a,
        flush=True
    )


_last_error_alert = 0.0


def notify(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False

    if "PASTE_" in TELEGRAM_BOT_TOKEN:
        return False

    if "PASTE_" in TELEGRAM_CHAT_ID:
        return False

    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text
            },
            timeout=10
        )

        return r.status_code == 200

    except Exception as e:
        log("Telegram error:", type(e).__name__)
        return False


def notify_error(text):
    global _last_error_alert

    if time.time() - _last_error_alert >= 1800:
        _last_error_alert = time.time()
        return notify(text)

    return False


class ApiError(Exception):

    def __init__(self, status, code, description):
        super().__init__(
            f"HTTP {status} {code}: {description}"
        )

        self.status = status
        self.code = code
        self.description = description


class PrimeXBT:

    def __init__(self):

        self.session = requests.Session()
        self._keys = {}

        for name, kid, secret in [
            ("read", READ_KEY_ID, READ_SECRET),
            ("trade", TRADE_KEY_ID, TRADE_SECRET)
        ]:

            if (
                kid
                and secret
                and "PASTE_" not in kid
                and "PASTE_" not in secret
            ):

                self._keys[name] = (
                    kid,
                    load_der_private_key(
                        base64.b64decode(secret),
                        password=None
                    )
                )

    def has(self, name):
        return name in self._keys

    @staticmethod
    def sign(
        private_key,
        method,
        path,
        query,
        timestamp_ms,
        body_bytes
    ):

        signed = "\n".join([
            method.upper(),
            path,
            query,
            str(timestamp_ms),
            hashlib.sha256(body_bytes).hexdigest()
        ])

        return base64.b64encode(
            private_key.sign(signed.encode())
        ).decode()

    @staticmethod
    def _unwrap(r):

        data = r.json()

        if not isinstance(data, dict):
            raise ValueError("Expected JSON object")

        if r.status_code >= 400:
            raise ApiError(
                r.status_code,
                data.get("code", "?"),
                data.get("description", "API error")
            )

        return data

    def public_get(self, path, params=None):

        return self._unwrap(
            self.session.get(
                BASE + path,
                params=params,
                timeout=20
            )
        )

    def call(
        self,
        key_name,
        method,
        path,
        body=None,
        query=""
    ):

        kid, key = self._keys[key_name]

        payload = (
            json.dumps(body).encode()
            if body is not None
            else b""
        )

        ts = int(time.time() * 1000)

        headers = {
            "X-API-KEY": kid,
            "X-API-TIMESTAMP": str(ts),
            "X-API-SIGNATURE": self.sign(
                key,
                method,
                path,
                query,
                ts,
                payload
            )
        }

        if payload:
            headers["Content-Type"] = "application/json"

        url = BASE + path

        if query:
            url += "?" + query

        return self._unwrap(
            self.session.request(
                method,
                url,
                data=payload or None,
                headers=headers,
                timeout=20
            )
        )

    def read_with_fallback(
        self,
        route_key,
        method="POST",
        body=None
    ):

        try:

            return self.call(
                "read",
                method,
                ROUTES[route_key],
                body
            )

        except ApiError as e:

            if (
                e.status == 404
                and route_key + "_alt" in ROUTES
            ):

                return self.call(
                    "read",
                    method,
                    ROUTES[route_key + "_alt"],
                    body
                )

            raise

    def metrics(self, key_name="read"):

        return self.call(
            key_name,
            "GET",
            ROUTES["metrics"]
        )

    def settings(self, symbols):

        return self.read_with_fallback(
            "settings",
            body={"symbols": symbols}
        )

    def quotes(self, symbols):

        return self.read_with_fallback(
            "quotes",
            body={"symbols": symbols}
        )

    def positions(self):

        return self.call(
            "read",
            "GET",
            ROUTES["positions"]
        )["positions"]

    def active_orders(self):

        return self.call(
            "read",
            "GET",
            ROUTES["orders_active"]
        )["orders"]

    def market_impact(self, body):

        return self.call(
            "read",
            "POST",
            ROUTES["market_impact"],
            body
        )

    def market_place(self, body):

        return self.call(
            "trade",
            "POST",
            ROUTES["market_place"],
            body
        )

    def protective_set(self, position_id, kind, price):

        return self.call(
            "trade",
            "POST",
            ROUTES["protective_set"],
            {
                "positionId": position_id,
                "type": kind,
                "price": price
            }
        )

    def close_position(
        self,
        position_id,
        client_order_id
    ):

        return self.call(
            "trade",
            "POST",
            ROUTES["position_close"],
            {
                "positionId": position_id,
                "clientOrderId": client_order_id
            }
        )

    def set_margin(self, symbol, leverage):

        body = {
            "symbol": symbol,
            "marginType": "ISOLATED",
            "leverage": leverage
        }

        try:

            return self.call(
                "trade",
                "POST",
                ROUTES["margin_change"],
                body
            )

        except ApiError as e:

            if e.status == 404:

                return self.call(
                    "trade",
                    "POST",
                    ROUTES["margin_change_alt"],
                    body
                )

            raise

    def bars(self, symbol, limit=300):

        return self.public_get(
            ROUTES["bars"],
            {
                "symbol": symbol,
                "barSize": "15M",
                "limit": limit
            }
        )["bars"]


# ==========================================
# ACCOUNT SAFETY
# ==========================================

def check_metrics(
    m,
    mode,
    allow_live,
    expected_account_id
):

    if mode == "demo":

        if (
            m.get("realMoney") is False
            and m.get("type") == "DEMO"
            and str(m.get("accountId", "")).startswith("D")
        ):

            return []

        return ["Invalid demo account"]

    if mode == "live":

        if (
            allow_live
            and expected_account_id
            and m.get("accountId") == expected_account_id
            and m.get("realMoney") is True
            and m.get("type") == "LIVE"
        ):

            return []

        return ["Live account guard failed"]

    return ["Invalid MODE"]


def check_balance(equity, mode, confirm_balance):

    problems = []
    warnings = []

    if mode == "live":

        if equity > 50 and not confirm_balance:
            problems.append(
                "Confirm live balance above $50"
            )

        if equity < 5:
            warnings.append("Equity below $5")

    return problems, warnings


def equity_of(m):

    return float(
        m["equity"]
        if m.get("equity") is not None
        else m["balance"]
    )


def verify_account(api):

    m = api.metrics()

    problems = check_metrics(
        m,
        MODE,
        ALLOW_LIVE,
        EXPECTED_ACCOUNT_ID
    )

    if api.has("trade"):

        t = api.metrics("trade")

        problems += check_metrics(
            t,
            MODE,
            ALLOW_LIVE,
            EXPECTED_ACCOUNT_ID
        )

        if t.get("accountId") != m.get("accountId"):

            problems.append(
                "Keys belong to different accounts"
            )

    p, w = check_balance(
        equity_of(m),
        MODE,
        CONFIRM_BALANCE
    )

    for warning in w + p:
        log(warning)

    if problems or (LIVE and p):

        raise SystemExit(
            "Account guard: " + "; ".join(problems + p)
        )

    log("=" * 60)
    log("ACCOUNT VERIFIED")
    log("MODE:", MODE)
    log("EQUITY:", equity_of(m))
    log("ORDERS ENABLED:", LIVE)
    log("RISK PER TRADE:", RISK_USD)
    log("DAILY LIMIT:", DAILY_LIMIT)
    log("TARGET EQUITY:", TARGET_EQUITY)
    log("=" * 60)

    return m


def resolve_symbols(api):

    candidates = [
        f"{b}/{q}"
        for b in BASES
        for q in ("USDT", "USD", "USDC")
    ]

    found = {}

    for s in api.settings(candidates)["symbols"]:

        b = s.get("base") or s["symbol"].split("/")[0]
        q = s.get("quote") or s["symbol"].split("/")[-1]

        if b not in BASES:
            continue

        rank = {
            "USDT": 0,
            "USD": 1,
            "USDC": 2
        }.get(q, 3)

        if b not in found or rank < found[b][0]:

            found[b] = (rank, s)

    return {
        b: s
        for b, (_, s) in found.items()
    }


# ==========================================
# ORIGINAL EMA50 / EMA200 STRATEGY
# ==========================================

def ema(vals, n):

    k = 2 / (n + 1)
    e = vals[0]
    out = []

    for v in vals:

        e = v * k + e * (1 - k)
        out.append(e)

    return out


def signal(bars, server_now_ms):

    bars = sorted(
        [
            b for b in bars
            if b["time"] + 15 * 60 * 1000 <= server_now_ms
        ],
        key=lambda b: b["time"]
    )

    if len(bars) < 220:
        return None

    o = [float(b["open"]) for b in bars]
    h = [float(b["high"]) for b in bars]
    l = [float(b["low"]) for b in bars]
    c = [float(b["close"]) for b in bars]

    e50 = ema(c, 50)
    e200 = ema(c, 200)

    i = len(c) - 1

    up = (
        c[i] > e200[i]
        and e50[i] > e200[i]
    )

    down = (
        c[i] < e200[i]
        and e50[i] < e200[i]
    )

    if (
        up
        and min(l[i - 4:i + 1]) <= e50[i] * 1.002
        and c[i] > e50[i]
        and c[i] > o[i]
        and c[i] > c[i - 1]
    ):

        side = "BUY"
        entry = c[i]
        stop = min(l[i - 4:i + 1]) * 0.999

    elif (
        down
        and max(h[i - 4:i + 1]) >= e50[i] * 0.998
        and c[i] < e50[i]
        and c[i] < o[i]
        and c[i] < c[i - 1]
    ):

        side = "SELL"
        entry = c[i]
        stop = max(h[i - 4:i + 1]) * 1.001

    else:
        return None

    dist = abs(entry - stop)

    if not 0.001 <= dist / entry <= 0.03:
        return None

    target = (
        entry + RR * dist
        if side == "BUY"
        else entry - RR * dist
    )

    return {
        "side": side,
        "entry": entry,
        "stop": stop,
        "target": target,
        "dist": dist,
        "candle_ts": int(bars[i]["time"])
    }


def floor_step(value, step):

    if not step:
        return float(value)

    return float(
        (
            Decimal(str(value)) / Decimal(str(step))
        ).to_integral_value(
            rounding=ROUND_DOWN
        ) * Decimal(str(step))
    )


def round_price(value, step):

    if not step:
        return float(value)

    return float(
        (
            Decimal(str(value)) / Decimal(str(step))
        ).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP
        ) * Decimal(str(step))
    )


# ==========================================
# STATE MANAGEMENT
# ==========================================

def load_state():

    s = {
        "day": None,
        "day_start_equity": None,
        "traded_candles": {},
        "halted": False,
        "day_losses": 0,
        "known_positions": {},
        "daily_halted": False
    }

    if os.path.exists(STATE_FILE):

        with open(STATE_FILE) as f:
            s.update(json.load(f))

    return s


def save_state(s):

    with open(STATE_FILE + ".tmp", "w") as f:

        json.dump(s, f, indent=2)
        f.flush()
        os.fsync(f.fileno())

    os.replace(
        STATE_FILE + ".tmp",
        STATE_FILE
    )


def position_upl(p):

    for k in (
        "upl",
        "unrealizedPnl",
        "unrealisedPnl",
        "pnl",
        "profit"
    ):

        try:
            return float(p[k])

        except (KeyError, TypeError, ValueError):
            pass

    return None


def update_loss_tracking(state, positions):

    current = {
        str(
            p.get("id")
            or p.get("positionId")
            or p["symbol"]
        ): {
            "symbol": p["symbol"],
            "upl": position_upl(p)
        }
        for p in positions
    }

    losses = 0

    for pid, old in state.get(
        "known_positions", {}
    ).items():

        if pid not in current:

            upl = old.get("upl")

            if upl is not None and upl < 0:
                losses += 1

            notify(
                f"Position closed: {old['symbol']}\n"
                f"Last observed unrealized P&L: {upl}\n"
                "Not confirmed realized P&L."
            )

    state["known_positions"] = current

    state["day_losses"] = (
        state.get("day_losses", 0) + losses
    )

    return losses


# ==========================================
# STOP LOSS AND TAKE PROFIT PROTECTION
# ==========================================

def protection_ok(pos, sig, price_step):

    tol = max(
        float(price_step or 0) * 0.51,
        1e-9
    )

    try:

        return (
            abs(
                float(pos["stopLossPrice"])
                - round_price(sig["stop"], price_step)
            ) <= tol
            and abs(
                float(pos["takeProfitPrice"])
                - round_price(sig["target"], price_step)
            ) <= tol
        )

    except (KeyError, TypeError, ValueError):

        return False


def find_position(
    api,
    symbol,
    client_order_id=None
):

    found = False

    if client_order_id:

        found = any(
            o.get("clientOrderId") == client_order_id
            for o in api.active_orders()
        )

    position = next(
        (
            p for p in api.positions()
            if p["symbol"] == symbol
        ),
        None
    )

    return position, found


def ensure_protection(api, symbol, sig, spec):

    step = spec.get("minPriceStep")
    pos = None

    try:

        for _ in range(5):

            pos, _ = find_position(api, symbol)

            if pos and protection_ok(pos, sig, step):

                log("Protection verified:", symbol)
                return True

            time.sleep(2)

        if pos:

            pid = pos.get("id") or pos["positionId"]

            api.protective_set(
                pid,
                "STOP_LOSS",
                round_price(sig["stop"], step)
            )

            api.protective_set(
                pid,
                "TAKE_PROFIT",
                round_price(sig["target"], step)
            )

            for _ in range(5):

                p, _ = find_position(api, symbol)

                if p and protection_ok(p, sig, step):

                    log("Protection attached:", symbol)
                    return True

                time.sleep(2)

    except Exception as e:

        log("Protection error:", type(e).__name__)

    notify(
        f"CRITICAL: {symbol} protection unverified.\n"
        "Check account immediately."
    )

    try:

        p, _ = find_position(api, symbol)

        if p:

            api.close_position(
                p.get("id") or p["positionId"],
                "pxbot-close-" + uuid.uuid4().hex[:12]
            )

    except Exception:

        notify(
            f"CRITICAL: {symbol} emergency close failed.\n"
            "Check manually now."
        )

    return False


# ==========================================
# ORDER EXECUTION
# ==========================================

def place(api, spec, sig, equity, state):

    symbol = spec["symbol"]
    step = spec.get("minPriceStep")

    qty = floor_step(
        RISK_USD / sig["dist"],
        spec.get("qtyStep")
    )

    if qty <= 0:
        return False

    if (
        spec.get("minQty")
        and qty < float(spec["minQty"])
    ):

        log("SKIP:", symbol, "quantity below minimum")
        return False

    client_id = (
        f"pxbot-{sig['candle_ts']}-"
        f"{uuid.uuid4().hex[:8]}"
    )[:36]

    body = {
        "symbol": symbol,
        "side": sig["side"],
        "qty": qty,
        "takeProfit": round_price(sig["target"], step),
        "stopLoss": round_price(sig["stop"], step),
        "clientOrderId": client_id
    }

    if LIVE:

        lev = min(
            MAX_LEVERAGE,
            int(
                spec.get("maxLeverage")
                or MAX_LEVERAGE
            )
        )

        api.set_margin(symbol, lev)

    impact = api.market_impact(body)

    log("IMPACT", symbol, impact)

    if impact.get("resolutionLevel") == "ERROR":

        log("SKIP: impact resolution error")
        return False

    if (
        impact.get("stopLossPl") is None
        or abs(float(impact["stopLossPl"])) > RISK_USD
    ):

        log("SKIP: stop loss exceeds planned risk")
        return False

    if not LIVE:

        notify(
            f"DRY RUN: {symbol} {sig['side']}\n"
            f"Quantity: {qty}\n"
            f"Entry: {sig['entry']}\n"
            f"Stop loss: {sig['stop']}\n"
            f"Take profit: {sig['target']}\n"
            f"Risk: ${RISK_USD:.2f}\n"
            "No real order placed."
        )

        return True

    if (
        impact.get("leverage") is None
        or float(impact["leverage"]) > MAX_LEVERAGE
    ):

        log("SKIP: leverage not verified")
        return False

    state["halted"] = True
    state["pending_order"] = body

    save_state(state)

    try:

        api.market_place(body)

    except Exception as e:

        log(
            "Order outcome uncertain; never resending",
            type(e).__name__
        )

        time.sleep(3)

    if not ensure_protection(api, symbol, sig, spec):

        raise SystemExit(
            "HALTED: order outcome or protection "
            "unverified. Check account manually."
        )

    state["halted"] = False
    state.pop("pending_order", None)

    state["traded_candles"][
        symbol.split("/")[0]
    ] = sig["candle_ts"]

    save_state(state)

    notify(
        f"ORDER PROTECTED: {symbol} {sig['side']}\n"
        f"Quantity: {qty}\n"
        f"Stop loss: {sig['stop']}\n"
        f"Take profit: {sig['target']}\n"
        f"Planned risk: ${RISK_USD:.2f}"
    )

    return True


# ==========================================
# MAIN BOT LOOP
# ==========================================

def main():

    log("PrimeXBT Challenge Bot Starting")

    api = PrimeXBT()

    if not api.has("read"):

        raise SystemExit(
            "Missing READ_KEY_ID or READ_SECRET"
        )

    if LIVE and not api.has("trade"):

        raise SystemExit(
            "Missing TRADE_KEY_ID or TRADE_SECRET"
        )

    m = verify_account(api)
    specs = resolve_symbols(api)
    state = load_state()

    if state.get("halted"):

        raise SystemExit(
            "Persistent safety halt. "
            "Inspect account before resetting state."
        )

    notify(
        "PrimeXBT Challenge Bot Started\n"
        f"Mode: {MODE}\n"
        f"Orders enabled: {LIVE}\n"
        f"Equity: ${equity_of(m):.2f}\n"
        f"Risk per trade: ${RISK_USD:.2f}\n"
        f"Daily limit: ${DAILY_LIMIT:.2f}\n"
        f"Target: ${TARGET_EQUITY:.2f}"
    )

    while True:

        try:

            now = api.public_get(
                ROUTES["time"]
            )["serverTime"]

            equity = equity_of(api.metrics())

            today = datetime.datetime.now(
                datetime.timezone.utc
            ).strftime("%Y-%m-%d")

            if state["day"] != today:

                state.update(
                    day=today,
                    day_start_equity=equity,
                    day_losses=0,
                    halt_alerted=False,
                    daily_halted=False
                )

                save_state(state)

                log(
                    f"New day: {today}. "
                    f"Equity: ${equity:.2f}"
                )

            pnl = equity - state["day_start_equity"]

            positions = api.positions()

            update_loss_tracking(
                state,
                positions
            )

            if (
                pnl <= DAILY_LIMIT
                or state["day_losses"] >= MAX_DAILY_LOSSES
            ):

                state["daily_halted"] = True

            if equity >= TARGET_EQUITY:

                state["target_alerted"] = True

            save_state(state)

            log(
                f"Equity ${equity:.2f} | "
                f"Day P&L ${pnl:+.2f} | "
                f"Open positions {len(positions)} | "
                f"Daily halt {state['daily_halted']}"
            )

            if (
                state["daily_halted"]
                and not state.get("halt_alerted")
            ):

                notify(
                    "DAILY TRADING HALTED\n"
                    f"Daily P&L: ${pnl:+.2f}\n"
                    f"Estimated losses: {state['day_losses']}\n"
                    "No new trades today."
                )

                state["halt_alerted"] = True

                save_state(state)

            if state.get("target_alerted"):

                log("TARGET EQUITY REACHED")

                if not positions:

                    notify(
                        "CHALLENGE TARGET REACHED\n"
                        f"Equity: ${equity:.2f}\n"
                        "Bot stopped."
                    )

                    return

            elif not state["daily_halted"]:

                slots = (
                    len(positions) + len(api.active_orders())
                    if LIVE
                    else len(positions)
                )

                for b in BASES:

                    if slots >= MAX_OPEN:
                        break

                    if b not in specs:
                        continue

                    spec = specs[b]
                    symbol = spec["symbol"]

                    if any(
                        p["symbol"] == symbol
                        for p in positions
                    ):

                        continue

                    sig = signal(
                        api.bars(symbol),
                        now
                    )

                    if not sig:
                        continue

                    if (
                        state["traded_candles"].get(b)
                        == sig["candle_ts"]
                    ):

                        continue

                    log(
                        "SIGNAL",
                        symbol,
                        sig["side"],
                        sig["entry"]
                    )

                    if place(
                        api,
                        spec,
                        sig,
                        equity,
                        state
                    ):

                        state["traded_candles"][
                            b
                        ] = sig["candle_ts"]

                        save_state(state)

                        slots += 1

                        if LIVE:

                            positions = api.positions()

                            slots = max(
                                slots,
                                len(positions)
                                + len(api.active_orders())
                            )

            save_state(state)

        except SystemExit:

            raise

        except Exception as e:

            log(
                "ERROR",
                type(e).__name__,
                str(e)
            )

            notify_error(
                "Bot error: " + type(e).__name__
            )

            if state.get("halted"):

                raise SystemExit(
                    "Persistent safety halt"
                )

        time.sleep(POLL_SECONDS)


# ==========================================
# OFFLINE SELF TEST
# ==========================================

def selftest():

    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey
    )

    key = Ed25519PrivateKey.generate()

    body = b"{}"
    path = ROUTES["market_place"]

    signature = PrimeXBT.sign(
        key,
        "POST",
        path,
        "",
        123,
        body
    )

    signed = "\n".join([
        "POST",
        path,
        "",
        "123",
        hashlib.sha256(body).hexdigest()
    ]).encode()

    key.public_key().verify(
        base64.b64decode(signature),
        signed
    )

    assert not check_metrics(
        {
            "realMoney": False,
            "type": "DEMO",
            "accountId": "D1"
        },
        "demo",
        False,
        ""
    )

    assert check_metrics(
        {
            "realMoney": True,
            "type": "LIVE",
            "accountId": "L1"
        },
        "demo",
        False,
        ""
    )

    assert floor_step(0.57, 0.1) == 0.5
    assert signal([], 0) is None
    assert RISK_USD == 0.50
    assert DAILY_LIMIT == -1.50

    print(
        "Offline selftest passed. "
        "No API calls or orders."
    )


if __name__ == "__main__":

    if "--selftest" in sys.argv:
        selftest()
    else:
        main()
