# sol-clean-1223

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/iqbalrebel27/sol-clean-1223/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/iqbalrebel27/sol-clean-1223/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

**Harbor Rotation** — a causal, deterministic, long-only hourly paper
bot for the make.fun bars-replay/v1 harness (7 Solana-ecosystem
symbols, 72 forward hourly bars, 1-bar latency, 10bps fee + 5bps
slippage, 25% per-name cap).

## Design

No discrete modes and no fitted schedule: one continuous score per
name combines

- **relative strength** vs the basket median (12h and 36h),
- **position inside the 48h range** — buy pullbacks inside an
  uptrend, neither chase the exact high nor catch the deepest
  washout,
- **tape quality** — EMA slope plus RSI in a healthy zone.

Total exposure is a continuous function of basket health (breadth,
median momentum, median drawdown from the 48h high): near-full when
the harbor is calm, a small probe when it is rough. Allocation is a
capped softmax (≤24.5% per name) over the top 4–5 names. Rebalancing
runs on a 4-bar cadence (8 bars in trendless tape) and only on
material changes — asymmetric band, per-symbol spacing, incumbent
bonus — so fees buy rotation, not noise. Risk exits run every bar:
tape-confirmed stop, trailing stop after a gain, stale-position cut,
and a continuous equity-drawdown brake. A pacer keeps the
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
up                  3/6       4777       4937    17-28     2.7%
down                6/6       -567      -2434    14-26     8.5%
chop                1/6       -670       -389    26-36    13.4%
flat                3/6       -128         -1    20-37     6.9%
crash-recovery      5/6       3942       3033    22-28     9.8%
v-shape             6/6       2081       1137    23-29     7.5%
melt-dump           6/6        963      -1674    19-28    11.8%
grind-up            1/6       1686       2212    22-35     9.2%
TOTAL beat B&H 31/48 | min trades 14 | worst DD 13.4% |
determinism byte-identical 48/48 + reject-first
```

Honest weak spots: strong chop and slow grind-up, where near-full
equal-weight participation is hard to beat after costs. Extra seeds
(10–15) beat buy-and-hold 27/48 with min 13 trades and worst
drawdown 13.9% — guardrails (≥8 trades, ≤25% DD) hold in every
simulated regime.
