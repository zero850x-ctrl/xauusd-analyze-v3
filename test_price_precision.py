#!/usr/bin/env python3
"""Mill-grid setup prices: producer, gates, backtest and legacy JSON."""
import os
import sys
import unittest
from datetime import timedelta
from unittest.mock import patch

import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze_v3 as av
import backtest as bt
import paper_trade as pt
import xauusd_report as report
from test_execution_controls import BULL, NOW, Sandbox, bar, quote, setup
from xauusd_accounting import SetupPrices, price_contract_ok, price_text, quote_price


class PricePrecisionTests(unittest.TestCase):
    def test_roundtrip_and_gate(self):
        p = SetupPrices.at("BUY", 3604.996, 3594.125, 3615.996, 3630.125)
        self.assertEqual(p.entry, 3604.996)
        self.assertTrue(p.eligible and p.rr1 >= 1)
        fields = p.fields()
        setup = {"direction": "🟢 BUY", **fields}
        self.assertTrue(price_contract_ok(setup))
        setup["rr_tp1"] = 0.999
        self.assertFalse(price_contract_ok(setup))

    def test_limit_touch_is_exact(self):
        self.assertTrue(av._limit_level_touched(False, 3600.001, 3600.001))
        self.assertFalse(av._limit_level_touched(False, 3600.001, 3600.002))
        self.assertTrue(av._limit_level_touched(True, 3600.0, 3600.001))

    def test_legacy_string_only_still_parses(self):
        s = {
            "direction": "🟢 BUY",
            "entry_trigger": "已突破 $3600",
            "cron_push_eligible": True,
            "push_suppressed": False,
            "entry_mode": "breakout",
            "entry_price": 3600,
            "stop_loss": "$3590",
            "tp1": "$3610 (1:1 RR, 止賺 1/3)",
            "tp2": "$3630 (2:1 RR, 止賺 1/3)",
            "recommended_volume": 0.01,
            "kline_confirmed": True,
            "quality": "OK",
            "counter_trend_severity": "ALIGNED",
            "time_quality": "normal",
            "post_spike_blocked": False,
            "priority": 1,
        }
        self.assertTrue(price_contract_ok(s))
        t, = bt.setups_to_trades([s], 3600, 10, 0, NOW, {"trend": "BULLISH"}, {"trend": "BULLISH"})
        self.assertEqual(t.quoted_entry, 3600)
        self.assertAlmostEqual(t.entry_price, 3600.15, places=3)

    def test_malformed_partial_numeric_rejected(self):
        bad = {"direction": "🟢 BUY", "price_decimals": 3, "entry_price": 3600,
               "stop_price": 3590, "tp1_price": "bad"}
        self.assertFalse(price_contract_ok(bad))

    def test_price_text_whole_and_cents(self):
        self.assertEqual(price_text(4048), "4048")
        self.assertEqual(pt._format_entry(3400.1), "3400.10")
        self.assertEqual(quote_price(3604.996), 3604.996)


