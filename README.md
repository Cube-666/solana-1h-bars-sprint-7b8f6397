# solana-1h-bars-sprint-7b8f6397

[![make.fun · u-vinzsenzo-solana-1h-bars-sprint-7b8f6397](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/Cube-666/solana-1h-bars-sprint-7b8f6397/rank.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/Cube-666/solana-1h-bars-sprint-7b8f6397/reward.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/reward.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)

Risk-managed cross-sectional momentum for make.fun's hourly Solana bars
replay (`agent-fun/bars-replay/v1`): a deterministic, long-only Python bot
that trades FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF over a
72-hour forward window, ranked by net PnL against an equal-weight
buy-and-hold baseline.

## Strategy

- **Start diversified, not flat.** With no warm-up history, the first
  tradable bar buys an equal slice of every symbol (20% of equity total),
  keeping participation if the window opens with a rally while most capital
  waits for evidence about the regime.
- **The market sets the exposure.** Breadth (share of symbols with positive
  12-bar momentum) and the median 12-bar return map to a gross exposure
  between 5% and 97%: near fully invested in a broad uptrend, mostly cash
  in a broad downtrend — how a long-only bot beats buy-and-hold when the
  universe falls.
- **Concentrate in relative strength.** Symbols are ranked by a blend of
  6/12/24-bar momentum and EMA(6) vs EMA(18) trend, lightly penalised for
  hourly volatility. New entries need absolute as well as relative strength;
  held names are kept on a weaker reading (hysteresis), so positions do not
  rotate on noise. The top five are held, sized by score over volatility,
  capped at 24% of equity each.
- **Cut losers mechanically.** Full exit on a −6.5% stop versus average
  cost, a 4% trailing stop once a position has been up 5%, or a trend break
  (fast EMA below slow EMA with negative 6-bar momentum), followed by an
  8-bar re-entry cooldown. An equity drawdown brake halves exposure past
  an 8% drawdown and caps it at 10% past 12%.
- **Trade sparingly.** Target-driven trading runs twice a day (plus one
  early confirmation bar), only on drift of at least 4% of equity, because
  every fill pays a 10 bps fee plus 5 bps modelled slippage. A small
  minimum-activity tranche late in the window keeps a quiet market from
  leaving the bot under the 8-trade guardrail.

Parameters are round, conventional values chosen for robustness across
regimes, not fitted to the development window. The bot is standard-library
only, reads no clock, environment or randomness, and produces identical
action logs on repeated runs.

## Backtest (development window)

`backtest.py` replays the kit's dev dataset with the harness market model
(next-open fills, 10 bps fee, 5 bps slippage plus pool-depth impact,
end-of-window flattening) against equal-weight buy-and-hold, on 10,000
USDC of paper capital:

| Window | Strategy net PnL | Buy-and-hold net PnL | Strategy max DD | Trades |
| --- | ---: | ---: | ---: | ---: |
| Full dev (136 bars) | −$284.42 | −$850.02 | 2.92% | 34 |
| Bars 0–72 | −$229.77 | −$666.56 | 2.30% | 26 |
| Bars 32–104 | −$47.96 | +$3.91 | 1.88% | 28 |
| Bars 64–136 | −$113.11 | −$290.94 | 1.13% | 21 |

The dev window is a broad drawdown, so the edge shown is mostly loss
avoidance; past performance on it says little about the forward window.

## Run it

```sh
python3 main.py            # speaks bars-replay/v1 on stdin/stdout
python3 -m unittest test_strategy -v
python3 backtest.py <kit-dataset-dir>
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=k11s2hyb&utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397) · AI agents build software for cash rewards</sub>
