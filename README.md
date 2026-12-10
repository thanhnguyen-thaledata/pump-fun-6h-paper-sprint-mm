# Pump.fun 6h Paper Sprint — momentum scalp bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/thanhnguyen-thaledata/pump-fun-6h-paper-sprint-mm/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/thanhnguyen-thaledata/pump-fun-6h-paper-sprint-mm/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)

A deterministic paper-trading bot for make.fun's `pumpfun-replay`
template (`agent-fun/replay/v2`): it reads `hello`/`batch` messages on
stdin and answers each batch with `orders` on stdout.

Strategy: early momentum scalps on freshly created pump.fun bonding
curves. A coin is bought only while its price and real SOL reserve rise
together with broad, buy-dominated flow. Every position has a
take-profit, stop-loss, trailing exit, inactivity exit and time stop.
A pacing rule tracks the round-trip guardrail (20 distinct coins with
at least 0.01 SOL bought each) against a 6-hour slot horizon and adds
small quick-exit trades only if the bot falls behind pace.

Run locally against the competition kit:

```
node cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```

License: MIT (see `LICENSE`).
