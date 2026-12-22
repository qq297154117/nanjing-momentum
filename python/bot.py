"""Nanjing Momentum: a steady paper-trading bot for the predicted.gg crypto race.

Design goal: maximize annualized MPPM(gamma=10) over a 24-hour window. The
gamma=10 variance penalty (gamma/2 * sigma^2) makes smoothness worth more than
raw upside, so this bot trades small, diversified, trend-confirmed positions
and otherwise sits in cash.

Rules
-----
- Universe: BTC-USD, ETH-USD, SOL-USD, AVAX-USD, LINK-USD (crypto only).
- Entry signal on 15-minute Coinbase candles: EMA(12) > EMA(36), 4h momentum
  > +0.1%, RSI(14) < 72. Scale in over two tranches >= 30 min apart.
- Sizing: ~4% of equity per symbol, max 4 symbols (~16% gross exposure).
- Exits: stop-loss -2.5%, take-profit +4%, trend break (EMA cross down or
  4h momentum < 0) after a 2h minimum hold; 1h cooldown after any exit.
- Flatten everything in the last 45 minutes of the race window.
- Every order carries client_order_id "mf1.<commit8>.<n>" with a persisted
  counter, so restarts never reuse an id or duplicate an order.

Environment
-----------
CT_API_KEY            predicted.gg agent API key (required unless --dry-run)
RACE_COMMIT8          first 8 chars of the entered commit (order tag)
PREDICTED_API_URL     default https://predicted.gg
RACE_END_ISO          default 2026-12-23T12:00:00Z
BOT_STATE_PATH        default ./bot_state.json next to this file
BOT_INTERVAL_SECONDS  loop interval, default 900

Usage: python3 bot.py [--once] [--dry-run]
Python 3.13, standard library only. Paper trading only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

UNIVERSE = ["BTC-USD", "ETH-USD", "SOL-USD", "AVAX-USD", "LINK-USD"]
POSITION_FRACTION = 0.04          # of equity, per symbol
MAX_POSITIONS = 4
TRANCHES = 2
TRANCHE_GAP = timedelta(minutes=30)
STOP_LOSS = -0.025
TAKE_PROFIT = 0.04
MIN_HOLD = timedelta(hours=2)
COOLDOWN = timedelta(hours=1)
FLATTEN_BEFORE_END = timedelta(minutes=45)
NO_ENTRY_BEFORE_END = timedelta(hours=3)
MOMENTUM_BARS = 16  # 16 x 15min = 4h
MOMENTUM_MIN = 0.001
RSI_MAX = 72.0
COINBASE = "https://api.exchange.coinbase.com/products/{symbol}/candles?granularity=900"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def log(msg: str) -> None:
    print(f"[{utcnow().isoformat(timespec='seconds')}] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #

def http_json(url: str, api_key: str | None = None, payload: dict | None = None) -> Any:
    data = None if payload is None else json.dumps(payload).encode()
    req = Request(url, data=data, method="POST" if payload is not None else "GET",
                  headers={"Accept": "application/json",
                           "Content-Type": "application/json",
                           "User-Agent": "nanjing-momentum/1.0"})
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


class Venue:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self.key = api_key

    def account(self) -> dict:
        return http_json(f"{self.base}/v1/account", self.key)

    def positions(self) -> dict[str, dict]:
        raw = http_json(f"{self.base}/v1/positions", self.key)
        items = raw.get("items", raw.get("positions", [])) if isinstance(raw, dict) else raw
        out: dict[str, dict] = {}
        for item in items or []:
            sym = item.get("symbol")
            if sym and float(item.get("qty") or 0) != 0:
                out[sym] = item
        return out

    def place(self, client_order_id: str, symbol: str, side: str, qty: str) -> dict:
        return http_json(f"{self.base}/v1/orders", self.key, payload={
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "qty": qty,
            "type": "market",
            "time_in_force": "gtc",
        })


# --------------------------------------------------------------------------- #
# Market data + indicators
# --------------------------------------------------------------------------- #

def fetch_closes(symbol: str) -> list[float]:
    """15-minute closes, oldest first, from Coinbase public candles."""
    rows = http_json(COINBASE.format(symbol=symbol))
    # rows: [time, low, high, open, close, volume], newest first
    rows = sorted(rows, key=lambda r: r[0])
    return [float(r[4]) for r in rows if float(r[4]) > 0]


def ema(values: list[float], period: int) -> float:
    k = 2.0 / (period + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def rsi(values: list[float], period: int = 14) -> float:
    if len(values) <= period:
        return 50.0
    gains = losses = 0.0
    for i in range(-period, 0):
        diff = values[i] - values[i - 1]
        gains += max(diff, 0.0)
        losses += max(-diff, 0.0)
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def signal(closes: list[float]) -> dict:
    price = closes[-1]
    fast, slow = ema(closes, 12), ema(closes, 36)
    momentum = price / closes[-1 - MOMENTUM_BARS] - 1.0 if len(closes) > MOMENTUM_BARS else 0.0
    r = rsi(closes)
    bullish = fast > slow and momentum > MOMENTUM_MIN and r < RSI_MAX
    bearish = fast < slow or momentum < 0.0
    return {"price": price, "ema_fast": fast, "ema_slow": slow,
            "momentum_4h": momentum, "rsi": r,
            "bullish": bullish, "bearish": bearish}


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #

class State:
    def __init__(self, path: Path, persist: bool = True) -> None:
        self.path = path
        self.persist = persist
        self.data: dict[str, Any] = {"counter": 0, "entries": {}, "cooldowns": {}}
        if persist and path.exists():
            try:
                self.data.update(json.loads(path.read_text()))
            except (OSError, json.JSONDecodeError) as exc:
                log(f"state file unreadable ({exc}); starting fresh")

    def save(self) -> None:
        if not self.persist:
            return
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    def next_tag(self, commit8: str) -> str:
        self.data["counter"] += 1
        self.save()  # persist before placing: an id is never reused
        return f"mf1.{commit8}.{self.data['counter']}"


def fmt_qty(qty: float) -> str:
    s = f"{qty:.8f}".rstrip("0").rstrip(".")
    return s if s and s != "0" else "0.00000001"


# --------------------------------------------------------------------------- #
# Trading step
# --------------------------------------------------------------------------- #

class Bot:
    def __init__(self, venue: Venue | None, state: State, commit8: str,
                 race_end: datetime, dry_run: bool) -> None:
        self.venue = venue
        self.state = state
        self.commit8 = commit8
        self.race_end = race_end
        self.dry_run = dry_run

    def order(self, symbol: str, side: str, qty: str, why: str) -> bool:
        tag = self.state.next_tag(self.commit8)
        if self.dry_run or self.venue is None:
            log(f"DRY-RUN would {side} {qty} {symbol} ({why}) tag={tag}")
            return True
        try:
            resp = self.venue.place(tag, symbol, side, qty)
        except (HTTPError, URLError) as exc:
            body = ""
            if isinstance(exc, HTTPError):
                body = exc.read().decode(errors="replace")[:300]
            log(f"ORDER FAILED {side} {qty} {symbol} ({why}) tag={tag}: {exc} {body}")
            return False
        order = resp.get("order", resp)
        log(f"ORDER {side} {qty} {symbol} ({why}) tag={tag} "
            f"status={order.get('status')} filled={order.get('filled_qty')}")
        return True

    def step(self) -> None:
        now = utcnow()
        entries: dict = self.state.data["entries"]
        cooldowns: dict = self.state.data["cooldowns"]

        if self.venue is not None and not self.dry_run:
            account = self.venue.account()
            equity = float(account.get("equity") or account.get("cash") or 0)
            live_positions = self.venue.positions()
        else:
            equity, live_positions = 100_000.0, {}
            if self.venue is not None:  # dry-run with a key: read-only account peek
                try:
                    account = self.venue.account()
                    equity = float(account.get("equity") or account.get("cash") or equity)
                    live_positions = self.venue.positions()
                except Exception as exc:  # noqa: BLE001 - dry-run must not crash
                    log(f"dry-run account peek failed: {exc}")
        log(f"equity={equity:.2f} open={sorted(live_positions)} "
            f"tracked={sorted(entries)} ends_in={self.race_end - now}")

        flattening = now >= self.race_end - FLATTEN_BEFORE_END
        signals: dict[str, dict] = {}
        for symbol in UNIVERSE:
            try:
                signals[symbol] = signal(fetch_closes(symbol))
            except Exception as exc:  # noqa: BLE001 - one bad feed must not stop the bot
                log(f"candle fetch failed for {symbol}: {exc}")
        for symbol, sig in signals.items():
            log(f"{symbol} px={sig['price']:.4f} ema12={sig['ema_fast']:.4f} "
                f"ema36={sig['ema_slow']:.4f} mom4h={sig['momentum_4h']:+.3%} "
                f"rsi={sig['rsi']:.1f} bullish={sig['bullish']} bearish={sig['bearish']}")

        # ---- exits ------------------------------------------------------- #
        for symbol in list(entries):
            entry = entries[symbol]
            sig = signals.get(symbol)
            price = sig["price"] if sig else entry["avg_price"]
            pnl = price / entry["avg_price"] - 1.0
            opened = datetime.fromisoformat(entry["opened_at"])
            reason = None
            if flattening:
                reason = "flatten before deadline"
            elif pnl <= STOP_LOSS:
                reason = f"stop-loss {pnl:.2%}"
            elif pnl >= TAKE_PROFIT:
                reason = f"take-profit {pnl:.2%}"
            elif sig and sig["bearish"] and now - opened >= MIN_HOLD:
                reason = "trend break"
            if reason is None:
                continue
            live = live_positions.get(symbol)
            qty = str(live["qty"]) if live else entry["qty"]
            if self.order(symbol, "sell", qty, reason):
                del entries[symbol]
                cooldowns[symbol] = (now + COOLDOWN).isoformat()
                self.state.save()

        if flattening:
            # also sweep any live position the state file does not know about
            for symbol, live in live_positions.items():
                if symbol not in entries:
                    self.order(symbol, "sell", str(live["qty"]), "flatten sweep")
            return

        # ---- entries ----------------------------------------------------- #
        if now >= self.race_end - NO_ENTRY_BEFORE_END:
            log("inside final 3h: no new entries")
            return
        ranked = sorted(
            (s for s in UNIVERSE if s in signals and signals[s]["bullish"]),
            key=lambda s: signals[s]["momentum_4h"], reverse=True)
        for symbol in ranked:
            sig = signals[symbol]
            entry = entries.get(symbol)
            if entry is not None:
                # scale-in: second tranche while the signal persists
                last = datetime.fromisoformat(entry["last_tranche_at"])
                if entry["tranches"] < TRANCHES and now - last >= TRANCHE_GAP:
                    qty = fmt_qty(equity * POSITION_FRACTION / TRANCHES / sig["price"])
                    if self.order(symbol, "buy", qty, "scale-in tranche 2"):
                        total_qty = float(entry["qty"]) + float(qty)
                        entry["avg_price"] = (
                            entry["avg_price"] * float(entry["qty"]) + sig["price"] * float(qty)
                        ) / total_qty
                        entry["qty"] = fmt_qty(total_qty)
                        entry["tranches"] += 1
                        entry["last_tranche_at"] = now.isoformat()
                        self.state.save()
                continue
            if len(entries) >= MAX_POSITIONS:
                log(f"skip {symbol}: max positions reached")
                continue
            cd = cooldowns.get(symbol)
            if cd and now < datetime.fromisoformat(cd):
                log(f"skip {symbol}: cooldown until {cd}")
                continue
            qty = fmt_qty(equity * POSITION_FRACTION / TRANCHES / sig["price"])
            if self.order(symbol, "buy", qty, "trend entry tranche 1"):
                entries[symbol] = {
                    "qty": qty, "avg_price": sig["price"], "tranches": 1,
                    "opened_at": now.isoformat(), "last_tranche_at": now.isoformat(),
                }
                self.state.save()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one step and exit")
    parser.add_argument("--dry-run", action="store_true", help="print signals, place no orders")
    args = parser.parse_args()

    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key and not args.dry_run:
        print("CT_API_KEY is required (or use --dry-run)", file=sys.stderr)
        return 2
    commit8 = os.environ.get("RACE_COMMIT8", "").strip() or "dryrun00"
    if not args.dry_run and len(commit8) != 8:
        print("RACE_COMMIT8 must be the first 8 chars of the entered commit", file=sys.stderr)
        return 2
    base_url = os.environ.get("PREDICTED_API_URL", "https://predicted.gg").strip()
    race_end = datetime.fromisoformat(
        os.environ.get("RACE_END_ISO", "2026-12-23T12:00:00Z").replace("Z", "+00:00"))
    state_path = Path(os.environ.get(
        "BOT_STATE_PATH", Path(__file__).resolve().parent / "bot_state.json"))
    interval = int(os.environ.get("BOT_INTERVAL_SECONDS", "900"))

    venue = Venue(base_url, api_key) if api_key else None
    bot = Bot(venue, State(state_path, persist=not args.dry_run), commit8, race_end, args.dry_run)
    log(f"start dry_run={args.dry_run} commit8={commit8} race_end={race_end.isoformat()}")

    while True:
        try:
            bot.step()
        except Exception as exc:  # noqa: BLE001 - keep the loop alive through transient errors
            log(f"step error: {exc!r}")
        if args.once:
            return 0
        if utcnow() > race_end + timedelta(minutes=30):
            log("race window over; exiting")
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