class ExecutionTests(Sandbox):
    def test_stale_eligibility_cannot_bypass_tp1_even_when_metadata_agrees(self):
        for side, sign in (("BUY", 1), ("SELL", -1)):
            p = SetupPrices.at(side, 3600, 3600-sign*10, 3600+sign*9.999, 3600+sign*100)
            self.assertTrue(p.structural)
            self.assertFalse(p.eligible)
            s = setup(direction=side, **p.fields())
            self.assertFalse(av.cron_push_eligible(s))
            self.assertFalse(av.push_eligible(s))
            self.assertFalse(pt.seed_trades(quote(s)))
            self.assertFalse(bt.setups_to_trades([s], 3600, 10, 0, NOW, BULL, BULL))
            self.assertFalse(report.build_format_a(quote(s), [s]))
            with patch.object(pt, "_fetch_m30", return_value=(pd.DataFrame([bar(NOW)]), "tv")), \
                    patch.object(pt, "_simulate_staged_exit") as simulate:
                pt.run_backtest(quote(s))
                simulate.assert_not_called()
        p = SetupPrices.at("BUY", 3600, 3590, 3610, 3620)
        for bad in ({"tp1_price": None}, {"stop_price": float("nan")}, {"entry_price": True},
                    {"direction": "SELL"}, {"direction": "BUY SELL"}, {"tp1_price": 3610.0001},
                    {"tp2_price": 3609}, {"rr_tp1": True}, {"rr_tp2": 200}):
            self.assertFalse(price_contract_ok({**setup(**p.fields()), **bad}), bad)
        for direction in (None, 123, "", "BUY SELL"):
            broken = setup(direction=direction, **p.fields())
            if direction is None:
                del broken["direction"]
            self.assertFalse(pt.seed_trades(quote(broken)))
            self.assertFalse(bt.setups_to_trades([broken], 3600, 10, 0, NOW, BULL, BULL))

    def test_numeric_contract_wins_over_stale_labels_in_all_three_consumers(self):
        for side, sign, fill in (("BUY", 1, 3600.277), ("SELL", -1, 3599.977)):
            p = SetupPrices.at(side, 3600.127, 3600.127-sign*10.136,
                               3600.127+sign*10.136, 3600.127+sign*21.985)
            s = setup(direction=side, **p.fields(), tp2_active=True, stop_loss="$3580", tp1="$3615 (stale)")
            del s["tp2"]
            data = quote(s, price=p.entry)
            body = report.build_format_a(data, [s])
            for px in (p.entry, p.stop, p.tp1, p.tp2):
                self.assertIn(f"${px}", body)
            self.assertNotIn("3580", body)
            self.assertTrue(av.cron_push_eligible(s))
            t, = bt.setups_to_trades([s], p.entry, 10, 0, NOW, BULL, BULL)
            self.assertEqual((t.entry_price, t.stop_price, t.tp1_price, t.tp2_price),
                             (fill, p.stop, p.tp1, p.tp2))
            with patch.object(pt, "LOG_PATH", os.path.join(self.tmp, f"{side}.json")), \
                    patch.object(pt, "_fetch_m30", return_value=(pd.DataFrame([bar(NOW)]), "tv")), \
                    patch.object(pt, "_simulate_staged_exit", wraps=pt._simulate_staged_exit) as sim:
                pt.run_backtest(data)
                self.assertEqual(sim.call_args.args[1:5], (fill, p.stop, p.tp1, p.tp2))
                self.assertTrue(pt.seed_trades(data))
                row, = pt.load_log()["trades"]
            self.assertEqual((row["entry"], row["stop_loss"], row["tp1"], row["tp2"]),
                             (p.entry, p.stop, p.tp1, p.tp2))
            self.assertEqual(row["rr_tp1"], 1.)

    def test_resume_keeps_mill_breakeven_and_exact_realized_thirds(self):
        for sign, side in ((1, "BUY"), (-1, "SELL")):
            entry = 3600+sign*.126
            args = (entry, entry-sign*10, entry+sign*10, entry+sign*20, side, 10)

            def row(n, a, b, c):
                lo, hi = sorted((3600+sign*a, 3600+sign*b))
                return bar(NOW+timedelta(minutes=n*30), 3600+sign*3, hi, lo, 3600+sign*c)

            bars = pd.DataFrame([row(1, -1, 11, 5), row(2, .278, 6, 4), row(3, .275, 5, 4)])
            first = pt._simulate_staged_exit(bars.iloc[:1], *args, exit_model="hybrid")
            self.assertEqual(first["trail_stop"], 3600+sign*.276)
            self.assertAlmostEqual(first["r_tp1"], 9.85/30, places=10)
            resumed = pt._simulate_staged_exit(bars.iloc[1:], *args, init_state=first)
            whole = pt._simulate_staged_exit(bars, *args, exit_model="hybrid")
            self.assertEqual((resumed["close_price"], resumed["bars_held"]), (entry, 3))
            for key in ("close_bar_time", "close_price", "pnl_r", "result", "bars_held"):
                self.assertEqual(resumed[key], whole[key])

    def test_tp1_ratchets_a_preexisting_trail_without_loosening_it(self):
        with patch.multiple(bt, HYBRID_EXIT=True, MOMENTUM_HOLD_EXIT=True):
            for old, expected in ((3598., 3600.15), (3601., 3601.)):
                t = bt.Trade(0, NOW, "BUY", "Flag", 3600., 3590., 3610., 3620.,
                             10., .02, True, "HIGH", "1:1")
                t.trail_stop, t.trail_active = old, True
                bt.simulate_trade_on_bar(t, 3611., 3602., 3605., 10., 3603.)
                result = pt._simulate_staged_exit(
                    pd.DataFrame([bar(NOW, 3603., 3611., 3602., 3605.)]),
                    3600., 3590., 3610., 3620., "BUY", 10., exit_model="hybrid",
                    init_state={"trail_active": True, "trail_stop": old})
                self.assertEqual((t.trail_stop, result["trail_stop"]), (expected, expected))


if __name__ == "__main__":
    unittest.main()