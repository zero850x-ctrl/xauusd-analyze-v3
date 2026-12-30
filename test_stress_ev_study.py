"""Check the frozen stress gate against real two-leg fills, not a filtered ledger."""
import json
import sys
import unittest
from unittest.mock import patch

import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import replay_selection as selection
import stress_ev_study as audit
from test_signal_sources import HybridCase
from test_tp1_selection import LOSS, WIN, tape
from test_tp1_study import FLAT, TOUCH, candles
from xauusd_accounting import EntryControls


def sample(*, sell=False, contested=False, empty_quarter=True):
    # 30 mature shadow outcomes. At 159 and 172 EV is positive before the
    # surcharge only. Skipping the loss at 159 frees up the open at 160.
    path = [FLAT]*30 + [WIN, LOSS]*15 + [FLAT]*99 + [LOSS, WIN] + [FLAT]*17 + [TOUCH]
    path[166], path[172] = LOSS, WIN
    if contested:
        path[160:162] = [FLAT, (3614, 3618, 3588, 3611)]
    bars = candles(path, sell)
    if empty_quarter:
        july = pd.date_range("2025-07-01", periods=len(path)-163, freq="30min", tz="UTC")
        bars.index = bars.index[:163].append(july)
    gross = tape(bars, [*range(30, 60), 159, 160, 166, 172, 178], sell)
    gross[166][0].position_size = .03
    original = selection.forecast
    probabilities = iter((.273, .5, .5, .273, .5))

    def fixed(vector, past, labels):
        if len(labels) < 30:
            return original(vector, past, labels)
        return dict(train_n=len(labels), prior=.5, geometry=.25, signal=next(probabilities),
                    gates=["all", "ready"])

    with patch.object(selection, "forecast", fixed):
        return selection.compare(bars, [159, 166], gross, EntryControls(), net_ev=True)


class StressStudyTests(HybridCase):
    def test_dollar_and_r_cost_limits_use_actual_ounces_and_fill_risk(self):
        for sell in (False, True):
            report = sample(sell=sell)
            out = audit.analyze(report)
            self.assertEqual((out["n"], out["pending"], out["cost_per_oz"]), (2, 1, .6))
            d = out["diagnostics"]
            # .02 lot TP2 +55.40, .03 lot stop -30.90, extra fee .60 + .90.
            self.assertAlmostEqual(d["stress_usd"], 23.)
            self.assertAlmostEqual(d["stress_r"], 16.8/10.15)
            self.assertAlmostEqual(d["mean_predicted_usd"], 18.)
            self.assertAlmostEqual(d["mean_realized_usd"], 11.5)
            self.assertAlmostEqual(d["break_even_cost_usd_per_oz"], 5.2)
            self.assertAlmostEqual(d["break_even_cost_r_per_oz"], 9.)
            self.assertAlmostEqual(d["headroom_per_oz"], 4.6)
            self.assertAlmostEqual(d["without_best_trade_usd"], -31.8)
            self.assertAlmostEqual(d["without_best_quarter_usd"], -31.8)
            self.assertEqual(d["best_quarter"], "2025-Q1")
            self.assertEqual(d["best_entry"], report["opportunities"][1]["entry_date"])
            self.assertEqual(out["candidates"]["pending"], 1)  # TP1 banked but still open
            self.assertEqual(out["candidates"]["marginal"]["n"], 2)
            self.assertAlmostEqual(out["candidates"]["marginal"]["realized_usd"], 16.8)
            json.dumps(out, allow_nan=False)

    def test_pair_calendar_quarters_including_idle_ones_and_new_exposure(self):
        report = sample()
        out = audit.analyze(report)
        self.assertEqual(out, audit.analyze(report))
        self.assertEqual([q["n"] for q in out["quarters"]], [1, 0, 1])
        self.assertEqual(out["quarters"][1]["quarter"], "2025-Q2")
        d = out["diagnostics"]
        self.assertEqual((d["active_quarters"], d["positive_quarters"]), (2, 1))
        diff = out["comparisons"]["signal_ev.early"]
        self.assertEqual((diff["matched"], diff["added"], diff["removed"]), (1, 1, 2))
        self.assertAlmostEqual(diff["avoided_usd"], 21.2)
        self.assertAlmostEqual(diff["foregone_usd"], 54.8)
        self.assertAlmostEqual(diff["added_usd"], 54.8)
        self.assertAlmostEqual(diff["delta_usd"], 21.2)
        # Quarter deltas are +76, 0, -54.8. All three draws can pick either extreme.
        lo, hi = diff["delta_usd_95"]
        self.assertAlmostEqual(lo, -54.8*3)
        self.assertAlmostEqual(hi, 76*3)
        one = audit.analyze(sample(empty_quarter=False))
        self.assertIsNone(one["diagnostics"]["stress_usd_95"])
        self.assertIsNone(one["comparisons"]["signal_ev.early"]["delta_usd_95"])

    def test_stop_first_reprices_only_the_contested_trade(self):
        d = audit.analyze(sample(contested=True))["diagnostics"]
        self.assertAlmostEqual(d["stress_usd"], 4.8-31.8)
        self.assertAlmostEqual(d["stop_first_usd"], -21.2-31.8)
        self.assertLess(d["headroom_per_oz"], 0)

    def test_cold_start_is_not_a_zero_return_and_incomplete_exports_fail(self):
        bars = candles([FLAT]*30 + [LOSS])
        cold = selection.compare(bars, [30], tape(bars, [30]), EntryControls(), net_ev=True)
        out = audit.analyze(cold)
        self.assertEqual(out["n"], 0)
        self.assertIsNone(out["diagnostics"])
        self.assertIsNone(out["candidates"]["buffered"]["predicted_usd"])
        del cold["opportunities"]
        with self.assertRaises(ValueError):
            audit.analyze(cold)
        report = sample()
        book = report["strategies"][audit.TARGET]
        book["stress_usd"] -= .6
        with self.assertRaises(ValueError):
            audit.analyze(report)
        book["trades"].append(book["trades"][0])
        with self.assertRaises(ValueError):
            audit.analyze(report)


if __name__ == "__main__":
    unittest.main()
