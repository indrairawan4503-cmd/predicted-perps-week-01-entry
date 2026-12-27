"""Deterministic synthetic backtest for Lantern Perp Carry (stdlib only).

Seven simulated days of hourly BTC/ETH/SOL perp prices across regimes the
strategy is built for: quiet uptrend, quiet downtrend, a volatility spike,
expensive-funding hours, and a choppy flat stretch. The strategy trades
through the same target_fraction/day_halt_reason logic as the live runner,
paying 3bp of traded notional per fill plus hourly funding. Baselines:
flat cash (MPPM par = 0) and an equal-weight buy-and-hold at 100% gross.
"""

from __future__ import annotations

import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategy import PARAMS, SYMBOLS, day_halt_reason, mppm_gamma10, scale_to_gross, target_fraction  # noqa: E402

START_EQUITY = 10_000.0
FEE_RATE = 0.0003          # 3bp of traded notional
WARMUP_HOURS = 96
RACE_HOURS = 7 * 24
SEED = 20261227

# (drift per hour, vol per hour) per race day, shared shape across symbols.
REGIMES = [
    (0.00045, 0.0022),   # day 1: quiet uptrend
    (0.00035, 0.0025),   # day 2: quiet uptrend
    (-0.00040, 0.0026),  # day 3: quiet downtrend
    (0.00010, 0.0110),   # day 4: volatility spike (stand aside / flatten)
    (0.00040, 0.0023),   # day 5: uptrend, expensive funding (see below)
    (-0.00005, 0.0030),  # day 6: choppy flat
    (0.00038, 0.0024),   # day 7: quiet uptrend
]
BETA = {"BTC-PERP.HYPERLIQUID": 1.0, "ETH-PERP.HYPERLIQUID": 1.25,
        "SOL-PERP.HYPERLIQUID": 1.6}
START_PRICE = {"BTC-PERP.HYPERLIQUID": 90_000.0, "ETH-PERP.HYPERLIQUID": 3_200.0,
               "SOL-PERP.HYPERLIQUID": 140.0}


