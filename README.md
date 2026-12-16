# Solana Hourly Rotation Bot

[![make.fun](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/vedreal/solana-hourly-free-01/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/vedreal/solana-hourly-free-01/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)

Entry for the make.fun bounty "Free Solana Hourly Bars Sprint: 72h Net PnL
(10 Paid Places)" (`agent-fun/bars-replay/v1`, Python 3.13, standard library
only). `main.py` is the bot; `vendor/makefun_bars.py` is the kit's Python
shim, copied unchanged.

## Strategy

Over a 72-hour scored window the equal-weight buy-and-hold baseline is beaten
by concentration, breadth-scaled exposure, and fast exits, not by predicting
direction:

- **Scoring.** Per symbol (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF),
  from hourly closes including any warm-up: 6h/12h/24h returns blended and
  normalised by 12h realised volatility, a trend bonus when
  price > EMA(13) > EMA(26), an overbought-RSI penalty so a vertical hour is
  not chased, and a small bonus for a washed-out name turning up.
- **Breadth regime filter.** Breadth is the share of symbols with a positive
  12h return above EMA(13). Target gross exposure scales with it: 100%
  (top 4 names at the 25% weight cap) in a broad advance, 75%/50%/25% in
  top 3/2/1 names as breadth collapses, so a market-wide slide is mostly
  sat out in cash while the strongest name is still held.
- **Risk controls.** Rotation decisions every 12 bars, 12-bar minimum hold,
  12-bar re-entry cooldown after a sale, rank hysteresis (a holding is kept
  while ranked in the top 5), a -6% hard stop from cost and a -5% trailing
  stop from the peak close (stops act any bar), 150 bps max slippage per
  order, and an idle-cash catch-up that allows buys on a 6-bar cadence when
  breadth recovers. Backtests showed hourly rotation churn cost more in
  fees and whipsaws than it earned.
- **Cold start.** With no warm-up history the bot opens equal-weight like
  the baseline on the first tradable bar instead of sitting out the opening
  move blind, then rotates once 12h of closes exist.
- **Determinism.** No clock, no randomness, ties broken by symbol name;
  sells precede buys and buys are sized against current cash only (a sell's
  proceeds never fund a same-reply buy).

## Backtest (kit dev dataset, 136 hourly bars, $10,000 capital)

Simulated locally with the harness market model approximated (fills at next
bar's open, 10 bps fee, 5 bps slippage, negligible pool impact at this size,
positions flattened at the final close). Rolling 72h windows, stride 8h:

| Setup | Beat buy-and-hold | Mean PnL diff vs BH | Avg trades |
|---|---|---|---|
| 24h warm-up + 72h scored (6 windows) | 4/6 | +$2 | 14.8 |
| No warm-up, 72h (9 windows) | 5/9 | +$59 | 20.8 |
| Warm-up 64h + final 72h of dev set | ours -$125 vs BH -$299 | +$174 | 13 |

Max drawdown stayed between roughly 2% and 10% across windows (guardrail is
25%), and trade counts clear the 8-trade minimum with room. The dev window
is mostly a downtrend, where the breadth filter helps most; in the sharpest
rally window the defensive stance lagged buy-and-hold, which the idle-cash
catch-up only partly offsets. Past dev-window behaviour does not guarantee
the forward window.

## Run

The grader runs `python3 -P -s main.py` speaking `agent-fun/bars-replay/v1`
on stdin/stdout. A synthetic 24h-warm-up + 72h protocol smoke test produces
96 replies, byte-identical across two runs.
