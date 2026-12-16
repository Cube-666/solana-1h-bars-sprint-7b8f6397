#!/usr/bin/env python3
"""Offline backtest of main.py against the kit's development dataset.

Usage:
    python3 backtest.py <kit-dataset-dir> [--warmup N]

The simulator mirrors the harness market model as documented in the kit SDK:
orders decided on bar k fill at bar k+1's open, moved by 5 bps modelled
slippage plus constant-product price impact against that bar's pool depth,
with a 10 bps fee. A buy whose next open gaps up more than its
max_slippage_bps from the decision close is rejected, likewise a sell
gapping down. The last bar's orders never fill; open positions are flattened
at the final close. A sell's proceeds only fund buys from the next bar on,
because cash is only credited when the fill lands.

It reports the strategy and an equal-weight buy-and-hold (the house baseline
a prize requires beating) on the full dev window and on three overlapping
72-bar slices, the length of the final window. This is a sanity check, not a
fit: the strategy parameters in main.py are round values chosen before
looking at slice-by-slice results.
"""

import gzip
import json
import os
import sys

import main as strategy_module

CAPITAL = 10_000_000_000          # 10,000 USDC in micro-units, as in hello
QUOTE_SCALE = 6
FEE_BPS = 10
SLIPPAGE_BPS = 5
SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]


def load_dataset(dataset_dir):
    with open(os.path.join(dataset_dir, "manifest.json")) as handle:
        manifest = json.load(handle)
    meta = {entry["symbol"]: entry for entry in manifest["symbols"]}
    bars = {}
    for symbol in SYMBOLS:
        path = os.path.join(dataset_dir, meta[symbol]["file"])
        with gzip.open(path, "rt") as handle:
            bars[symbol] = [json.loads(line) for line in handle]
    return meta, bars


def make_hello(meta, warmup_bars=0):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "capital": {"quote_units": str(CAPITAL), "quote_scale": QUOTE_SCALE},
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500},
        "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIPPAGE_BPS,
                 "min_notional_quote_units": "1000000"},
        "symbols": [{"symbol": s, "qty_scale": meta[s]["qty_scale"],
                     "price_scale": meta[s]["price_scale"]} for s in SYMBOLS],
        "warmup_bars": warmup_bars,
        "seed": "0",
    }


class Account:
    def __init__(self, meta):
        self.meta = meta
        self.cash = CAPITAL
        self.positions = {}       # symbol -> [qty, cost]
        self.trades = 0
        self.rejected = 0

    def value(self, symbol, qty, price):
        entry = self.meta[symbol]
        return qty * price * 10 ** QUOTE_SCALE // 10 ** (entry["qty_scale"] + entry["price_scale"])

    def equity(self, closes):
        total = self.cash
        for symbol, (qty, _cost) in self.positions.items():
            total += self.value(symbol, qty, closes[symbol])
        return total

    def snapshot(self, closes):
        return {
            "cash_quote_units": str(self.cash),
            "equity_quote_units": str(self.equity(closes)),
            "positions": [
                {"symbol": s, "qty": str(qty), "cost_quote_units": str(cost)}
                for s, (qty, cost) in sorted(self.positions.items()) if qty > 0
            ],
        }

    def impact(self, bar, amount):
        depth = [int(d) for d in bar["o_depth"]]
        return sum(amount / d for d in depth)  # amount and depth both micro-USDC

    def fill(self, order, decision_close, bar):
        symbol = order["symbol"]
        open_price = int(bar["o"])
        gap = open_price / decision_close - 1.0
        if order["side"] == "buy" and gap * 10000 > order["max_slippage_bps"]:
            self.rejected += 1
            return
        if order["side"] == "sell" and -gap * 10000 > order["max_slippage_bps"]:
            self.rejected += 1
            return
        entry = self.meta[symbol]
        scale = 10 ** (entry["qty_scale"] + entry["price_scale"] - QUOTE_SCALE)
        if order["side"] == "buy":
            amount = int(order["notional_quote_units"])
            if amount > self.cash or amount < 1_000_000:
                self.rejected += 1
                return
            invested = amount * (10000 - FEE_BPS) / 10000.0
            effective = open_price * (1 + SLIPPAGE_BPS / 10000.0) * (1 + self.impact(bar, invested))
            qty = int(invested * scale / effective)
            if qty <= 0:
                self.rejected += 1
                return
            self.cash -= amount
            held = self.positions.setdefault(symbol, [0, 0])
            held[0] += qty
            held[1] += amount
        else:
            held = self.positions.get(symbol)
            if not held or held[0] <= 0:
                self.rejected += 1
                return
            qty = min(int(order["qty"]), held[0])
            gross = self.value(symbol, qty, open_price)
            proceeds = gross / ((1 + SLIPPAGE_BPS / 10000.0) * (1 + self.impact(bar, gross)))
            proceeds = int(proceeds * (10000 - FEE_BPS) / 10000.0)
            held[1] = int(held[1] * (held[0] - qty) / held[0]) if qty < held[0] else 0
            held[0] -= qty
            if held[0] == 0:
                del self.positions[symbol]
            self.cash += proceeds
        self.trades += 1

    def flatten(self, closes):
        for symbol, (qty, _cost) in list(self.positions.items()):
            self.cash += self.value(symbol, qty, closes[symbol])
        self.positions.clear()