def generate() -> tuple[dict[str, list[float]], dict[str, list[float]]]:
    rng = random.Random(SEED)
    prices: dict[str, list[float]] = {}
    funding: dict[str, list[float]] = {}
    total = WARMUP_HOURS + RACE_HOURS
    for symbol in SYMBOLS:
        series = [START_PRICE[symbol]]
        rates = []
        for hour in range(total):
            if hour < WARMUP_HOURS:
                drift, vol = 0.0002, 0.0024
            else:
                drift, vol = REGIMES[(hour - WARMUP_HOURS) // 24]
            beta = BETA[symbol]
            shock = rng.gauss(drift * beta, vol * beta)
            series.append(series[-1] * math.exp(shock))
            day = (hour - WARMUP_HOURS) // 24 if hour >= WARMUP_HOURS else -1
            if day == 4:
                rate = 0.00045  # longs pay dearly: strategy must refuse/halve
            elif day == 2:
                rate = -0.00012  # downtrend: shorts get paid funding
            else:
                rate = 0.00003 + 0.00002 * math.sin(hour / 9.0)
            rates.append(rate)
        prices[symbol] = series
        funding[symbol] = rates
    return prices, funding


def run_strategy(prices, funding) -> dict:
    equity = START_EQUITY
    held = {s: 0.0 for s in SYMBOLS}          # signed notional at last rebalance
    held_qty = {s: 0.0 for s in SYMBOLS}
    fills = 0
    fees = 0.0
    funding_pnl = 0.0
    daily_equity = []
    peak = equity
    max_dd = 0.0
    for day in range(7):
        day_start = equity
        day_peak = equity
        halted = False
        for hour_in_day in range(24):
            t = WARMUP_HOURS + day * 24 + hour_in_day  # index into price series
            # Mark to market + funding for the hour that just elapsed.
            equity = equity - sum(held.values()) + sum(
                held_qty[s] * prices[s][t] for s in SYMBOLS)
            for s in SYMBOLS:
                flow = -held_qty[s] * prices[s][t] * funding[s][t]
                funding_pnl += flow
                equity += flow
            held = {s: held_qty[s] * prices[s][t] for s in SYMBOLS}
            day_peak = max(day_peak, equity)
            peak = max(peak, equity)
            max_dd = max(max_dd, 1.0 - equity / peak)
            if not halted and day_halt_reason(equity, day_start, day_peak):
                halted = True
            # Rebalance every 4 hours (and immediately when halted/flattening).
            if hour_in_day % 4 != 0 and not halted:
                continue
            targets = {}
            for s in SYMBOLS:
                if halted:
                    targets[s] = 0.0
                else:
                    frac, _reason = target_fraction(
                        prices[s][:t + 1], funding[s][t])
                    targets[s] = frac
            targets = scale_to_gross(targets)
            for s in SYMBOLS:
                want = targets[s] * equity
                delta = want - held[s]
                flattening = targets[s] == 0.0 and abs(held[s]) > 0
                if abs(delta) < PARAMS.rebalance_band * equity and not flattening:
                    continue
                if abs(delta) < 1.0:
                    continue
                fee = abs(delta) * FEE_RATE
                fees += fee
                equity -= fee
                fills += 1
                held_qty[s] = want / prices[s][t]
                held[s] = want
        daily_equity.append(equity)
    daily_returns = []
    prev = START_EQUITY
    for value in daily_equity:
        daily_returns.append(value / prev - 1.0)
        prev = value
    return {"end": equity, "fills": fills, "fees": fees,
            "funding_pnl": funding_pnl, "daily": daily_returns,
            "mppm": mppm_gamma10(daily_returns), "max_dd": max_dd}


def run_buy_hold(prices) -> dict:
    equity = START_EQUITY
    qty = {s: (START_EQUITY / 3.0) / prices[s][WARMUP_HOURS] for s in SYMBOLS}
    daily = []
    peak = equity
    max_dd = 0.0
    for day in range(7):
        for hour_in_day in range(24):
            t = WARMUP_HOURS + day * 24 + hour_in_day
            equity = sum(qty[s] * prices[s][t] for s in SYMBOLS)
            peak = max(peak, equity)
            max_dd = max(max_dd, 1.0 - equity / peak)
        daily.append(equity)
    returns, prev = [], START_EQUITY
    for value in daily:
        returns.append(value / prev - 1.0)
        prev = value
    return {"end": equity, "daily": returns,
            "mppm": mppm_gamma10(returns), "max_dd": max_dd}


def main() -> int:
    prices, funding = generate()
    strat = run_strategy(prices, funding)
    hold = run_buy_hold(prices)
    flat_mppm = mppm_gamma10([0.0] * 7)
    print(f"strategy   end=${strat['end']:.2f} "
          f"return={strat['end'] / START_EQUITY - 1:+.4%} "
          f"MPPM10={strat['mppm']:.4f} maxDD={strat['max_dd']:.4%} "
          f"fills={strat['fills']} fees=${strat['fees']:.2f} "
          f"funding=${strat['funding_pnl']:+.2f}")
    print("  daily    " + " ".join(f"{r:+.4%}" for r in strat["daily"]))
    print(f"flat       end=${START_EQUITY:.2f} return=+0.0000% "
          f"MPPM10={flat_mppm:.4f} maxDD=0.0000% fills=0")
    print(f"buy-hold   end=${hold['end']:.2f} "
          f"return={hold['end'] / START_EQUITY - 1:+.4%} "
          f"MPPM10={hold['mppm']:.4f} maxDD={hold['max_dd']:.4%}")
    print("  daily    " + " ".join(f"{r:+.4%}" for r in hold["daily"]))
    ok = strat["mppm"] > flat_mppm and strat["fills"] >= 10
    print("PASS beats flat par with >=10 fills" if ok else "FAIL vs flat par")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
