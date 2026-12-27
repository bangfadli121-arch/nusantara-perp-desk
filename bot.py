#!/usr/bin/env python3
"""Nusantara Perp Desk - paper perpetuals bot for predicted.gg.

Strategy: multi-timeframe EMA momentum (15m + 1h) on the liquid Hyperliquid
perps listed by predicted.gg. Long and short, small notional per position,
hard take-profit / stop-loss / trailing lock, daily profit lock and loss
stop, funding guard, and a small fill-guarantee trade if no fill happens
for a long stretch. Paper only: predicted.gg is a simulation, no real
money moves.

All HTTP goes through curl subprocesses (the VM's urllib stack drops
connections to this host; curl is reliable). The client_order_id counter
lives in the state file and only ever moves forward, so an idempotency
key is never reused with a different order body.
"""
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

API = "https://api.predicted.gg"
HL = "https://api.hyperliquid.xyz/info"
CREDS_PATH = os.environ.get(
    "PREDICTED_CREDS",
    os.path.expanduser("~/.config/predicted/predicted-perps-week-01.json"))
STATE_PATH = os.environ.get(
    "PERPS_STATE",
    os.path.expanduser(
        "~/workspace/makefun/predicted-races/perps-week-state.json"))
COMMIT8 = os.environ.get("RACE_COMMIT8", "").strip()

# coin -> (predicted symbol, qty increment)
UNIVERSE = {
    "BTC": ("BTC-PERP.HYPERLIQUID", 0.00001),
    "ETH": ("ETH-PERP.HYPERLIQUID", 0.0001),
    "SOL": ("SOL-PERP.HYPERLIQUID", 0.01),
    "HYPE": ("HYPE-PERP.HYPERLIQUID", 0.01),
    "ZEC": ("ZEC-PERP.HYPERLIQUID", 0.01),
    "NEAR": ("NEAR-PERP.HYPERLIQUID", 0.1),
    "XRP": ("XRP-PERP.HYPERLIQUID", 1.0),
}
MAX_POSITIONS = 3
BASE_NOTIONAL = 9000.0
MAX_NOTIONAL = 12000.0
GUARANTEE_NOTIONAL = 3000.0
TP_PCT = 0.0075
SL_PCT = 0.0035
DAILY_LOCK = 250.0
DAILY_STOP = -180.0
MAX_HOLD_S = 6 * 3600
COOLDOWN_S = 30 * 60
CYCLE_S = 60


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def curl_json(url, method="GET", body=None, api_key=None, timeout=30):
    """One HTTP call via curl. Returns (status, parsed_json_or_none)."""
    args = ["curl", "-s", "-m", str(timeout), "-w", "\n%{http_code}",
            "-X", method]
    if api_key:
        args += ["-H", f"Authorization: Bearer {api_key}"]
    if body is not None:
        args += ["-H", "Content-Type: application/json",
                 "-d", json.dumps(body)]
    args.append(url)
    try:
        r = subprocess.run(args, capture_output=True, text=True,
                           timeout=timeout + 10)
    except Exception as e:  # curl itself failed to run / timed out
        log(f"curl error {method} {url}: {e}")
        return 0, None
    text, _, code = r.stdout.rpartition("\n")
    try:
        status = int(code)
    except ValueError:
        return 0, None
    try:
        return status, json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        log(f"non-json reply {method} {url} HTTP {status}: {text[:200]}")
        return status, None


def api(path, method="GET", body=None, api_key=None, retries=3):
    delay = 2
    for attempt in range(retries):
        status, data = curl_json(API + path, method, body, api_key)
        if status and status < 500:
            return status, data
        if attempt < retries - 1:
            time.sleep(delay)
            delay *= 2
    return status, data


def hl(payload):
    status, data = curl_json(HL, "POST", payload)
    return data if status == 200 else None


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def fresh_state(now):
    return {
        "counter": 0,               # client_order_id sequence, monotonic
        "started_at": now,
        "last_fill_at": None,
        "fills_seen": 0,
        "positions_meta": {},       # symbol -> entry info we opened
        "cooldown_until": {},       # symbol -> epoch
        "day": None,                # UTC date of day_start_equity
        "day_start_equity": None,
        "day_locked": False,
    }


# ---------------------------------------------------------------- market
def ema(values, period):
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    out = sum(values[:period]) / period
    for v in values[period:]:
        out = v * k + out * (1 - k)
    return out


def candles(coin, interval, count):
    span_ms = {"15m": 900_000, "1h": 3_600_000}[interval]
    now_ms = int(time.time() * 1000)
    data = hl({"type": "candleSnapshot", "req": {
        "coin": coin, "interval": interval,
        "startTime": now_ms - span_ms * count, "endTime": now_ms}})
    if not isinstance(data, list) or len(data) < 25:
        return None
    return [float(c["c"]) for c in data]


