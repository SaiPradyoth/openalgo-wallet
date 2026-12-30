"""
Wallet-managed EMA crossover, intraday.

A deliberately simpler sibling of ema_crossover.py: same EMA-crossover idea
(long when the fast EMA crosses above the slow EMA, short on the cross back
down, decided on closed bars only), but every order is sized and gated
against a named wallet tier (services/wallet/guard.py) instead of the full
openalgo-strategy-kit's risk engine. Use this one when you want the wallet's
capital ring-fence to be the thing deciding whether an order goes out at
all; use ema_crossover.py when you want the kit's stop/target/trailing
engine and already trust the position sizing elsewhere.

This talks to OpenAlgo's REST API directly (not through the openalgo SDK's
write methods), specifically so it can pass the wallet_tier field the
guard checks for. SDK read methods (history, quotes) are still used - they
are the documented, stable surface; only the order-placing calls are made
directly, because this needs a field (wallet_tier) the SDK may not forward.

Three things this script will NOT do, by design:
  - Trade more than WALLET_TIER's current share of the wallet allows. The
    guard enforces this server-side regardless of what QUANTITY says here;
    a rejected order is logged and skipped, never retried with a smaller
    size automatically (that is a choice worth making deliberately, not
    silently).
  - Place more than one order within the wallet's configured
    min_seconds_between_orders. That ceiling exists to keep a self-use
    deployment under SEBI's retail-algo 10-orders/second threshold; this
    script does not try to get around it.
  - Go live before the wallet has been explicitly switched to Live mode
    with its acknowledgement text, at /wallet. Until then every order this
    script sends is refused by the guard with a message saying so, even if
    OpenAlgo's own global Analyzer Mode toggle is off.

Host it at /python: Add Strategy, choose this file, set WALLET_TIER to a
tier name you have already configured at /wallet, exchange NSE.
"""

import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

import pandas as pd
import pytz
import requests
from openalgo import api as OpenAlgoClient

#: Market-hours decisions are always made in IST, never the host machine's own
#: clock - a server (or a trader's laptop) set to any other timezone would
#: otherwise compare the wrong wall-clock time against ENTRY_START/END.
IST = pytz.timezone("Asia/Kolkata")

# -----------------------------------------------------------------------------
# OpenAlgo connection. /python fills these in by itself; to run the file
# somewhere else, put your own values in here instead.
# -----------------------------------------------------------------------------

API_KEY = os.getenv("OPENALGO_API_KEY", "")
HOST = os.getenv("HOST_SERVER") or os.getenv("OPENALGO_HOST", "http://127.0.0.1:5000")

# -----------------------------------------------------------------------------
# Strategy settings
# -----------------------------------------------------------------------------

STRATEGY_NAME = "Wallet EMA Crossover"
SYMBOL = "SBIN"
EXCHANGE = "NSE"
PRODUCT = "MIS"  # MIS intraday, CNC delivery, NRML F&O carry-forward
INTERVAL = "5m"
QUANTITY = 1  # the size the guard sizes against; it may still refuse this

# The wallet tier this script draws capital from. Configure it at /wallet
# first - the guard refuses every order with an unconfigured tier name.
WALLET_TIER = "safe"

FAST = 9
SLOW = 21

ENTRY_START = "09:30"
ENTRY_END = "14:30"
SQUARE_OFF = "15:10"

POLL_SECONDS = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("wallet_strategy")


def ok(response):
    return isinstance(response, dict) and response.get("status") == "success"


def why(response):
    if isinstance(response, dict):
        return str(response.get("message") or response.get("error") or response)[:300]
    return str(response)[:300]


def connect():
    if not API_KEY:
        raise SystemExit(
            "No OpenAlgo API key. /python provides it once a key exists at /apikey."
        )
    return OpenAlgoClient(api_key=API_KEY, host=HOST.rstrip("/"))


@dataclass
class Holding:
    side: str | None = None  # "BUY" or "SELL"
    quantity: int = 0
    entry: float = 0.0


def in_window(now, start, end, square_off):
    clock = now.time()
    s = datetime.strptime(start, "%H:%M").time()
    e = datetime.strptime(end, "%H:%M").time()
    sq = datetime.strptime(square_off, "%H:%M").time()
    return s <= clock <= e and clock < sq


def place_smart_order(action, quantity, position_size):
    """Place a smart order with wallet_tier in the body, so the wallet guard
    (services/wallet/guard.py, via services/place_smart_order_service.py)
    checks and reserves capital before this reaches the sandbox or broker.
    """
    payload = {
        "apikey": API_KEY,
        "strategy": STRATEGY_NAME,
        "symbol": SYMBOL,
        "exchange": EXCHANGE,
        "action": action,
        "pricetype": "MARKET",
        "product": PRODUCT,
        "quantity": quantity,
        "position_size": position_size,
        "wallet_tier": WALLET_TIER,
    }
    try:
        resp = requests.post(f"{HOST}/api/v1/placesmartorder", json=payload, timeout=15)
        return resp.json()
    except Exception:
        log.exception("Could not reach OpenAlgo to place an order")
        return {"status": "error", "message": "request failed"}