def run_window(meta, bars, start, end, decide, warmup_bars=0):
    """Replay bars[start:end]; decide(batch) -> orders. Returns a result dict."""
    account = Account(meta)
    pending = []                  # (order, decision close) filling next bar
    equity_curve = []
    for seq, index in enumerate(range(start, end)):
        closes = {s: int(bars[s][index]["c"]) for s in SYMBOLS}
        for order, decision_close in pending:
            account.fill(order, decision_close, bars[order["symbol"]][index])
        pending = []
        equity_curve.append(account.equity(closes))
        batch = {
            "type": "batch",
            "seq": seq,
            "t": bars[SYMBOLS[0]][index]["t"],
            "bars": [{"symbol": s, "o": bars[s][index]["o"], "h": bars[s][index]["h"],
                      "l": bars[s][index]["l"], "c": bars[s][index]["c"],
                      "o_depth": bars[s][index]["o_depth"],
                      "c_depth": bars[s][index]["c_depth"]} for s in SYMBOLS],
            "fills": [],
            "account": account.snapshot(closes),
        }
        if index == end - 1:
            break                 # last bar's orders are rejected after_end
        for order in decide(batch):
            pending.append((order, closes[order["symbol"]]))
    final_closes = {s: int(bars[s][end - 1]["c"]) for s in SYMBOLS}
    account.flatten(final_closes)
    peak = CAPITAL
    max_drawdown = 0.0
    for equity in equity_curve:
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, 1.0 - equity / peak)
    return {
        "net_pnl_usdc": (account.cash - CAPITAL) / 1e6,
        "return_pct": (account.cash / CAPITAL - 1.0) * 100,
        "max_drawdown_pct": max_drawdown * 100,
        "trades": account.trades,
        "rejected": account.rejected,
    }


def strategy_decider(meta, warmup_bars=0):
    strategy = strategy_module.Strategy(make_hello(meta, warmup_bars))
    return strategy.on_batch


def buy_and_hold_decider(warmup_bars=0):
    decided = {"done": False}

    def decide(batch):
        if decided["done"] or batch["seq"] < warmup_bars:
            return []
        decided["done"] = True
        slice_amount = min(CAPITAL // len(SYMBOLS), CAPITAL * 2500 // 10000)
        return [{"side": "buy", "symbol": s,
                 "notional_quote_units": str(slice_amount),
                 "max_slippage_bps": 10000} for s in SYMBOLS]

    return decide


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    warmup = 0
    if "--warmup" in argv:
        warmup = int(argv[argv.index("--warmup") + 1])
    meta, bars = load_dataset(argv[1])
    total = len(bars[SYMBOLS[0]])
    windows = [("full dev", 0, total), ("bars 0-72", 0, 72),
               ("bars 32-104", 32, 104), ("bars 64-136", 64, total)]
    print("warmup_bars=%d  capital=10000 USDC" % warmup)
    print("%-12s %-14s %10s %9s %9s %7s %9s" %
          ("window", "bot", "net PnL $", "return %", "maxDD %", "trades", "rejected"))
    for label, start, end in windows:
        if end > total:
            continue
        for name, decider in (("strategy", strategy_decider(meta, warmup)),
                              ("buy-and-hold", buy_and_hold_decider(warmup))):
            result = run_window(meta, bars, start, end, decider, warmup)
            print("%-12s %-14s %10.2f %9.3f %9.3f %7d %9d" % (
                label, name, result["net_pnl_usdc"], result["return_pct"],
                result["max_drawdown_pct"], result["trades"], result["rejected"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
