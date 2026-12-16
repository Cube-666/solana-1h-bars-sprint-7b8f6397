#!/usr/bin/env python3
"""Unit tests for main.py: protocol shape, warm-up, stops, determinism.

Run: python3 -m unittest test_strategy -v
"""

import io
import json
import unittest

import main

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
CAPITAL = 10_000_000_000


def hello(warmup_bars=0):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "capital": {"quote_units": str(CAPITAL), "quote_scale": 6},
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500},
        "fees": {"fee_bps": 10, "slippage_bps": 5,
                 "min_notional_quote_units": "1000000"},
        "symbols": [{"symbol": s, "qty_scale": 6, "price_scale": 6}
                    for s in SYMBOLS],
        "warmup_bars": warmup_bars,
        "seed": "0",
    }


def batch(seq, price=1_000_000, cash=CAPITAL, positions=None):
    positions = positions or []
    equity = cash + sum(p["qty"] * price // 10 ** 6 for p in positions)
    return {
        "type": "batch",
        "seq": seq,
        "t": seq * 3_600_000,
        "bars": [{"symbol": s, "o": str(price), "h": str(price),
                  "l": str(price), "c": str(price),
                  "o_depth": ["9000000000000"],
                  "c_depth": ["9000000000000"]} for s in SYMBOLS],
        "fills": [],
        "account": {
            "cash_quote_units": str(cash),
            "equity_quote_units": str(equity),
            "positions": [
                {"symbol": p["symbol"], "qty": str(p["qty"]),
                 "cost_quote_units": str(p["cost"])} for p in positions
            ],
        },
    }


class StrategyTests(unittest.TestCase):
    def test_first_bar_buys_diversified_slice(self):
        strategy = main.Strategy(hello())
        orders = strategy.on_batch(batch(0))
        self.assertEqual(len(orders), len(SYMBOLS))
        self.assertTrue(all(o["side"] == "buy" for o in orders))
        spent = sum(int(o["notional_quote_units"]) for o in orders)
        self.assertAlmostEqual(spent / CAPITAL, main.INITIAL_EXPOSURE, places=3)
        self.assertEqual(len({o["client_id"] for o in orders}), len(orders))

    def test_warmup_bars_never_trade(self):
        strategy = main.Strategy(hello(warmup_bars=24))
        for seq in range(24):
            self.assertEqual(strategy.on_batch(batch(seq)), [])

    def test_hard_stop_sells_in_full(self):
        strategy = main.Strategy(hello())
        strategy.on_batch(batch(0))
        # SOL bought for 1,000 USDC at price 1.0, now marked at 0.90 (-10%).
        position = [{"symbol": "SOL", "qty": 1_000_000_000, "cost": 1_000_000_000}]
        orders = strategy.on_batch(
            batch(1, price=900_000, cash=CAPITAL - 1_000_000_000, positions=position))
        sells = [o for o in orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["symbol"], "SOL")
        self.assertEqual(int(sells[0]["qty"]), 1_000_000_000)

    def test_flat_market_stays_mostly_cash_after_start(self):
        strategy = main.Strategy(hello())
        strategy.on_batch(batch(0))
        orders = []
        for seq in range(1, 25):
            orders.extend(strategy.on_batch(batch(seq)))
        buys = [o for o in orders if o["side"] == "buy"]
        self.assertEqual(buys, [])  # no momentum, no new entries

    def test_protocol_round_trip_is_deterministic(self):
        lines = [json.dumps(hello())]
        for seq in range(30):
            price = 1_000_000 + seq * 4_000
            lines.append(json.dumps(batch(seq, price=price)))
        lines.append(json.dumps({"type": "done", "seq": 30,
                                 "account": batch(30)["account"]}))
        outputs = []
        for _ in range(2):
            sink = io.StringIO()
            main.run(io.StringIO("\n".join(lines) + "\n"), sink)
            outputs.append(sink.getvalue())
        self.assertEqual(outputs[0], outputs[1])
        replies = [json.loads(line) for line in outputs[0].splitlines()]
        self.assertEqual([r["seq"] for r in replies], list(range(30)))
        self.assertTrue(all(r["type"] == "reply" for r in replies))


if __name__ == "__main__":
    unittest.main()
