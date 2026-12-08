# Strategy — BTC Ledger bot (main.py)

Score = final BTC × (1 − worst drawdown), so the bot must both grow the
account and keep drawdowns shallow. It trades ETH / SOL / RAY against BTC on
15-minute candles (the only assets make.fun records), fee 0.3% per trade,
every order sized 20–100% of total holdings per the protocol.

## Approach: medium-term trend following with strict risk control

- **Entry**: buy 30% of total holdings when an asset's close is above its
  48-candle moving average (12 h trend line), its 32-candle (8 h) log momentum
  is above +1%, and the close is also above the 8-candle average. One add-on
  buy is allowed after trend confirmation (≥16 steps later); caps: 40% per
  asset, 90% across all assets including not-yet-filled buy orders (a bug
  found and fixed during development: pending orders must reserve budget).
- **Exit**: close above/below rules — full exit when the close breaks below
  the slow average × (1 − 2%); fast stop when the 8-candle drop exceeds 2.5%;
  hard stop at −6% from the entry fill price; everything is closed from step
  286 on, because orders decided on the last step never fill and leftover
  positions are force-sold at the final close (leaving two steps early avoids
  the last candle's gap).
- **Anti-whipsaw**: after selling an asset, no re-buy of the same asset for
  16 steps; no 1–2 candle scalping — on the development data, lag-1
  autocorrelation is negative and a round trip costs 0.6% in fees, so
  short-term trading loses by construction.
- **Exact ledger mirror**: the program replicates the official ledger in
  integer pBTC (balances, positions, pending orders filled at the next
  candle's open), so its internal state matches the grader exactly; floating
  point is used only for indicator thresholds.
- **Deterministic**: no network, no wall clock, no randomness; identical
  input produces byte-identical output (verified).

## Validation (development dataset, 2026-12-01 → 12-04, 288 steps)

Official `grade-local` and an independent local simulator agree exactly:
score **1.025271** (final BTC 1.057697, worst drawdown 3.07%, 10 trades),
vs hold baseline 1.000000 and momentum baseline 0.620892. Robustness:
46 synthetic windows (bootstrap + drift) — median score 1.0019, worst
drawdown 5.62%, and 0/46 zero-trade windows, so the at-least-one-trade
prize bar is always met. Parameters (~3,500 grid combinations) were picked
on a weighted mix of development score and reversed/synthetic-window
performance, not on the development score alone.
