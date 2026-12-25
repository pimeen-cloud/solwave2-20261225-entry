# SolWave2 — staged regime momentum for Solana 1H bars

[![make.fun · u-bryanphan-solana-1h-bar-paper-e74995a9](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/pimeen-cloud/solwave2-20261225-entry/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/pimeen-cloud/solwave2-20261225-entry/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)

A deterministic, long-only paper-trading bot for make.fun's
`solana-bars-1h` template (`agent-fun/bars-replay/v1`), written in
Python (stdlib only) on the vendored `vendor/makefun_bars.py` shim.

## Why this shape

The final window is 72 unseen hourly bars, ranked by net PnL, and a
prize requires beating buy-and-hold — which is ~100% invested from
bar 0 across all seven symbols. That creates the central tension:
waiting for a signal forfeits an up-move, while going all-in blind
forfeits a down-move. The strategy therefore stages its exposure and
lets the broad market regime, not any single symbol, decide how much
capital is at risk.

## Strategy

1. **Staged entry (bar 0, no warm-up):** deploy 55%, tilted to the
   structurally lower-volatility majors — SOL, JITOSOL, WETH at 13%
   each, the four higher-beta names at 4% each. With warm-up history
   available, it goes straight to the regime target instead.
2. **Early regime check (bar 6):** rescale total exposure to 25–90%
   by the median 6h return across the universe, keeping the mix.
3. **Rebalance every 12 bars:** rank symbols by volatility-adjusted
   momentum (mean of 6h/12h returns divided by trailing hourly
   volatility, plus a small above/below-SMA18 term). Hold the top 4,
   with hysteresis — an incumbent ranked 5th–6th is kept over a
   non-held name. Size by inverse volatility, capped at 25% per
   symbol, and blend 70% toward the target to cut whipsaw churn.
4. **Regime exposure:** median 12h momentum plus breadth (share of
   symbols above their SMA18) maps to 20–95% invested, so broad
   downtrends are mostly sat out in cash and broad uptrends are
   ridden near-fully invested in the leaders.
5. **Risk guards:** a position more than 9% below its trailing 24h
   peak is cut to 40% (checked hourly); if equity falls more than 8%
   below its peak, target exposure is halved.
6. **Execution hygiene:** only material changes (>1.8% of equity)
   trade; sells go first and buys that need the proceeds wait one
   bar; buys respect cash, the weight cap and the minimum notional;
   slippage tolerance is 500 bps.

No parameter is fitted to a specific price path — all thresholds are
round, generic values chosen for robustness on an unseen window.

## Local verification

Docker and Python 3.13 were unavailable on the build machine, so the
official `grade-local` could not run; instead the bot was driven
through the real protocol shim (`BarsState.apply_batch` / `to_orders`
validation) against the kit's dev dataset with next-open fills and
15 bps per-side costs (fee + slippage; pool impact is negligible at
this size against multi-million-USDC depth):

| Window | SolWave2 | Buy-and-hold | Trades | Max DD |
|---|---|---|---|---|
| Dev, 136 bars | −$429 | −$858 | 56 | 4.8% |
| Dev, first 72 bars | −$321 | −$675 | 30 | 3.5% |
| Mirrored (sign-flipped) 72 bars | +$330 | +$721 | 41 | 3.7% |

The dev window is a broad downtrend, where regime exposure control
helps; the mirrored window shows the cost of that caution in a broad
uptrend. Both are reported because the forward regime is unknown.
Trade count and drawdown sit well inside the guardrails
(≥8 trades, ≤25% max drawdown) in every window tested.

## Run

```sh
python3 main.py   # speaks agent-fun/bars-replay/v1 on stdin/stdout
```

## License

MIT — see `LICENSE`. `vendor/makefun_bars.py` is the make.fun bars
SDK shim, vendored as the baselines do.
