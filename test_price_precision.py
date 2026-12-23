#!/usr/bin/env python3
"""Mill-grid setup prices: producer, gates, backtest and legacy JSON."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze_v3 as av
import backtest as bt
import paper_trade as pt
from xauusd_accounting import SetupPrices, price_contract_ok, price_text, quote_price

NOW = __import__("pandas").Timestamp("2026-01-15 12:00:00+00:00")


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


if __name__ == "__main__":
    unittest.main()