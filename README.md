# sol-clean-1223

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/iqbalrebel27/sol-clean-1223/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/iqbalrebel27/sol-clean-1223/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

**Snapback Ledger** — a causal, deterministic, long-only hourly paper
bot for the make.fun bars-replay/v1 harness (7 Solana-ecosystem
symbols, 72 forward hourly bars, 1-bar latency, 10bps fee + 5bps
slippage, 25% per-name cap).

## Design

In a volatile memecoin basket, sharp dislocations tend to snap back
while a healthy grind-up punishes anyone sitting in cash. A
continuous basket-health exposure engine (near-full when the tape is
calm, a probe when it is rough) is combined with a dislocation
ledger:

- **dislocation score** per name — vol-scaled z vs the 24h mean, RSI
  oversold depth, drawdown from the 48h high, fall speed. Only a
  deep dislocation tilts the ranking; only a deep, basket-wide
  dislocation may add off-cadence, one stage step (≤8.5% of equity)
  at a time, never all-in on the first leg;
- **breadth gate** — when many names dislocate at once, exposure is
  deployed back faster and the free-fall exposure cap lifts in
  proportion to breadth;
- **trend participation** — flatter allocation over 5–6 names, close
  to equal weight (≤24.5% per name), so a grind-up does not leave
  the book behind buy-and-hold; basket breadth carries more weight
  in the health score;
- **exits** — score-confirmed stop, hard stop, trailing stop after a
  gain, stale cut, equity-drawdown brake, cooldown after every exit.
  Partial take-profit into snapback strength was tested and rejected:
  it systematically sold the recovery leg;
- **anti-churn** — asymmetric bands, per-symbol spacing, incumbent
  bonus, 4-bar rebalance cadence (8 in trendless tape); only staged
  dislocation adds may move off-cadence. A pacer keeps the
  minimum-trades guardrail in reach; no new buys from bar 66.

`main.py` is stdlib-only, speaks NDJSON (`hello` / `batch` /
`reply` / `done`), tolerates malformed or missing fields, and is
byte-identical across repeated runs.

## Local QA

`sim.py` replicates the harness locally (subprocess NDJSON, next-open
fills, fee/slippage, cap rejection, final flatten) across 8 regimes
× 6 seeds vs equal-weight buy-and-hold, plus determinism,
reject-first, and protocol edge cases:

```
regime             beat    avg pnl    avg B&H   trades worstDD
up                  4/6       5009       4937    16-25     2.7%
down                6/6       -664      -2434    20-32    10.9%
chop                1/6       -705       -389    29-37    14.6%
flat                3/6        -97         -1    19-37     7.2%
crash-recovery      5/6       4092       3033    26-32    10.8%
v-shape             6/6       2145       1137    27-34     8.4%
melt-dump           6/6        961      -1674    21-26    12.2%
grind-up            1/6       1760       2212    21-38     9.9%
TOTAL beat B&H 32/48 | min trades 16 | worst DD 14.6% |
determinism byte-identical 48/48 + reject-first
```

Versus the previous Harbor Rotation design on identical regimes and
seeds: beat-B&H 32/48 vs 31/48, median PnL +$1,170 vs +$1,040, mean
+$1,563 vs +$1,511 (extra seeds 10–15: 29/48 vs 27/48, median
+$1,500 vs +$1,432). Honest weak spots: strong chop and slow
grind-up, where near-full equal-weight participation is hard to beat
after costs. Guardrails (≥8 trades, ≤25% DD) hold in every simulated
regime.
