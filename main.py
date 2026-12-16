#!/usr/bin/env python3
"""Solana 1H Bars Sprint entry: risk-managed cross-sectional momentum.

Protocol: agent-fun/bars-replay/v1 (hello / batch / reply / done, one JSON
object per line on stdin/stdout). Standard library only, fully deterministic:
no clock, no environment, no randomness, so the grader's two executions of
this bot produce byte-identical action logs.

Strategy sketch (hourly bars, long only, 72-hour forward window, ranked by
net PnL and required to beat an equal-weight buy-and-hold of the universe):

* Start diversified, not flat. With no warm-up history the first tradable bar
  buys an equal slice of every symbol (20% of equity in total). That keeps
  participation if the window opens with a rally, while leaving most capital
  in cash until there is evidence about the regime. With a warm-up, the
  history is already there and the bot goes straight to signal targets.
* Let the market set the exposure. Each bar the bot measures breadth (share
  of symbols with positive 12-bar momentum) and the median 12-bar return,
  and maps them to a gross exposure between 5% and 97%. A broad uptrend is
  traded almost fully invested; a broad downtrend is mostly cash, which is
  how a long-only bot beats buy-and-hold when the universe falls.
* Concentrate in relative strength. Symbols are ranked by a blend of 6/12/24
  -bar momentum and EMA(6) vs EMA(18) trend, lightly penalised for hourly
  volatility, with entry/hold hysteresis so positions do not rotate on noise.
  Only the top five with a clear score are held, sized by
  score over volatility and capped at 24% of equity each (under the 25%
  harness cap), so winners get room without any single name dominating.
* Cut losers mechanically. A position is sold in full on a -6.5% stop versus
  average cost, on a 4% trailing stop once it has been up 5%, or on a trend
  break (fast EMA below slow EMA with negative 6-bar momentum). Stopped
  symbols sit out an 8-bar cooldown so the bot does not immediately re-buy
  what it just cut. An equity drawdown brake halves target exposure past an
  8% drawdown from the peak and caps it at 10% past 12%, keeping the bot far
  inside the 25% maximum-drawdown guardrail.
* Trade sparingly. Orders fill at the next bar's open with a 10 bps fee and
  5 bps modelled slippage, so churn is a real cost: target-driven trading
  happens twice a day (plus one early confirmation bar), only when a position
  is at least 4% of equity away from target, with a per-symbol order
  cooldown, and buys are funded only from cash already held (a sell's
  proceeds never fund a same-reply buy; the top-up happens on a later bar
  once the cash has landed). A small minimum-activity tranche late in the
  window keeps a quiet market from leaving the bot under the 8-trade
  guardrail.

Parameters are round, conventional values (6/12/24-bar lookbacks, top-5 of 7,
stops in the 4-7% range for hourly crypto) chosen for robustness across
regimes rather than fitted to the development window.
"""

import json
import math
import sys

# --- strategy parameters (round values, deliberately not curve-fitted) ---
INITIAL_EXPOSURE = 0.20        # first-bar diversified stake when no history
MIN_EXPOSURE = 0.05            # exposure floor in a confirmed downtrend
MAX_EXPOSURE = 0.97            # exposure cap in a confirmed uptrend
TOP_N = 5                      # symbols held at once (of a 7-symbol universe)
MAX_WEIGHT = 0.24              # per-symbol cap, under the 25% harness cap
REBALANCE_EVERY_BARS = 12      # target-driven trades at most twice a day
REBALANCE_TOLERANCE = 0.04     # ignore target drift smaller than 4% of equity
ORDER_COOLDOWN_BARS = 6        # minimum bars between orders in one symbol
ENTRY_SCORE = 0.010            # minimum score for a new position
HOLD_SCORE = -0.004            # a held name is kept while its score beats this
HOLD_BONUS = 0.006             # ranking stickiness for names already held
STOP_LOSS = -0.065             # hard stop versus average cost
TRAILING_ARM = 0.05            # peak gain that arms the trailing stop
TRAILING_STOP = -0.04          # give-back from peak close that exits
TREND_BREAK_MOM6 = -0.010      # 6-bar momentum that confirms a trend break
STOP_COOLDOWN_BARS = 8         # sit-out after a risk exit
DRAWDOWN_HALVE = 0.08          # equity drawdown that halves exposure
DRAWDOWN_CAP = 0.12            # equity drawdown that caps exposure at 10%
BUY_SLIPPAGE_BPS = 250         # reject buys gapping more than 2.5% overnight
SELL_SLIPPAGE_BPS = 400        # exits are more urgent: tolerate a 4% gap
MIN_TRADE_FRACTION = 0.008     # ignore buys under 0.8% of equity (dust)
PROBE_BAR = 36                 # minimum-activity probe if still barely traded
PROBE_WEIGHT = 0.03            # per-symbol probe size (top names by score)