def funding_rates():
    data = hl({"type": "metaAndAssetCtxs"})
    rates = {}
    if isinstance(data, list) and len(data) == 2:
        for uni, ctx in zip(data[0].get("universe", []), data[1]):
            if uni.get("name") in UNIVERSE:
                try:
                    rates[uni["name"]] = float(ctx.get("funding", 0))
                except (TypeError, ValueError):
                    pass
    return rates


def signal(coin):
    """Return (direction, strength, price) or (0, 0, price|None).

    direction +1 long / -1 short. Needs 15m EMA alignment plus momentum;
    1h alignment confirms, or a strong 15m move overrides a flat 1h.
    """
    c15 = candles(coin, "15m", 60)
    c1h = candles(coin, "1h", 60)
    if not c15 or not c1h:
        return 0, 0.0, None
    price = c15[-1]
    fast15, slow15 = ema(c15, 9), ema(c15, 21)
    fast1h, slow1h = ema(c1h, 9), ema(c1h, 21)
    if None in (fast15, slow15, fast1h, slow1h):
        return 0, 0.0, price
    mom15 = price / c15[-5] - 1.0        # ~1h of 15m candles
    mom1h = c1h[-1] / c1h[-5] - 1.0      # ~4h
    trend15 = 1 if fast15 > slow15 else -1
    trend1h = 1 if fast1h > slow1h else -1
    sep15 = abs(fast15 / slow15 - 1.0)
    if trend15 == 1 and mom15 >= 0.0012 and (trend1h == 1 or mom15 >= 0.0035):
        return 1, min(1.0, mom15 / 0.004 + sep15 / 0.002), price
    if trend15 == -1 and mom15 <= -0.0012 and (trend1h == -1 or mom15 <= -0.0035):
        return -1, min(1.0, -mom15 / 0.004 + sep15 / 0.002), price
    return 0, 0.0, price


# ---------------------------------------------------------------- account
def get_account(api_key):
    status, data = api("/v1/account", api_key=api_key)
    return data if status == 200 and isinstance(data, dict) else None


def equity_of(account):
    if not account:
        return None
    for key in ("equity", "total_equity", "net_liquidation"):
        if account.get(key) is not None:
            return float(account[key])
    if account.get("cash") is not None:
        return float(account["cash"])
    return None


def get_positions(api_key):
    status, data = api("/v1/positions", api_key=api_key)
    if status != 200 or not isinstance(data, dict):
        return None
    out = {}
    for item in data.get("items", []):
        sym = item.get("symbol")
        qty = float(item.get("qty", item.get("quantity", 0)) or 0)
        if sym and qty != 0:
            entry = item.get("avg_cost") or item.get("avg_entry_price") \
                or item.get("entry_price") or item.get("avg_price")
            out[sym] = {"qty": qty,
                        "entry": float(entry) if entry else None,
                        "raw": item}
    return out


def place_order(api_key, state, symbol, side, qty, effect):
    """Place a market order with a fresh, persisted client_order_id.

    The counter is incremented and saved BEFORE the request, so a crash
    can never reuse the same id for a different order.
    """
    state["counter"] = int(state.get("counter", 0)) + 1
    save_state(state)
    client_id = f"mf1.{COMMIT8}.{state['counter']}"
    qty_str = f"{qty:.8f}".rstrip("0").rstrip(".")
    body = {
        "client_order_id": client_id,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "qty": qty_str,
        "type": "market",
        "time_in_force": "gtc",
        "position_effect": effect,
    }
    status, data = api("/v1/orders", "POST", body, api_key, retries=1)
    # The venue answers 202 Accepted; the fill lands asynchronously and
    # is confirmed by polling the order below.
    if status not in (200, 201, 202) or not isinstance(data, dict):
        log(f"order {client_id} {side} {qty_str} {symbol} {effect} "
            f"-> HTTP {status}: {str(data)[:300]}")
        return None
    order = data.get("order", data)
    # Poll briefly until the fill lands.
    for _ in range(6):
        if order.get("status") in ("filled", "cancelled", "rejected",
                                   "expired"):
            break
        time.sleep(2)
        s2, d2 = api(f"/v1/orders/{order.get('id')}", api_key=api_key)
        if s2 == 200 and isinstance(d2, dict):
            order = d2.get("order", d2)
    filled = float(order.get("filled_qty") or 0)
    log(f"order {client_id} {side} {qty_str} {symbol} {effect} -> "
        f"{order.get('status')} filled={filled} "
        f"avg={order.get('avg_fill_price')}")
    if filled > 0:
        state["fills_seen"] = int(state.get("fills_seen", 0)) + 1
        state["last_fill_at"] = time.time()
        save_state(state)
    return order


