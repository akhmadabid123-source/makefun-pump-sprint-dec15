# Earned Size, Harvest Before Graduation

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/akhmadabid123-source/makefun-pump-sprint-dec15/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/akhmadabid123-source/makefun-pump-sprint-dec15/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

Deterministic pump.fun paper-trading bot for the make.fun
[Pump.fun 6H Paper Sprint (Dec 15)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
(`pumpfun-replay/v2`, 10 SOL paper capital, net PnL ranking on a fresh
6-hour final window, with a >=20-coin round-trip and <=50% drawdown
guardrail; prizes only for net PnL above 0 SOL after every fee).

## Strategy

Robustness first, because the final window does not exist yet:

- **Dip-reload (main lane)**: curve peaked at >=35 SOL real reserve,
  retraced >=12%, still heavily traded (>=60 SOL gross volume and >=25
  distinct buyers in 50 slots); 65%-of-equity target, take profit +38%.
- **Runner**: reserve 54-74 SOL, young curve, >=22 buyers and >=22 SOL
  net inflow over the last 25 slots.
- **Late-graduation**: reserve 56-77 SOL, >=18 SOL net inflow and
  >=160 SOL volume; 55%-of-equity target.

Size is earned: a position grows toward its equity-fraction target only
while the curve's real reserve makes fresh +7 SOL highs and the position
is already winning >=16% (never average down). Buys stay at 70% of the
harness 1%-of-reserve size cap so a reserve dip during the 2-slot
latency cannot reject them, and at least 0.02 SOL of cash always stays
unspent so sells never fail for insufficient cash. Exits: harvest at
>=77 SOL reserve (before graduation), bail on a shock sell (>=5.5% of
reserve in one batch), dip-lane take profit, trailing exit (arms at
+18%, exits at 72% of peak value ratio), hard stop at -43%, stale exit
after 800 slots, 140-slot cooldown. A paced 0.015 SOL probe round-trips
liquid coins (target 32) so the guardrail is met with margin without
crowding the main lanes' position slots.

No clock, no network, no randomness: identical input, identical orders
(two executions produce a byte-identical action log).

## Layout

- `main.py` — the bot (Python, standard library only)
- `vendor/makefun_bot.py` — minimal `agent-fun/replay/v2` wire shim

Grade locally with the competition kit:

```
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker --bundle <transcripts.tar.gz>
```

MIT licensed.
