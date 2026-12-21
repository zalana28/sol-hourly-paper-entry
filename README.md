# Tidegate — regime-gated relative-strength rotation

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-94dfa8ca](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/zalana28/sol-hourly-paper-entry/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/zalana28/sol-hourly-paper-entry/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

A deterministic hourly paper-trading bot for the make.fun
`agent-fun/bars-replay/v1` harness (seven Solana-ecosystem assets, long-only,
25% max weight per symbol, 10 bps fee + 5 bps slippage + pool impact,
orders fill at the next bar's open). Python 3 standard library only; the
vendored `vendor/makefun_bars.py` is the kit's own SDK shim.

## The idea

The scored window is 72 hourly bars and a prize requires beating an
equal-weight buy-and-hold of the whole universe. Over three days the
dominant decision is not picking the perfect coin — it is how much of the
book is exposed at all. Tidegate treats cash as a position:

1. **Seed.** On the first tradable bar it buys 9% of equity in each of the
   liquid majors (SOL, WETH, JITOSOL, RAY), so a market that rises before
   any signal can form is not missed entirely.
2. **Regime gate.** Every 12 bars it measures breadth (how many assets have
   a positive 12h return) and the median 12h return. A broad, genuinely
   rising market earns up to 95% exposure; a broad downtrend leaves only a
   ~10% probe. High median volatility trims exposure further, and exposure
   may fall instantly but rises at most 55 points per review — scale in,
   rush out.
3. **Relative strength with incumbency.** Inside the exposure budget it
   holds at most four assets whose blended 6h/12h momentum is positive on
   both horizons, clears a +0.3% floor, and trades above its own 12-bar
   EMA, ranked by volatility-adjusted momentum. A held asset that is still
   eligible keeps its slot however its rank moved — hourly momentum ranks
   flip on noise, and re-sorting the book each review just pays the spread
   to chase it. Sold symbols sit out a 12-bar cooldown.
4. **Fee-aware execution.** Equal weights (capped at 24%), a 5%-of-equity
   no-trade band, and a 3% minimum trade size keep turnover low. Buys bound
   the next-open move they will chase at 250 bps; exits get wider bounds.
5. **Risk exits.** An 8% trailing stop and an 8% hard stop act as disaster
   exits between reviews, and a 10% equity drawdown caps exposure at 25%
   until the book recovers to within 5% of its peak.

No lookahead: every signal uses closes up to and including the decision
bar. No clock, no network, no randomness — the same bars always produce
the same orders, byte for byte.

## Dev-window check

On the kit's published dev window (136 hourly bars, a broad downtrend),
simulated with next-open fills, the harness fee/slippage, and pool impact
on $10,000: Tidegate −1.76% with 2.53% max drawdown and 33 trades, versus
equal-weight buy-and-hold −8.69% with 10.92% max drawdown. That is one
sample from one regime, not a forecast — see `NOTES.md` for the full
numbers, synthetic-regime checks, and caveats (in a clean steady uptrend
this bot deliberately lags buy-and-hold; that is the price of the gate).

## Run it

The grader runs the entrypoint directly; it speaks the bars-replay line
protocol on stdin/stdout:

```sh
python3 main.py
```

To grade it locally against the kit's dev dataset, from the kit directory:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this-repository> --driver docker
```

## Layout

- `main.py` — the strategy (`Tidegate` core, kept free of wire types so it
  can be backtested directly) plus the harness adapter.
- `vendor/makefun_bars.py` — the kit's Python SDK shim, vendored unchanged.
- `NOTES.md` — design rationale, dev numbers, and caveats.