def round_qty(notional, price, increment):
    qty = int((notional / price) / increment) * increment
    return round(qty, 8)


# ---------------------------------------------------------------- cycle
def manage_positions(api_key, state, positions, prices, now, force_flat):
    """TP / SL / trailing / reversal / max-hold exits. Returns symbols closed."""
    closed = []
    meta = state.setdefault("positions_meta", {})
    for sym, pos in list(positions.items()):
        coin = sym.split("-")[0]
        price = prices.get(coin)
        m = meta.get(sym, {})
        entry = m.get("entry") or pos.get("entry")
        if not price or not entry:
            continue
        direction = 1 if pos["qty"] > 0 else -1
        ret = direction * (price / entry - 1.0)
        peak = max(float(m.get("peak_ret", 0.0)), ret)
        m["peak_ret"] = peak
        tp = 0.0045 if m.get("guarantee") else TP_PCT
        sl = -0.0030 if m.get("guarantee") else -SL_PCT
        reason = None
        if force_flat:
            reason = "daily-lock-flat"
        elif ret >= tp:
            reason = f"take-profit {ret:+.3%}"
        elif ret <= sl:
            reason = f"stop-loss {ret:+.3%}"
        elif peak >= 0.004 and ret <= peak - 0.0025:
            reason = f"trailing peak {peak:+.3%} now {ret:+.3%}"
        elif now - float(m.get("opened_at", now)) > MAX_HOLD_S:
            reason = "max-hold"
        if reason:
            side = "sell" if direction > 0 else "buy"
            order = place_order(api_key, state, sym, side,
                                abs(pos["qty"]), "close")
            if order and float(order.get("filled_qty") or 0) > 0:
                log(f"closed {sym} ({reason}) ret={ret:+.3%}")
                meta.pop(sym, None)
                state.setdefault("cooldown_until", {})[sym] = \
                    now + COOLDOWN_S
                closed.append(sym)
    return closed


