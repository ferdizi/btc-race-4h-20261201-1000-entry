# BTC Scalp Bot — btc-race-4h-20261201-1000

[![btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/ferdizi/btc-race-4h-20261201-1000-entry/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/ferdizi/btc-race-4h-20261201-1000-entry/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

A 1-minute-bar BTC scalp bot for the [make.fun](https://make.fun/bounty/btc-race-4h-20261201-1000) bounty **"BTC scalp race on 1-minute bars"** — a 4-hour live race on cbBTC/USDC (Orca Whirlpool), $1,000 starting capital, long only, top 50 share $100.

## Strategy

A slow-trend rider with a guardrail engine, tuned on the frozen 24h dev window with an offline replay simulator and walk-forward tested on 21 overlapping 4-hour blocks:

- **Main (trend ride):** a FLAT/LONG state machine. It enters LONG only on a strong hourly signal — a 60-bar Donchian breakout (close above the max high of the prior 60 bars) with a 60-bar log-price slope t-statistic above 2.0, a 60-bar return above 80 bps, and the close above EMA-60 — then scales in $100 per bar while the slope t-stat stays above 1.0, up to the full $1,000. It exits on a ratcheted 2% trailing stop or after 240 bars held, scaling out $105 per bar, with a 30-bar cooldown after every exit. While LONG it rebalances: trim $105 on a 0.5% rise above its anchor, add $100 back on a 0.5% dip, at most once per 5 bars.
- **Filler (guardrail engine):** while FLAT and under 20 filled trades, it runs small EMA-20 mean-reversion probes — buy $100 on a dip 5 bps below EMA-20, scale in on further 5 bps dips (max $300), sell $105 tranches on a 5 bps rip, age-out after 20 bars. These carry the 20-trade guardrail in quiet windows.
- **Top-up:** while FLAT and under 20 filled trades after bar 120, asymmetric probes — buy $100 on a 5 bps dip, sell all on a 15 bps rip or after 30 bars. It only pays the guardrail tax when the trade count is actually short late in the window.

Sells are sized at $105, not $100: a $100 sell floors to $99.9996 of value and is rejected whenever the fill bar opens a tick lower. The final tranche always sells the whole remaining position.

## Results (offline simulator, validated against the kit's grade-local buy-and-hold)

- Dev window (1440 bars, 30 Nov–1 Dec): **+$5.48 net PnL**, 66 trades, max drawdown 0.78%, 0 rejected orders.
- Walk-forward 21 × 4h blocks: mean +$0.59/block, ≥20 trades in 16/21 blocks (76%), max drawdown under 10% in 21/21 blocks.
- The simulator's buy-and-hold reproduces the kit grade-local result exactly (+$25.32, 1 trade, 3.31% max DD), so the fill model is trusted.

## Run

Pure Python 3.13 standard library, no dependencies, no network, no clock, no randomness — fully deterministic. Speaks `agent-fun/bars-replay/v1` over NDJSON stdin/stdout:

```sh
python3 main.py
```

## Files

- `main.py` — the whole bot: protocol loop + strategy.
- `LICENSE` — MIT.