def clamp(value, low, high):
    return low if value < low else high if value > high else value


def median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class SymbolState:
    """Per-symbol history and position bookkeeping."""

    __slots__ = (
        "closes", "ema_fast", "ema_slow", "peak_close", "held_since",
        "cooldown_until", "last_order_seq",
    )

    def __init__(self):
        self.closes = []            # latest close per batch (None before first bar)
        self.ema_fast = None
        self.ema_slow = None
        self.peak_close = None      # highest close while the position is held
        self.held_since = None      # tradable seq the position was first seen
        self.cooldown_until = -1    # tradable seq before which not to re-enter
        self.last_order_seq = -10 ** 9

    def record(self, close):
        self.closes.append(close)
        if close is None:
            return
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
        else:
            self.ema_fast += (2.0 / 7.0) * (close - self.ema_fast)    # EMA(6)
            self.ema_slow += (2.0 / 19.0) * (close - self.ema_slow)   # EMA(18)

    def known_closes(self):
        return [c for c in self.closes if c is not None]

    def momentum(self, bars):
        known = self.known_closes()
        if len(known) <= bars:
            return None
        return known[-1] / known[-1 - bars] - 1.0

    def volatility(self, bars=24):
        known = self.known_closes()[-(bars + 1):]
        if len(known) < 7:
            return None
        returns = [math.log(known[i] / known[i - 1]) for i in range(1, len(known))]
        mean = sum(returns) / len(returns)
        variance = sum((r - mean) ** 2 for r in returns) / len(returns)
        return math.sqrt(variance)

    def ema_gap(self):
        if self.ema_fast is None or not self.ema_slow:
            return None
        return self.ema_fast / self.ema_slow - 1.0

    def score(self):
        """Relative-strength score in return units; None without history."""
        mom6 = self.momentum(6)
        mom12 = self.momentum(12)
        if mom6 is None and mom12 is None:
            return None
        mom24 = self.momentum(24)
        base12 = mom12 if mom12 is not None else mom6
        base6 = mom6 if mom6 is not None else mom12
        base24 = mom24 if mom24 is not None else base12
        gap = self.ema_gap() or 0.0
        vol = self.volatility()
        vol_penalty = 0.35 * vol if vol is not None else 0.0
        return 0.45 * base12 + 0.30 * base6 + 0.15 * base24 + 0.60 * gap - vol_penalty


