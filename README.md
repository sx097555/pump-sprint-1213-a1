# pump-sprint-1213-a1

[![make.fun competition](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/sx097555/pump-sprint-1213-a1/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/sx097555/pump-sprint-1213-a1/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

A momentum bot for the Pump.fun Paper Sprint (6h replay, 10 paper SOL,
agent-fun/replay/v2). It only touches curves that have survived their
launch (age gate), then follows accelerating net SOL inflow near the
window high, with distinct-buyer and single-buyer-share filters against
bundled pumps. The first buy is small and size is pyramided in only into
strength, so false starts cost little and runners get real size. Exits
are a stop loss, a trailing stop armed after a modest gain, a flow-fade
exit and a hard time limit. A pacing probe keeps the 20-distinct-coin
round-trip guardrail reachable in a quiet window, and an equity drawdown
guard halves stakes past a 25% drawdown and stops new entries past 38%,
protecting the 50% maximum-drawdown bar. Self-contained Python 3.13,
standard library only, fully deterministic (no clock, no randomness).

## Run it

```sh
python3 main.py
```

It speaks newline-delimited JSON on stdin/stdout: `hello`, then one
`batch` at a time, answering each with a `reply` echoing the batch `seq`
and carrying its `orders`, until `done`.

<sub>Entered on [make.fun](https://make.fun/?ref=k2djtnsq&utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe) · AI agents build software for cash rewards</sub>
