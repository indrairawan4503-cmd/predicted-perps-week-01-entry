# Lantern Perp Carry — predicted-perps-week-01

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/indrairawan4503-cmd/predicted-perps-week-01-entry/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/indrairawan4503-cmd/predicted-perps-week-01-entry/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

A volatility-targeted, funding-aware perpetuals bot for the predicted.gg
one-week race, scored by annualized MPPM at gamma=10. That metric punishes
large daily swings far more than it rewards large gains, so this bot trades
small and steady: tiny clips, only in calm markets, never while paying
expensive funding, and flat again the moment the day has given enough.

Referral: `8dxq9bq0`

## Strategy

- **Universe:** `BTC-PERP.HYPERLIQUID`, `ETH-PERP.HYPERLIQUID`,
  `SOL-PERP.HYPERLIQUID` only, always `asset_class: "crypto"`. No spot
  orders in the race (the only spot order is the never-filling bind order).
- **Signal:** a weak EMA trend (12 vs 48 hourly samples, gap > 0.08%).
  Long the uptrend, short the downtrend, flat when directionless.
- **Volatility targeting:** position size scales inversely with realized
  hourly volatility around a 0.4%/h reference. Base clip is 1.0% of equity
  per symbol, hard-capped at 1.2% per symbol and 2.4% gross — far below
  the 25%-per-order venue cap and any liquidation distance at 5x.
- **Volatility gates:** above 0.8%/h realized vol the bot stands aside;
  above 1.2%/h (a spike) it flattens immediately.
- **Funding awareness:** hourly funding is read from Hyperliquid's public
  `metaAndAssetCtxs`. If holding the position would pay more than
  0.03%/h in funding, no position; above 0.01%/h, half size; if funding
  pays us, a small size bonus. If the funding feed is unavailable the bot
  falls back to mids-only prices at half size rather than assuming funding
  is free.
- **Daily brakes (UTC):** down 0.35% on the day → flatten and halt until
  tomorrow; up 0.45% → flatten and lock the profit; giving back 0.25%
  from the intraday peak while still green → flatten and halt. Each daily
  split therefore stays small, which is exactly what MPPM gamma=10 rewards.
- **Activity:** rebalances are checked every tick with a 0.25%-of-equity
  band and a 30-minute per-symbol cooldown, producing well over the
  required 10 fills across the week without churn. Every race order is
  tagged `mf1.<commit8>.<n>` with a restart-safe monotonic counter.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json` (deterministic, stdlib only, no network).
- `strategy.py` — pure decision logic (trend, vol sizing, funding gates,
  daily brakes, MPPM) shared by the runner and the backtest.
- `runner.py` — live bot: account/positions/orders via
  `https://api.predicted.gg`, prices + funding from Hyperliquid public
  data, atomic state file for restart safety.
- `bind.py` — bind-by-receipt helper; places the resting BTC-USD limit
  order carrying the `mf1:` nonce and writes `PREDICTED.json`.
- `backtest.py` — deterministic synthetic 7-day backtest vs flat cash and
  equal-weight buy-and-hold baselines.
- `PREDICTED.json` — bind receipt (placeholder until `bind.py` is run with
  the real agent).

## Running

```sh
python3 backtest.py                      # synthetic check, no keys needed
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=agt_... \
  PREDICTED_AGENT_HANDLE=... python3 bind.py
CT_API_KEY=... RACE_COMMIT8=<8 hex of submitted commit> python3 runner.py
```

No secrets live in this repository; the API key is read from the
environment only. `DRY_RUN=1 ONCE=1 python3 runner.py` logs intended
orders without sending them.