class Strategy:
    """Decides the orders for one batch. Pure function of the bars seen."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.state = {symbol: SymbolState() for symbol in self.symbols}
        self.peak_equity = None
        self.orders_sent = 0
        self.pending_topup = False  # sells sent last bar; buys may follow now

    # -- account helpers -------------------------------------------------
    def position_value(self, symbol, qty, close):
        if qty <= 0 or close is None:
            return 0
        meta = self.scales[symbol]
        return qty * close * 10 ** self.quote_scale // 10 ** (meta["qty_scale"] + meta["price_scale"])

    def average_cost_close(self, symbol, qty, cost):
        """Average cost expressed in the same integer units as bar closes."""
        if qty <= 0:
            return None
        meta = self.scales[symbol]
        exponent = meta["qty_scale"] + meta["price_scale"] - self.quote_scale
        return cost * 10 ** exponent / qty

    # -- regime / targets --------------------------------------------------
    def regime_exposure(self):
        mom12 = []
        breadth_hits = 0
        breadth_total = 0
        for symbol in self.symbols:
            state = self.state[symbol]
            value = state.momentum(12)
            if value is None:
                value = state.momentum(6)
                if value is not None:
                    value *= 1.6  # 6-bar move scaled toward a 12-bar yardstick
            if value is None:
                continue
            mom12.append(value)
            breadth_total += 1
            if value > 0:
                breadth_hits += 1
        if not mom12:
            return INITIAL_EXPOSURE
        breadth = breadth_hits / breadth_total
        # Defensive mapping: a negative median 12-bar return with weak
        # breadth parks almost everything in cash; full exposure needs both
        # a clearly positive median move and most symbols participating.
        exposure = 0.45 + 8.0 * median(mom12) + 0.60 * (breadth - 0.5)
        return clamp(exposure, MIN_EXPOSURE, MAX_EXPOSURE)

    def target_weights(self, tradable_seq, exposure, held):
        """Signal targets: top-N positive scores, score/vol sized, capped.

        New entries need absolute as well as relative strength (positive
        12-bar momentum, fast EMA not below the slow one, a clear score),
        while a name already held is kept on a much weaker reading. That
        hysteresis is what stops the bot rotating on noise every few bars
        and paying the fee-plus-slippage toll each time.
        """
        ranked = []
        for symbol in self.symbols:
            state = self.state[symbol]
            known = state.known_closes()
            if not known:
                continue
            score = state.score()
            if score is None:
                continue
            gap = state.ema_gap() or 0.0
            mom6 = state.momentum(6)
            mom12 = state.momentum(12)
            if symbol in held:
                if score <= HOLD_SCORE or gap < -0.01:
                    continue
                rank_score = score + HOLD_BONUS
            else:
                absolute_ok = (mom12 is not None and mom12 > 0) or \
                    (mom12 is None and mom6 is not None and mom6 > 0.004)
                if score <= ENTRY_SCORE or gap < -0.001 or not absolute_ok:
                    continue
                if tradable_seq < state.cooldown_until:
                    continue
                rank_score = score
            vol = state.volatility()
            vol_factor = clamp((vol or 0.008) / 0.008, 0.7, 1.6)
            ranked.append((rank_score, symbol, max(score, 0.004) / vol_factor))
        # Highest score first; symbol name breaks ties deterministically.
        ranked.sort(key=lambda item: (-item[0], item[1]))
        chosen = ranked[:TOP_N]
        if not chosen or exposure <= 0:
            return {}
        total_strength = sum(item[2] for item in chosen)
        weights = {symbol: exposure * strength / total_strength
                   for _, symbol, strength in chosen}
        # Cap each name and hand the excess to the names still under the cap.
        for _ in range(len(weights)):
            excess = sum(w - MAX_WEIGHT for w in weights.values() if w > MAX_WEIGHT)
            if excess <= 0:
                break
            under = [s for s, w in weights.items() if w < MAX_WEIGHT]
            if not under:
                break
            for symbol in weights:
                if weights[symbol] > MAX_WEIGHT:
                    weights[symbol] = MAX_WEIGHT
            share = excess / len(under)
            for symbol in under:
                weights[symbol] = min(MAX_WEIGHT, weights[symbol] + share)
        return weights

    def risk_exits(self, tradable_seq, positions):
        """Symbols to sell in full this bar, whatever the targets say."""
        exits = set()
        for symbol, holding in positions.items():
            state = self.state[symbol]
            known = state.known_closes()
            if not known:
                continue
            close = known[-1]
            if state.peak_close is None or close > state.peak_close:
                state.peak_close = close
            cost_close = self.average_cost_close(symbol, holding[0], holding[1])
            pnl = close / cost_close - 1.0 if cost_close else 0.0
            peak_gain = state.peak_close / cost_close - 1.0 if cost_close else 0.0
            give_back = close / state.peak_close - 1.0 if state.peak_close else 0.0
            gap = state.ema_gap() or 0.0
            mom6 = state.momentum(6)
            held_bars = tradable_seq - (state.held_since or tradable_seq)
            hard_stop = pnl <= STOP_LOSS
            trailing = peak_gain >= TRAILING_ARM and give_back <= TRAILING_STOP
            trend_break = (
                held_bars >= 4 and gap < 0 and mom6 is not None
                and mom6 <= TREND_BREAK_MOM6 and pnl < 0.02
            )
            if hard_stop or trailing or trend_break:
                exits.add(symbol)
                state.cooldown_until = tradable_seq + STOP_COOLDOWN_BARS
        return exits

    # -- main decision -----------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        bars = {bar["symbol"]: bar for bar in batch["bars"]}
        for symbol in self.symbols:
            bar = bars.get(symbol)
            if bar is not None:
                self.state[symbol].record(int(bar["c"]))
            else:
                known = self.state[symbol].known_closes()
                self.state[symbol].record(known[-1] if known else None)
        if seq < self.warmup_bars:
            return []  # warm-up orders are rejected; only build history
        tradable_seq = seq - self.warmup_bars

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= 0:
            return []
        positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"] if int(p["qty"]) > 0
        }
        for symbol in self.symbols:
            state = self.state[symbol]
            if symbol in positions:
                if state.held_since is None:
                    state.held_since = tradable_seq
                    known = state.known_closes()
                    state.peak_close = known[-1] if known else None
            else:
                state.held_since = None
                state.peak_close = None

        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        history_bars = max(len(self.state[s].known_closes()) for s in self.symbols)
        exits = self.risk_exits(tradable_seq, positions)

        if tradable_seq == 0 and not positions and history_bars < 7:
            # No evidence yet: equal slices of everything, mostly cash.
            priced = [s for s in self.symbols if self.state[s].known_closes()]
            targets = {s: INITIAL_EXPOSURE / len(priced) for s in priced} if priced else {}
        else:
            exposure = self.regime_exposure()
            if drawdown >= DRAWDOWN_CAP:
                exposure = min(exposure, 0.10)
            elif drawdown >= DRAWDOWN_HALVE:
                exposure *= 0.5
            targets = self.target_weights(tradable_seq, exposure, set(positions))
        for symbol in exits:
            targets.pop(symbol, None)

        orders = []
        # Target-driven trading happens on a 12-bar cadence, plus one early
        # confirmation bar at bar 6 so a window that opens with a decisive
        # move is answered within hours, not half a day. Risk exits are
        # always allowed, and buys may also follow on the bar after sells so
        # the proceeds (which never fund a same-reply buy) can be redeployed.
        rebalance_bar = tradable_seq % REBALANCE_EVERY_BARS == 0 or tradable_seq == 6
        allow_buys = rebalance_bar or self.pending_topup
        self.pending_topup = False
        max_orders = int(self.caps["max_orders_per_bar"])
        current_weight = {}
        for symbol in self.symbols:
            qty = positions.get(symbol, (0, 0))[0]
            known = self.state[symbol].known_closes()
            close = known[-1] if known else None
            current_weight[symbol] = self.position_value(symbol, qty, close) / equity

        # Sells first: exits and trims toward target.
        for symbol in self.symbols:
            if len(orders) >= max_orders or symbol not in positions:
                continue
            target = targets.get(symbol, 0.0)
            current = current_weight[symbol]
            if symbol not in exits:
                if not rebalance_bar or current - target < REBALANCE_TOLERANCE:
                    continue
                if tradable_seq - self.state[symbol].last_order_seq < ORDER_COOLDOWN_BARS:
                    continue
            qty = positions[symbol][0]
            if target <= 0 or current <= 0:
                sell_qty = qty
            else:
                fraction = (current - target) / current
                sell_qty = qty if fraction > 0.92 else int(qty * fraction)
            if sell_qty <= 0:
                continue
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": str(sell_qty),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            self.state[symbol].last_order_seq = tradable_seq

        if orders and targets:
            self.pending_topup = True

        # Buys from cash already held, strongest target gap first.
        buy_candidates = []
        for symbol, target in targets.items():
            if not allow_buys:
                break
            gap = target - current_weight.get(symbol, 0.0)
            if gap < REBALANCE_TOLERANCE and tradable_seq > 0:
                continue
            if tradable_seq - self.state[symbol].last_order_seq < ORDER_COOLDOWN_BARS:
                continue
            buy_candidates.append((gap, symbol, target))
        buy_candidates.sort(key=lambda item: (-item[0], item[1]))
        weight_cap = int(self.caps["max_weight_bps"]) / 10000.0
        for gap, symbol, target in buy_candidates:
            if len(orders) >= max_orders or cash <= 0:
                break
            room = min(target, weight_cap - 0.005) - current_weight.get(symbol, 0.0)
            amount = int(min(gap, room) * equity)
            amount = min(amount, cash)
            if amount < max(self.min_notional, int(MIN_TRADE_FRACTION * equity)):
                continue
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            cash -= amount
            self.state[symbol].last_order_seq = tradable_seq

        if rebalance_bar and tradable_seq >= PROBE_BAR \
                and self.orders_sent + len(orders) < 8:
            # Minimum-activity probe: the guardrail needs at least 8 trades,
            # and a quiet window (or a warm-up start that deployed once and
            # held) may not have produced them. Add one small tranche in the
            # best-scored names; the normal exits still apply afterwards.
            # Re-checked at every later rebalance bar, so a rejected probe
            # fill is retried rather than leaving the bot under the minimum.
            scored = sorted(
                ((self.state[s].score() or -1.0, s) for s in self.symbols
                 if self.state[s].known_closes() and s not in exits),
                key=lambda item: (-item[0], item[1]),
            )
            already = {order["symbol"] for order in orders}
            for _score, symbol in scored:
                if len(orders) >= max_orders or cash <= 0:
                    break
                if symbol in already:
                    continue
                if current_weight.get(symbol, 0.0) + PROBE_WEIGHT > MAX_WEIGHT:
                    continue
                amount = min(int(PROBE_WEIGHT * equity), cash)
                if amount < self.min_notional:
                    continue
                orders.append({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": str(amount),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                cash -= amount
                self.state[symbol].last_order_seq = tradable_seq
                if self.orders_sent + len(orders) >= 10:
                    break

        for index, order in enumerate(orders):
            order["client_id"] = "s%d-%d" % (seq, index)
        self.orders_sent += len(orders)
        return orders


def run(stream_in=None, stream_out=None):
    """Speak bars-replay/v1 until the done message, then return."""
    source = stream_in if stream_in is not None else sys.stdin
    sink = stream_out if stream_out is not None else sys.stdout
    strategy = None
    for line in source:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            strategy = Strategy(message)
        elif kind == "batch":
            if strategy is None:
                raise ValueError("batch before hello")
            orders = strategy.on_batch(message)
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            sink.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sink.flush()
        elif kind == "done":
            return
        else:
            raise ValueError("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    run()
