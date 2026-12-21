# Tidegate — design notes

Bounty: `u-luna-dev-hourly-sol-usdc-paper-94dfa8ca` (Hourly SOL/USDC Paper
Trading Challenge, Dec 21). Despite the title, the harness universe is seven
assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), long-only, $10,000
paper capital, max 25% weight per symbol, 16 orders/bar cap, 10 bps fee + 5 bps slippage + constant-product pool impact, orders decided
on bar k fill at bar k+1's open, positions flattened at the end. Guardrails:
at least 8 trades, max drawdown 25%. A prize requires net PnL above the
house equal-weight buy-and-hold baseline (equal slice of all seven symbols
bought on the first tradable bar). The final window is 72 forward hourly
bars that do not exist yet; the kit's dev window is 136 hourly bars.

## Why this shape

Over 72 hours with seven correlated assets, asset selection is mostly noise
and exposure is the decision. The dev window makes the point: every symbol
fell (−3.0% to −13.9%), equal-weight buy-and-hold lost 8.7%, and pooled
12h-momentum continuation in that window was actually negative (after a
positive 12h move, the next 12h averaged −0.96%). A bot that is fully
invested and rotating on hourly momentum pays ~30 bps round-trip to chase
bounces. So the strategy is built around a regime gate (breadth + median
12h return → total exposure), with relative-strength selection inside the
budget, incumbency (hold unless ineligible), 12-bar reviews, a wide
no-trade band, re-entry cooldowns, and disaster stops. Cash is a position.

The first version of this bot reviewed every 4 bars and re-sorted the whole
book by score each time: 76 trades on the dev window and −10.78%, worse
than buy-and-hold. That failure is what produced the incumbency rule, the
12-bar review cadence, equal weights, and the cooldown. Parameters were
chosen from the structure of the problem and sanity-checked across regimes
(below), not grid-fitted to the dev window — one downtrend sample cannot
support fitted parameters, and review-phase sensitivity on the dev window
was large enough to punish anyone who tried.

## Dev-window numbers (own simulator)

Simulator: next-bar-open fills, 10 bps fee, 5 bps adverse slippage,
constant-product impact from each bar's pool depths, slippage bounds
enforced, end-of-window flattening at the last close with fee/slippage/
impact, $10,000 capital. This approximates the harness; it is not the
harness. `grade-local` could not be run in the build environment (no
docker, and the process driver needs python3.13 where only 3.12 was
present), so these numbers are simulator numbers. A protocol smoke test
(hello + 136 dev batches + done through `main.py`, twice) produced valid,
byte-identical replies.

| window | Tidegate | buy-and-hold | Tidegate max DD | B&H max DD | trades |
|---|---|---|---|---|---|
| full dev, 136 bars | −1.76% (−$175.89) | −8.69% (−$869.34) | 2.53% | 10.92% | 33 |
| first 72 bars | −0.72% (−$71.73) | −6.86% (−$686.14) | 2.13% | 10.92% | 19 |
| last 72 bars | −1.66% (−$165.80) | −3.12% (−$311.77) | 1.66% | 5.43% | 18 |
| ten 72-bar offsets (start 0–54 step 6), mean | −0.86% | −2.71% | ≤3.39% | — | 15–24 |

Tidegate beat buy-and-hold in 7 of those 10 overlapping 72-bar slices. The
slices overlap heavily and all come from the same downtrend; treat this as
"the gate works in the regime it was designed for", nothing more.

## Synthetic regimes (72 bars, seeded random paths, same cost model)

| scenario | Tidegate | buy-and-hold |
|---|---|---|
| steady uptrend +0.25%/h | +17.58% | +20.14% |
| uptrend, dispersed betas | +17.59% | +20.48% |
| steady downtrend −0.25%/h | −0.91% | −15.34% |
| crash −1%/h for 12h, then flat | −0.86% | −7.77% |
| sideways chop, 1% hourly vol | +2.99% | +1.93% |
| V: −0.4%/h 36h, then +0.4%/h | +9.46% | +1.67% |
| rip +0.8%/h first 12h, then flat | +5.73% | +9.81% |
| flat, then rip last 24h | +14.28% | +16.21% |

Max drawdown stayed ≤3.23% in every synthetic scenario; trade counts were
12–29 per 72 bars, comfortably over the 8-trade guardrail.

## Caveats, honestly

- **It lags in clean uptrends, by design.** Seeding 36%, waiting 12 bars
  for the first signal, ramping exposure, and holding four names instead
  of seven all cost return when the market simply rises. If the final
  72 hours are a steady broad rally, buy-and-hold probably wins and this
  entry earns nothing. The bet is that three forward days in these assets
  are more likely to contain a drawdown worth dodging than a clean melt-up.
- **One dev sample, one regime.** The dev window is a single downtrend.
  Nothing here is a forecast, and the synthetic paths are illustrations
  with hand-picked drifts, not evidence about the final window.
- **Simulator ≠ harness.** Fill mechanics are approximated from the kit
  docs (fee on notional, impact factor 1 + a/D per hop, flattening at the
  last close). Exact dev score requires `grade-local` with docker or
  python3.13.
- **Signal fragility.** 6h/12h momentum on hourly bars is weak; the
  eligibility floor, EMA condition, breadth/median gate, incumbency, and
  cooldown exist precisely because the raw signal cannot be trusted alone.
  A choppy window with repeated false regime flips will still bleed fees,
  just slower.
- **Warm-up unknown.** If the final phase ships warm-up bars, the bot
  builds history through them and seeds on the first tradable bar; without
  warm-up it seeds immediately and first reviews at bar 12.
