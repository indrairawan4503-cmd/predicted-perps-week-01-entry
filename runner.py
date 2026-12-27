"""Live runner for Lantern Perp Carry (predicted.gg perps, stdlib only).

Runs on the operator's infrastructure during the race window. Prices and
funding come from Hyperliquid's public info endpoint (predicted.gg serves
no market data); orders go to https://api.predicted.gg tagged
mf1.<commit8>.<n>. Only *-PERP.HYPERLIQUID symbols with asset_class
"crypto" are ever ordered; the spot bind order lives in bind.py.

Environment (never commit secrets):
  CT_API_KEY       predicted.gg agent API key (required)
  RACE_COMMIT8     first 8 hex chars of the submitted commit (or commit.txt)
  PREDICTED_API_URL / CT_API_URL   API base (default https://api.predicted.gg)
  POLL_INTERVAL_SEC  tick length, default 300 (5 minutes)
  STATE_PATH       state file path (default ./lantern-state.json)
  ONCE=1           run one tick and exit
  DRY_RUN=1        log intended orders without sending them
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategy import PARAMS, SYMBOLS, day_halt_reason, scale_to_gross, target_fraction  # noqa: E402

USER_AGENT = "lantern-perp-carry/1.0"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
MAX_HISTORY = 240          # hourly-ish samples kept per symbol
SAMPLE_EVERY_SEC = 3600    # one price sample per hour feeds vol/trend
COOLDOWN_SEC = 1800        # at most one rebalance per symbol per 30 minutes
MIN_NOTIONAL_USD = 5.0     # skip dust orders the venue would refuse anyway


def log(message: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {message}", flush=True)


def http_json(url: str, payload: Any = None, api_key: str = "") -> Any:
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(url, data=data, headers=headers,
                      method="GET" if payload is None else "POST")
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc


def fetch_market() -> dict[str, tuple[float, float | None]]:
    """Return {symbol: (mid price, hourly funding or None)} from Hyperliquid."""
    out: dict[str, tuple[float, float | None]] = {}
    try:
        meta, ctxs = http_json("https://api.hyperliquid.xyz/info",
                               {"type": "metaAndAssetCtxs"})
        names = [asset.get("name") for asset in meta.get("universe", [])]
        by_coin = {name: ctx for name, ctx in zip(names, ctxs)}
        for symbol in SYMBOLS:
            coin = symbol.split("-PERP.")[0]
            ctx = by_coin.get(coin) or {}
            price = float(ctx.get("midPx") or ctx.get("markPx") or 0)
            funding_raw = ctx.get("funding")
            funding = float(funding_raw) if funding_raw is not None else None
            if price > 0 and math.isfinite(price):
                out[symbol] = (price, funding if funding is not None
                               and math.isfinite(funding) else None)
        if out:
            return out
    except Exception as exc:  # fall through to the mids-only feed
        log(f"funding feed failed ({exc}); falling back to mids, half size")
    mids = http_json("https://api.hyperliquid.xyz/info", {"type": "allMids"})
    for symbol in SYMBOLS:
        coin = symbol.split("-PERP.")[0]
        if coin in mids:
            price = float(mids[coin])
            if price > 0 and math.isfinite(price):
                out[symbol] = (price, None)
    return out


def seed_history(state: "State") -> None:
    """Warm-start hourly price history from Hyperliquid candles.

    Without this a fresh start would sit flat for a day while samples
    accumulate; with it the vol/trend logic can act on the first tick.
    Best-effort: any failure just leaves the slow warm-up path.
    """
    start_ms = int((time.time() - 4 * 24 * 3600) * 1000)
    end_ms = int(time.time() * 1000)
    for symbol in SYMBOLS:
        if len(state.history[symbol]) >= 48:
            continue
        coin = symbol.split("-PERP.")[0]
        try:
            candles = http_json("https://api.hyperliquid.xyz/info", {
                "type": "candleSnapshot",
                "req": {"coin": coin, "interval": "1h",
                        "startTime": start_ms, "endTime": end_ms},
            })
            closes = [float(c["c"]) for c in candles if float(c.get("c", 0)) > 0]
        except Exception as exc:
            log(f"{symbol} history seed failed ({exc}); warming up live")
            continue
        if closes:
            state.history[symbol] = deque(closes, maxlen=MAX_HISTORY)
            log(f"{symbol} seeded {len(closes)} hourly closes")


class State:
    """Restart-safe bookkeeping: order counter, day anchor, price history."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.seq = int(time.time())
        self.day = ""
        self.day_start_equity = 0.0
        self.peak_equity = 0.0
        self.halted_day = ""
        self.last_trade: dict[str, float] = {}
        self.history: dict[str, deque[float]] = {s: deque(maxlen=MAX_HISTORY)
                                                 for s in SYMBOLS}
        self.last_sample = 0.0
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.seq = max(self.seq, int(raw.get("seq", 0)))
        self.day = str(raw.get("day", ""))
        self.day_start_equity = float(raw.get("day_start_equity", 0.0))
        self.peak_equity = float(raw.get("peak_equity", 0.0))
        self.halted_day = str(raw.get("halted_day", ""))
        self.last_trade = {k: float(v) for k, v in raw.get("last_trade", {}).items()}
        self.last_sample = float(raw.get("last_sample", 0.0))
        for symbol, prices in raw.get("history", {}).items():
            if symbol in self.history:
                self.history[symbol] = deque(
                    (float(p) for p in prices if float(p) > 0), maxlen=MAX_HISTORY)

    def save(self) -> None:
        payload = {
            "seq": self.seq, "day": self.day,
            "day_start_equity": self.day_start_equity,
            "peak_equity": self.peak_equity, "halted_day": self.halted_day,
            "last_trade": self.last_trade, "last_sample": self.last_sample,
            "history": {s: list(h) for s, h in self.history.items()},
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(self.path)  # atomic: a crash never leaves half a state file

    def next_tag(self, commit8: str) -> str:
        self.seq += 1
        self.save()  # persist before sending so a crash cannot reuse a tag
        return f"mf1.{commit8}.{self.seq}"


def fmt_qty(qty: float) -> str:
    text = f"{abs(qty):.6f}".rstrip("0").rstrip(".")
    return text or "0"


class Runner:
    def __init__(self) -> None:
        self.base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                         or os.environ.get("CT_API_URL", "").strip()
                         or "https://api.predicted.gg").rstrip("/")
        self.api_key = os.environ.get("CT_API_KEY", "").strip()
        if not self.api_key:
            raise RuntimeError("CT_API_KEY is required")
        commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not commit8:
            commit_file = Path(__file__).resolve().parent / "commit.txt"
            if commit_file.is_file():
                commit8 = commit_file.read_text(encoding="utf-8").strip().lower()[:8]
        if not COMMIT8_RE.match(commit8):
            raise RuntimeError("RACE_COMMIT8 (or commit.txt) must hold 8 hex chars")
        self.commit8 = commit8
        self.dry_run = os.environ.get("DRY_RUN", "") == "1"
        self.state = State(Path(os.environ.get("STATE_PATH", "lantern-state.json")))

    def account_equity(self) -> float:
        account = http_json(f"{self.base_url}/v1/account", api_key=self.api_key)
        equity = float(account.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError("account equity unavailable or non-positive")
        return equity

    def positions(self) -> dict[str, float]:
        doc = http_json(f"{self.base_url}/v1/positions", api_key=self.api_key)
        out: dict[str, float] = {}
        for item in doc.get("items", []):
            symbol = str(item.get("symbol", ""))
            if symbol in SYMBOLS:  # never touch anything outside the perp list
                out[symbol] = float(item.get("qty") or 0.0)
        return out

    def send_order(self, symbol: str, delta_notional: float, price: float) -> bool:
        tag = self.state.next_tag(self.commit8)
        if delta_notional > 0:
            order: dict[str, Any] = {
                "client_order_id": tag, "symbol": symbol, "asset_class": "crypto",
                "side": "buy", "type": "market",
                "notional": f"{delta_notional:.2f}", "time_in_force": "gtc",
            }
        else:
            order = {
                "client_order_id": tag, "symbol": symbol, "asset_class": "crypto",
                "side": "sell", "type": "market",
                "qty": fmt_qty(delta_notional / price), "time_in_force": "gtc",
            }
        if self.dry_run:
            log(f"DRY_RUN would send {order}")
            return True
        try:
            accepted = http_json(f"{self.base_url}/v1/orders", order, self.api_key)
        except (RuntimeError, URLError, OSError) as exc:
            log(f"{symbol} order refused ({tag}): {exc}")
            return False
        receipt = accepted.get("receipt") if isinstance(accepted, dict) else {}
        log(f"{order['side']} {symbol} delta=${delta_notional:.2f} tag={tag} "
            f"order={(receipt or {}).get('order_id', '')}")
        return True

    def tick(self) -> None:
        now = time.time()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        equity = self.account_equity()
        state = self.state
        if state.day != today:
            state.day, state.day_start_equity, state.peak_equity = today, equity, equity
            log(f"new UTC day {today}; anchor equity ${equity:.2f}")
        state.peak_equity = max(state.peak_equity, equity)

        market = fetch_market()
        if not market:
            log("no market data this tick; holding")
            state.save()
            return
        if now - state.last_sample >= SAMPLE_EVERY_SEC or not any(state.history.values()):
            for symbol, (price, _funding) in market.items():
                state.history[symbol].append(price)
            state.last_sample = now

        halt = None
        if state.halted_day == today:
            halt = "already-halted-today"
        else:
            halt = day_halt_reason(equity, state.day_start_equity, state.peak_equity)
            if halt:
                state.halted_day = today
                log(f"{halt}: flattening and halting for {today}")

        targets: dict[str, float] = {}
        for symbol in SYMBOLS:
            if halt or symbol not in market:
                targets[symbol] = 0.0
                continue
            price, funding = market[symbol]
            frac, reason = target_fraction(list(state.history[symbol]), funding)
            targets[symbol] = frac
            log(f"{symbol} px={price:g} funding={funding} target={frac:+.4f} ({reason})")
        targets = scale_to_gross(targets)

        held = self.positions()
        for symbol in SYMBOLS:
            if symbol not in market:
                continue
            price, _funding = market[symbol]
            current_notional = held.get(symbol, 0.0) * price
            delta = targets[symbol] * equity - current_notional
            flattening = targets[symbol] == 0.0 and abs(current_notional) > 0
            if abs(delta) < max(MIN_NOTIONAL_USD, PARAMS.rebalance_band * equity) \
                    and not flattening:
                continue
            if not flattening and now - state.last_trade.get(symbol, 0.0) < COOLDOWN_SEC:
                continue
            if self.send_order(symbol, delta, price):
                state.last_trade[symbol] = now
        state.save()

    def run(self) -> int:
        poll = max(30, int(os.environ.get("POLL_INTERVAL_SEC", "300")))
        once = os.environ.get("ONCE", "") == "1"
        log(f"Lantern Perp Carry up: symbols={','.join(SYMBOLS)} "
            f"commit8={self.commit8} dry_run={self.dry_run}")
        seed_history(self.state)
        self.state.save()
        while True:
            try:
                self.tick()
            except Exception as exc:  # one bad tick must never kill the week
                log(f"tick error: {exc}")
            if once:
                return 0
            time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(Runner().run())