def run_cycle(api_key, state, dry=False):
    now = time.time()
    account = get_account(api_key)
    equity = equity_of(account)
    positions = get_positions(api_key)
    if equity is None or positions is None:
        log("account/positions unavailable, skipping cycle")
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if state.get("day") != today:
        state["day"] = today
        state["day_start_equity"] = equity
        state["day_locked"] = False
        log(f"new UTC day {today}, start equity {equity:.2f}")
    day_pnl = equity - float(state["day_start_equity"])
    if not state.get("day_locked") and (day_pnl >= DAILY_LOCK
                                        or day_pnl <= DAILY_STOP):
        state["day_locked"] = True
        log(f"daily {'lock' if day_pnl > 0 else 'stop'} hit: "
            f"day_pnl {day_pnl:+.2f}, flattening, no new entries today")

    signals = {}
    prices = {}
    # Fetch all coins in parallel: sequential curl calls made one cycle
    # take ~30s, which is too slow to react to a stop-loss level.
    with ThreadPoolExecutor(max_workers=len(UNIVERSE)) as pool:
        results = dict(zip(UNIVERSE, pool.map(signal, UNIVERSE)))
    for coin, (direction, strength, price) in results.items():
        if price:
            prices[coin] = price
        signals[coin] = (direction, strength)
    funding = funding_rates()
    log("equity %.2f day_pnl %+.2f positions %s signals %s" % (
        equity, day_pnl, sorted(positions),
        {c: s[0] for c, s in signals.items() if s[0]}))

    # Adopt any live position we have no meta for (e.g. opened before a
    # restart) so TP/SL/trailing management always has an entry price.
    meta0 = state.setdefault("positions_meta", {})
    for sym, pos in positions.items():
        if sym not in meta0 and pos.get("entry"):
            opened = pos["raw"].get("opened_at")
            try:
                opened_ts = datetime.fromisoformat(
                    opened.replace("Z", "+00:00")).timestamp()
            except (AttributeError, ValueError):
                opened_ts = now
            meta0[sym] = {"entry": pos["entry"], "opened_at": opened_ts,
                          "peak_ret": 0.0, "guarantee": False,
                          "coin": sym.split("-")[0]}
            if not state.get("fills_seen"):
                state["fills_seen"] = 1
                state["last_fill_at"] = opened_ts
            log(f"adopted position {sym} entry={pos['entry']}")
    save_state(state)

    if dry:
        for coin, (d, s) in signals.items():
            log(f"dry {coin} dir={d} strength={s:.2f} "
                f"price={prices.get(coin)} funding={funding.get(coin)}")
        return

    # Reversal exits: 15m trend flipped hard against an open position.
    meta = state.setdefault("positions_meta", {})
    for sym, pos in list(positions.items()):
        coin = sym.split("-")[0]
        direction = 1 if pos["qty"] > 0 else -1
        sig_dir = signals.get(coin, (0, 0))[0]
        if sig_dir == -direction:
            side = "sell" if direction > 0 else "buy"
            order = place_order(api_key, state, sym, side,
                                abs(pos["qty"]), "close")
            if order and float(order.get("filled_qty") or 0) > 0:
                log(f"closed {sym} (signal reversal)")
                meta.pop(sym, None)
                state.setdefault("cooldown_until", {})[sym] = \
                    now + COOLDOWN_S
                positions.pop(sym, None)

    closed = manage_positions(api_key, state, positions, prices, now,
                              force_flat=bool(state.get("day_locked")))
    for sym in closed:
        positions.pop(sym, None)
    save_state(state)

    if state.get("day_locked") or len(positions) >= MAX_POSITIONS:
        return

    # Entries, strongest signal first.
    ranked = sorted(((s, c, d) for c, (d, s) in signals.items() if d),
                    reverse=True)
    for strength, coin, direction in ranked:
        if len(positions) >= MAX_POSITIONS:
            break
        symbol, increment = UNIVERSE[coin]
        if symbol in positions:
            continue
        if now < float(state.get("cooldown_until", {}).get(symbol, 0)):
            continue
        fund = funding.get(coin, 0.0)
        if direction > 0 and fund > 0.0001:   # crowded long, paying up
            log(f"skip long {coin}: funding {fund:.5f}/h too positive")
            continue
        if direction < 0 and fund < -0.0001:  # crowded short
            log(f"skip short {coin}: funding {fund:.5f}/h too negative")
            continue
        price = prices[coin]
        notional = min(MAX_NOTIONAL,
                       BASE_NOTIONAL * (0.7 + 0.5 * strength))
        notional = min(notional, 0.25 * equity)
        qty = round_qty(notional, price, increment)
        if qty <= 0:
            continue
        side = "buy" if direction > 0 else "sell"
        order = place_order(api_key, state, symbol, side, qty, "open")
        if order and float(order.get("filled_qty") or 0) > 0:
            entry = float(order.get("avg_fill_price") or price)
            meta[symbol] = {"entry": entry, "opened_at": now,
                            "peak_ret": 0.0, "guarantee": False,
                            "coin": coin}
            positions[symbol] = {"qty": direction * qty, "entry": entry}
            save_state(state)

    # Fill guarantee: never let a quiet tape starve the fill count.
    last_fill = state.get("last_fill_at")
    idle = now - (last_fill or state.get("started_at", now))
    first_wait = 45 * 60 if not state.get("fills_seen") else 12 * 3600
    if not positions and idle > first_wait and not state.get("day_locked"):
        coin = "BTC"
        symbol, increment = UNIVERSE[coin]
        price = prices.get(coin)
        if price:
            direction = signals[coin][0] or 1
            qty = round_qty(GUARANTEE_NOTIONAL, price, increment)
            side = "buy" if direction > 0 else "sell"
            log(f"fill-guarantee {side} {qty} {symbol} after "
                f"{idle / 60:.0f}m without a fill")
            order = place_order(api_key, state, symbol, side, qty, "open")
            if order and float(order.get("filled_qty") or 0) > 0:
                entry = float(order.get("avg_fill_price") or price)
                meta[symbol] = {"entry": entry, "opened_at": now,
                                "peak_ret": 0.0, "guarantee": True,
                                "coin": coin}
                save_state(state)


def main():
    dry = "--dry" in sys.argv
    once = "--once" in sys.argv
    with open(CREDS_PATH) as f:
        creds = json.load(f)
    api_key = creds["api_key"]
    state = load_state() or fresh_state(time.time())
    if "counter" not in state:
        state = {**fresh_state(time.time()), **state}
    save_state(state)
    if not dry and len(COMMIT8) != 8:
        log("RACE_COMMIT8 (8 chars) is required for live paper trading")
        return 2
    log(f"start handle={creds.get('handle')} commit8={COMMIT8 or '-'} "
        f"counter={state['counter']} dry={dry}")
    while True:
        try:
            run_cycle(api_key, state, dry=dry)
        except Exception as e:  # one bad cycle must not kill the bot
            log(f"cycle error: {type(e).__name__}: {e}")
        if once:
            return 0
        time.sleep(CYCLE_S)


if __name__ == "__main__":
    sys.exit(main())
