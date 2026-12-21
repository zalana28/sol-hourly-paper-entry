"""Tidegate: a regime-gated relative-strength rotation bot for hourly bars.

Built for the make.fun bounty u-luna-dev-hourly-sol-usdc-paper-94dfa8ca
(agent-fun/bars-replay/v1). Deterministic, standard library only, no clock,
no network, no randomness: the same bars always produce the same orders.

Idea, in one paragraph: the final window is only 72 hourly bars across seven
correlated Solana-ecosystem assets, long-only, at most 25% of equity in any
one symbol, and a prize requires beating an equal-weight buy-and-hold of the
whole universe. Over three days the dominant decision is not picking the
perfect coin, it is how much of the book is exposed at all. So Tidegate
seeds a modest position in the liquid majors immediately (so a market that
rises from the first bar is not missed), then every few bars measures the
market regime -- breadth and the median 12h return across the universe --
and sets a total exposure target from it: near-full when most assets are
trending up, a small probe when they are not. Inside that exposure it holds
only the strongest few assets by volatility-adjusted momentum, capped per
symbol, and it rebalances through a wide no-trade band so the 10 bps fee
plus slippage is paid rarely. A trailing stop and an equity circuit breaker
cut exposure when the market turns against the book. Cash is a position.

Orders decided on bar k fill at bar k+1's open (harness latency), so every
signal here uses closes up to and including bar k only: no lookahead.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --------------------------------------------------------------------------
# Parameters. Chosen from the structure of the problem (72 hourly bars,
# 25% per-symbol cap, ~15 bps one-way cost before impact), not fitted to
# the dev window: the dev window is one downtrend sample, and tuning to it
# would be tuning to noise.
# --------------------------------------------------------------------------

SEED_SYMBOLS = ("SOL", "WETH", "JITOSOL", "RAY")  # liquid majors, seeded first
SEED_WEIGHT_EACH = 0.09          # 4 x 9% = 36% invested from the first bar
MAX_WEIGHT = 0.24                # under the harness 25% cap, with headroom
MAX_HOLDINGS = 4                 # concentration: leaders only
REBALANCE_EVERY = 12             # bars between target-weight reviews: 12h momentum
                                 # ranks flip on noise if reviewed more often
FIRST_REVIEW_BAR = 12            # need 13 closes for a 12h return
BAND = 0.05                      # no-trade band, as a fraction of equity
MIN_TRADE_FRACTION = 0.03        # ignore dust orders below 3% of equity
TRAIL_STOP = 0.08                # disaster exit: 8% under the peak close;
                                 # ordinary exits happen at reviews, not stops
HARD_STOP = 0.08                 # sell if position value falls 8% under cost
DD_HALVE = 0.10                  # equity drawdown that caps exposure low
DD_RELEASE = 0.05                # ...until drawdown recovers inside this
DD_EXPOSURE_CAP = 0.25
VOL_SOFT_CAP = 0.012             # median hourly vol above this trims exposure
VOL_TRIM = 0.7
BUY_SLIPPAGE_BPS = 250           # bound on next-open move we will chase
SELL_SLIPPAGE_BPS = 350
STOP_SLIPPAGE_BPS = 600          # exits matter more than price
# The guardrail asks for at least 8 trades. Seed buys plus rotations clear
# that in any lively window; in a dead-flat one, force one tighter review
# late in the window rather than rank below every qualifying entry.
TRADE_FLOOR_CHECK_BAR = 40
TRADE_FLOOR_ORDERS = 10
TIGHT_BAND = 0.02
COOLDOWN_BARS = 12               # a sold symbol cannot re-enter for this long
EXPOSURE_RAMP = 0.55             # exposure may fall at once but rises at most
                                 # this much per review: scale in, rush out. One
                                 # strong 12h print is a bounce until the next
                                 # review confirms it.
MOMENTUM_FLOOR = 0.003           # blended momentum must clear +0.3%, not just 0


def _log_return(closes, bars):
    """Log return over the last `bars` closes, or None without enough data."""
    if len(closes) <= bars:
        return None
    old = closes[-1 - bars]
    if old <= 0 or closes[-1] <= 0:
        return None
    return math.log(closes[-1] / old)


def _hourly_vol(closes, window=24):
    """Stdev of hourly log returns over the trailing window (0 if unknown)."""
    rets = [
        math.log(closes[i] / closes[i - 1])
        for i in range(max(1, len(closes) - window), len(closes))
        if closes[i] > 0 and closes[i - 1] > 0
    ]
    if len(rets) < 4:
        return 0.0
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))


def _ema(closes, span):
    """Exponential moving average seeded at the first close."""
    if not closes:
        return None
    alpha = 2.0 / (span + 1.0)
    value = closes[0]
    for price in closes[1:]:
        value += alpha * (price - value)
    return value


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class Tidegate:
    """The strategy core, kept free of wire types so it can be backtested.

    Feed it one bar at a time: the closes seen on that bar, cash and equity
    in quote units, and current positions as {symbol: (value, cost)} in
    quote units. It returns abstract orders: buys carry a notional, sells
    carry either sell_fraction (of the held quantity) or sell_value (quote
    units to trim). The adapter at the bottom turns those into wire orders.
    """

    def __init__(self, symbols):
        self.symbols = list(symbols)
        self.closes = {symbol: [] for symbol in self.symbols}
        self.peak_close = {}       # symbol -> highest close since entry
        self.entry_bar = {}        # symbol -> seq the position was first seen
        self.seeded = False
        self.orders_sent = 0
        self.peak_equity = 0
        self.dd_capped = False
        self.cooldown_until = {}   # symbol -> first seq it may re-enter

    # -- signal helpers ----------------------------------------------------

    def _score(self, symbol):
        """Volatility-adjusted momentum, or None if the asset is ineligible.

        Eligible means: positive blended 6h/12h momentum and price above its
        own 12-bar EMA. The score divides momentum by trailing volatility so
        a calm 2% grind outranks a wild 2% spike that costs more to hold.
        """
        closes = self.closes[symbol]
        ret6 = _log_return(closes, 6)
        ret12 = _log_return(closes, 12)
        if ret6 is None or ret12 is None:
            return None
        momentum = 0.5 * ret6 + 0.5 * ret12
        # Both horizons must agree and clear a floor: a lone 12h bounce in a
        # falling market is the classic knife this strategy refuses to catch.
        if momentum <= MOMENTUM_FLOOR or ret6 <= 0:
            return None
        ema = _ema(closes[-24:], 12)
        if ema is None or closes[-1] <= ema:
            return None
        vol = _hourly_vol(closes)
        return momentum / (vol * math.sqrt(12.0) + 0.002)

    def _exposure_target(self):
        """Total invested fraction implied by the market regime.

        Breadth (how many assets have a positive 12h return) and the median
        12h return decide. A broad uptrend earns near-full exposure; a broad
        downtrend leaves only a probe, because beating buy-and-hold in a
        falling market is mostly about not holding it. High median
        volatility trims whatever the regime allowed.
        """
        ret12 = []
        vols = []
        for symbol in self.symbols:
            r = _log_return(self.closes[symbol], 12)
            if r is not None:
                ret12.append(r)
                vols.append(_hourly_vol(self.closes[symbol]))
        if not ret12:
            return SEED_WEIGHT_EACH * len(SEED_SYMBOLS)
        breadth = sum(1 for r in ret12 if r > 0) / len(ret12)
        median_ret = _median(ret12)
        # The median asset must actually be rising before the book leans in:
        # breadth alone flatters a market where two memecoins bounce while
        # everything else slides.
        if breadth >= 5.0 / 7.0 and median_ret > 0.005:
            exposure = 0.95
        elif breadth >= 4.0 / 7.0 and median_ret > 0:
            exposure = 0.70
        elif breadth >= 3.0 / 7.0 and median_ret > -0.005:
            exposure = 0.40
        elif breadth >= 2.0 / 7.0:
            exposure = 0.20
        else:
            exposure = 0.10
        if _median(vols) > VOL_SOFT_CAP:
            exposure *= VOL_TRIM
        if self.dd_capped:
            exposure = min(exposure, DD_EXPOSURE_CAP)
        return exposure

    def _target_weights(self, seq, positions, equity):
        """{symbol: target weight} with incumbency: hold unless ineligible.

        Momentum ranks among correlated hourly assets flip on noise, and a
        bot that re-sorts its whole book at every review pays the fee and
        slippage spread to chase that noise. So a held asset that is still
        eligible keeps its slot however its rank moved; only ineligibility
        (momentum gone, price under its EMA) ejects it, and empty slots go
        to the strongest eligible assets not on cooldown. Weights are equal
        across the chosen set, capped per symbol: equal weights also stop
        small score wiggles from becoming trim-and-top-up churn. Whatever
        exposure cannot be placed under the caps stays in cash.
        """
        scores = {}
        for symbol in self.symbols:
            score = self._score(symbol)
            if score is not None:
                scores[symbol] = score
        chosen = [symbol for symbol in sorted(positions) if symbol in scores]
        newcomers = sorted(
            (symbol for symbol in scores
             if symbol not in chosen and seq >= self.cooldown_until.get(symbol, 0)),
            key=lambda symbol: (-scores[symbol], symbol),
        )
        for symbol in newcomers:
            if len(chosen) >= MAX_HOLDINGS:
                break
            chosen.append(symbol)
        if not chosen:
            return {}
        exposure = self._exposure_target()
        current_exposure = sum(v for v, _ in positions.values()) / equity if equity else 0.0
        exposure = min(exposure, current_exposure + EXPOSURE_RAMP)
        weight = min(MAX_WEIGHT, exposure / len(chosen))
        return {symbol: weight for symbol in chosen}

    # -- main decision ------------------------------------------------------

    def on_bar(self, seq, closes, cash, equity, positions, warming_up=False):
        """Decide this bar's orders. See the class docstring for inputs."""
        for symbol, price in closes.items():
            if symbol in self.closes and price and price > 0:
                self.closes[symbol].append(price)
        if warming_up or equity <= 0:
            return []

        # Track peaks for the trailing stop and the equity circuit breaker.
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown > DD_HALVE:
            self.dd_capped = True
        elif drawdown < DD_RELEASE:
            self.dd_capped = False
        for symbol in list(self.peak_close):
            if symbol not in positions:
                del self.peak_close[symbol]
                self.entry_bar.pop(symbol, None)
        for symbol in positions:
            price = self.closes[symbol][-1] if self.closes.get(symbol) else None
            if price:
                if symbol not in self.peak_close:
                    self.peak_close[symbol] = price
                    self.entry_bar[symbol] = seq
                else:
                    self.peak_close[symbol] = max(self.peak_close[symbol], price)

        orders = []

        # Seed: a modest majors position from the first tradable bar, so the
        # book participates if the window rises before any signal can form.
        if not self.seeded:
            self.seeded = True
            seeds = [s for s in SEED_SYMBOLS if s in self.symbols and self.closes[s]]
            if not seeds:
                seeds = [s for s in self.symbols if self.closes[s]][:MAX_HOLDINGS]
            for symbol in seeds:
                notional = int(equity * SEED_WEIGHT_EACH)
                if 0 < notional <= cash:
                    orders.append({"side": "buy", "symbol": symbol, "notional": notional,
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    cash -= notional
            self.orders_sent += len(orders)
            return orders

        # Stops are checked every bar, ahead of any scheduled review. A
        # position must be at least two bars old so the entry bar's own
        # noise cannot trigger an instant round trip.
        stopped = set()
        for symbol, (value, cost) in sorted(positions.items()):
            closes_sym = self.closes.get(symbol) or []
            if not closes_sym or seq - self.entry_bar.get(symbol, seq) < 2:
                continue
            peak = self.peak_close.get(symbol)
            trailing_hit = peak and closes_sym[-1] < peak * (1.0 - TRAIL_STOP)
            hard_hit = cost > 0 and value < cost * (1.0 - HARD_STOP)
            if trailing_hit or hard_hit:
                orders.append({"side": "sell", "symbol": symbol, "sell_fraction": 1.0,
                               "max_slippage_bps": STOP_SLIPPAGE_BPS})
                stopped.add(symbol)
                self.cooldown_until[symbol] = seq + COOLDOWN_BARS
        if stopped:
            self.orders_sent += len(orders)
            return orders

        # Scheduled review: move toward target weights, but only through
        # the no-trade band. Sells are decided first; their proceeds do not
        # fund buys in the same reply (the harness fills buys from cash on
        # hand), so buys are sized against cash alone and any shortfall
        # simply waits for the next review.
        review = seq >= FIRST_REVIEW_BAR and seq % REBALANCE_EVERY == 0
        band = BAND
        if (seq >= TRADE_FLOOR_CHECK_BAR and seq % 4 == 0
                and self.orders_sent < TRADE_FLOOR_ORDERS):
            review = True
            band = TIGHT_BAND
        if not review:
            return []

        targets = self._target_weights(seq, positions, equity)
        min_trade = equity * MIN_TRADE_FRACTION
        for symbol in sorted(set(positions) | set(targets)):
            current_value = positions.get(symbol, (0, 0))[0]
            current_weight = current_value / equity
            target_weight = targets.get(symbol, 0.0)
            diff = target_weight - current_weight
            if diff < -band and current_value > 0:
                if target_weight <= 0.0:
                    orders.append({"side": "sell", "symbol": symbol, "sell_fraction": 1.0,
                                   "max_slippage_bps": SELL_SLIPPAGE_BPS})
                    self.cooldown_until[symbol] = seq + COOLDOWN_BARS
                else:
                    trim = int(-diff * equity)
                    if trim >= min_trade:
                        orders.append({"side": "sell", "symbol": symbol, "sell_value": trim,
                                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
            elif diff > band:
                notional = int(min(diff * equity, cash))
                if notional >= min_trade:
                    orders.append({"side": "buy", "symbol": symbol, "notional": notional,
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    cash -= notional
        self.orders_sent += len(orders)
        return orders


# --------------------------------------------------------------------------
# Wire adapter: translate between the harness state and the strategy core.
# --------------------------------------------------------------------------

_strategy = None


def on_hello(state):
    global _strategy
    _strategy = Tidegate([s["symbol"] for s in state.hello["symbols"]])


def on_batch(state, batch):
    global _strategy
    if _strategy is None:
        on_hello(state)
    scales = {s["symbol"]: s["price_scale"] for s in state.hello["symbols"]}
    closes = {}
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        closes[symbol] = int(bar["c"]) / 10 ** scales[symbol]
    positions = {}
    for symbol, holding in state.positions.items():
        positions[symbol] = (state.value(symbol, holding.qty), holding.cost)
    abstract = _strategy.on_bar(
        seq=state.seq,
        closes=closes,
        cash=state.cash,
        equity=state.equity,
        positions=positions,
        warming_up=state.warming_up,
    )
    orders = []
    for order in abstract:
        symbol = order["symbol"]
        if order["side"] == "buy":
            room = state.weight_room(symbol)
            notional = min(order["notional"], room, state.cash)
            min_notional = int(state.hello["fees"]["min_notional_quote_units"])
            if notional < min_notional:
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": notional,
                           "max_slippage_bps": order["max_slippage_bps"]})
        else:
            holding = state.positions.get(symbol)
            if holding is None or holding.qty <= 0:
                continue
            if order.get("sell_fraction", 0) >= 0.999:
                qty = holding.qty
            else:
                value = state.value(symbol, holding.qty)
                if value <= 0:
                    continue
                qty = min(holding.qty, holding.qty * order["sell_value"] // value)
            if qty <= 0:
                continue
            orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                           "max_slippage_bps": order["max_slippage_bps"]})
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