def release_wallet(capital_amount, realized_pnl, broker_order_id=None):
    payload = {
        "apikey": API_KEY,
        "wallet_tier": WALLET_TIER,
        "capital_amount": capital_amount,
        "realized_pnl": realized_pnl,
        "symbol": SYMBOL,
        "exchange": EXCHANGE,
        "broker_order_id": broker_order_id,
        "strategy": STRATEGY_NAME,
        "reason": "Exit confirmed by strategy.",
    }
    try:
        resp = requests.post(f"{HOST}/api/v1/wallet/release", json=payload, timeout=15)
        if not ok(resp.json()):
            log.warning("Wallet release did not succeed: %s", why(resp.json()))
    except Exception:
        log.exception("Could not reach OpenAlgo to release the wallet reservation")


def wait_for_fill(client, order_id, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        reply = client.orderstatus(order_id=order_id, strategy=STRATEGY_NAME)
        if ok(reply):
            data = reply.get("data") or {}
            status = str(data.get("order_status") or "").lower()
            if status == "complete":
                return float(data.get("average_price") or 0) or None
            if status in ("rejected", "cancelled"):
                log.error("Order %s was %s", order_id, status)
                return None
        time.sleep(1.0)
    log.warning("Order %s was not confirmed within %.0fs", order_id, timeout)
    return None


def ema_signals(df):
    fast = df["close"].ewm(span=FAST, adjust=False).mean()
    slow = df["close"].ewm(span=SLOW, adjust=False).mean()
    cross_up = (fast.shift(1) <= slow.shift(1)) & (fast > slow)
    cross_down = (fast.shift(1) >= slow.shift(1)) & (fast < slow)
    return cross_up, cross_down


def run():
    client = connect()
    status = client.analyzerstatus()
    if ok(status) and status.get("data", {}).get("analyze_mode"):
        log.info("Analyzer Mode is on: orders go to the Sandbox, not a real broker.")
    else:
        log.warning("Analyzer Mode is off: orders are live if the wallet is also in Live mode.")

    held = Holding()
    last_bar_time = None
    last_heartbeat = None

    while True:
        now = datetime.now(IST)

        if held.side and now.time() >= datetime.strptime(SQUARE_OFF, "%H:%M").time():
            do_exit(client, held, "square-off time")

        if not in_window(now, ENTRY_START, ENTRY_END, SQUARE_OFF) and not held.side:
            # A once-a-minute line while waiting, so the log doesn't look
            # stuck for hours outside the entry window - just quiet.
            if last_heartbeat is None or (now - last_heartbeat).total_seconds() >= 60:
                log.info("Waiting for the entry window (%s-%s IST); now %s IST", ENTRY_START, ENTRY_END, now.strftime("%H:%M:%S"))
                last_heartbeat = now
            time.sleep(POLL_SECONDS)
            continue

        df = client.history(
            symbol=SYMBOL,
            exchange=EXCHANGE,
            interval=INTERVAL,
            start_date=(now - timedelta(days=10)).strftime("%Y-%m-%d"),
            end_date=now.strftime("%Y-%m-%d"),
        )
        if not isinstance(df, pd.DataFrame) or len(df) < SLOW + 2:
            log.warning("Not enough history for %s yet", SYMBOL)
            time.sleep(POLL_SECONDS)
            continue

        bar_time = df.index[-1]
        if bar_time == last_bar_time:
            time.sleep(POLL_SECONDS)
            continue
        last_bar_time = bar_time

        cross_up, cross_down = ema_signals(df)
        price = float(df["close"].iloc[-1])

        if held.side == "BUY" and bool(cross_down.iloc[-1]):
            do_exit(client, held, "EMA crossed down")
        elif held.side == "SELL" and bool(cross_up.iloc[-1]):
            do_exit(client, held, "EMA crossed up")

        if not held.side and in_window(now, ENTRY_START, ENTRY_END, SQUARE_OFF):
            if bool(cross_up.iloc[-1]):
                do_entry(client, held, "BUY", price)
            elif bool(cross_down.iloc[-1]):
                do_entry(client, held, "SELL", price)

        time.sleep(POLL_SECONDS)


def do_entry(client, held, side, price):
    target = QUANTITY if side == "BUY" else -QUANTITY
    log.info("ENTRY signal: %s %s %s near %.2f", side, QUANTITY, SYMBOL, price)
    response = place_smart_order(side, QUANTITY, target)
    if not ok(response):
        log.warning("Entry was refused (wallet guard or broker): %s", why(response))
        return
    order_id = response.get("orderid")
    if not order_id:
        log.info("Entry: broker position already matches, nothing was sent.")
        return
    fill_price = wait_for_fill(client, order_id)
    if fill_price is None:
        log.warning("Entry order %s did not confirm complete; not tracking a position.", order_id)
        return
    held.side, held.quantity, held.entry = side, QUANTITY, fill_price
    log.info("Entered %s %s at %.2f (order %s)", side, QUANTITY, fill_price, order_id)


def do_exit(client, held, reason):
    log.info("EXIT %s %s: %s", held.quantity, SYMBOL, reason)
    response = place_smart_order("SELL" if held.side == "BUY" else "BUY", 0, 0)
    order_id = response.get("orderid") if ok(response) else None
    fill_price = wait_for_fill(client, order_id) if order_id else None
    if fill_price is None:
        log.warning("Exit did not confirm a fill price; releasing the wallet reservation at entry price.")
        fill_price = held.entry
    sign = 1 if held.side == "BUY" else -1
    realized_pnl = sign * (fill_price - held.entry) * held.quantity
    capital_amount = held.entry * held.quantity
    release_wallet(capital_amount, realized_pnl, broker_order_id=order_id)
    log.info("Closed at %.2f, P&L %.2f", fill_price, realized_pnl)
    held.side, held.quantity, held.entry = None, 0, 0.0


if __name__ == "__main__":
    run()
