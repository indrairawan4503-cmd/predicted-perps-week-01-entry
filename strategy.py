"""Lantern Perp Carry: volatility-targeted, funding-aware perp sizing.

Design goal is the MPPM(gamma=10) score, which punishes large daily swings
far more than it rewards large gains. So this strategy trades like a lantern
in wind: tiny clips (about 1% of equity per symbol), only when realized
volatility is low, only with a weak prevailing trend, and never while paying
expensive funding. A daily drawdown brake and a profit lock flatten the book
and stop trading for the rest of the UTC day, keeping every daily split
small and, ideally, slightly positive.

All functions here are pure and stdlib-only so backtest.py can exercise the
exact decision logic the live runner uses.
"""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class Params:
    clip_base: float = 0.010        # 1.0% of equity per symbol at reference vol
    clip_min: float = 0.004         # never bother below 0.4%
    clip_max: float = 0.012         # hard cap 1.2% per symbol
    gross_max: float = 0.024        # hard cap 2.4% gross across symbols
    vol_ref: float = 0.004          # reference hourly log-return stdev (0.4%)
    vol_floor: float = 0.002        # avoid infinite size in dead markets
    vol_gate: float = 0.008         # above 0.8%/h realized vol: stand aside
    vol_spike: float = 0.012        # above 1.2%/h: flatten immediately
    trend_threshold: float = 0.0008 # EMA gap needed to call a weak trend
    funding_block: float = 0.0003   # adverse funding >0.03%/h: no position
    funding_halve: float = 0.0001   # adverse funding >0.01%/h: half size
    funding_bonus: float = -0.0001  # receiving >0.01%/h: small size bonus
    rebalance_band: float = 0.0025  # ignore target changes under 0.25% equity
    daily_stop: float = -0.0035     # -0.35% on the UTC day: flatten + halt
    daily_lock: float = 0.0045      # +0.45% on the UTC day: flatten + halt
    peak_giveback: float = 0.0025   # give back 0.25% from intraday peak: flatten


PARAMS = Params()
SYMBOLS = ("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID", "SOL-PERP.HYPERLIQUID")


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out += alpha * (value - out)
    return out


def realized_vol(prices: list[float], lookback: int = 48) -> float | None:
    """Stdev of hourly log returns over the lookback; None if too little data."""
    window = prices[-(lookback + 1):]
    if len(window) < 13:
        return None
    returns = [
        math.log(window[i] / window[i - 1])
        for i in range(1, len(window))
        if window[i] > 0 and window[i - 1] > 0
    ]
    if len(returns) < 12:
        return None
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / len(returns)
    return math.sqrt(var)


def trend_sign(prices: list[float], params: Params = PARAMS) -> int:
    """+1/-1 for a weak EMA trend, 0 when the market is directionless."""
    if len(prices) < 24:
        return 0
    fast = ema(prices[-48:], 12)
    slow = ema(prices[-96:], 48)
    if slow <= 0:
        return 0
    gap = (fast - slow) / slow
    if gap > params.trend_threshold:
        return 1
    if gap < -params.trend_threshold:
        return -1
    return 0


def target_fraction(
    prices: list[float],
    funding_hourly: float | None,
    params: Params = PARAMS,
) -> tuple[float, str]:
    """Signed target notional as a fraction of equity for one symbol.

    funding_hourly is the venue funding rate for the next hour (positive
    means longs pay shorts). None means the feed did not provide it: trade
    at half size rather than assuming funding is free.
    """
    vol = realized_vol(prices)
    if vol is None:
        return 0.0, "warmup"
    if vol > params.vol_spike:
        return 0.0, "vol-spike-flatten"
    if vol > params.vol_gate:
        return 0.0, "vol-too-high"
    sign = trend_sign(prices, params)
    if sign == 0:
        return 0.0, "no-trend"
    size = params.clip_base * params.vol_ref / max(vol, params.vol_floor)
    size = min(size, params.clip_max)
    if funding_hourly is None or not math.isfinite(funding_hourly):
        size *= 0.5
        reason = "trend, funding unknown (half size)"
    else:
        adverse = funding_hourly * sign  # >0 means we pay funding
        if adverse > params.funding_block:
            return 0.0, "funding-too-expensive"
        if adverse > params.funding_halve:
            size *= 0.5
            reason = "trend, costly funding (half size)"
        elif adverse < params.funding_bonus:
            size = min(size * 1.1, params.clip_max)
            reason = "trend, funding pays us"
        else:
            reason = "trend, cheap funding"
    if size < params.clip_min:
        return 0.0, "size-below-minimum"
    return sign * size, reason


def scale_to_gross(targets: dict[str, float], params: Params = PARAMS) -> dict[str, float]:
    """Proportionally shrink targets so gross exposure stays under the cap."""
    gross = sum(abs(v) for v in targets.values())
    if gross <= params.gross_max or gross == 0:
        return dict(targets)
    factor = params.gross_max / gross
    return {symbol: value * factor for symbol, value in targets.items()}


def day_halt_reason(
    equity: float,
    day_start_equity: float,
    intraday_peak_equity: float,
    params: Params = PARAMS,
) -> str | None:
    """Return why the book must flatten and halt for the day, or None."""
    if equity <= 0 or day_start_equity <= 0:
        return "equity-unavailable"
    day_return = equity / day_start_equity - 1.0
    if day_return <= params.daily_stop:
        return "daily-drawdown-brake"
    if day_return >= params.daily_lock:
        return "daily-profit-lock"
    if intraday_peak_equity > day_start_equity:
        giveback = (intraday_peak_equity - equity) / day_start_equity
        if giveback >= params.peak_giveback and day_return > 0:
            return "peak-giveback-lock"
    return None


def mppm_gamma10(daily_returns: list[float]) -> float:
    """Annualized MPPM at gamma=10 over daily splits (rf assumed 0)."""
    if not daily_returns:
        return 0.0
    terms = []
    for r in daily_returns:
        if 1.0 + r <= 0:
            return -100.0
        terms.append((1.0 + r) ** -9)
    value = (365.0 / -9.0) * math.log(sum(terms) / len(terms))
    return max(value, -100.0)
