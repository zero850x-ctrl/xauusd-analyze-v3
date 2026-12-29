"""M30 signal-source controls: completed inputs, real eligibility gates, independent books."""
import json
import os
import sys
import unittest
from contextlib import ExitStack
from unittest.mock import patch

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import analyze_v3 as av
import backtest as bt
import replay_entries as replay
import xauusd_entry as entry
from test_range_entries import K, PRICES, days, market
from xauusd_accounting import EntryControls


def sample(name, sell=False):
    """One recovery, followed by an open, two targets and a next-bar trailing stop."""
    bars = market().iloc[:K+5].copy()
    idx = bars.index
    bars[PRICES] = [3590., 3592., 3588., 3590.]
    if name == "sweep_reclaim":
        bars.loc[idx[K-1], PRICES] = [3585, 3588, 3582, 3584]
        bars.loc[idx[K], PRICES] = [3583, 3594, 3578, 3593]
    else:
        bars.loc[idx[K-20:K-1], PRICES] = [3596, 3598, 3594, 3596]
        bars.loc[idx[K-1], PRICES] = [3595, 3597, 3592, 3594]
        bars.loc[idx[K], PRICES] = [3594, 3602.5, 3593.5, 3602]
    bars.loc[idx[K-14], ["High", "Low"]] = [3640, 3580]
    c = bars.Close.iat[K]
    bars.loc[idx[K+1:], PRICES] = [
        [c-.125, c+1, c-1, c], [c, c+61, c-.5, c+60],
        [c+60, c+61, c+40, c+43], [c+43, c+44, c+42, c+43],
    ]
    if sell:
        bars[PRICES] = 7200 - bars[["Open", "Low", "High", "Close"]].to_numpy()
    return bars


def latest(bars):
    return list(entry.reclaims(bars.iloc[:K+2], latest=True))


class DetectorTests(unittest.TestCase):
    def test_prior_range_or_average_frozen_before_signal_both_sides(self):
        for model, trigger in zip(entry.RECLAIMS, (3580., 3595.9)):
            for sell in (False, True):
                bars = sample(model, sell)
                self.assertFalse(list(entry.reclaims(bars.iloc[:K+1])))
                bars.loc[bars.index[K], "ATR"] = 40.
                event, = latest(bars)
                self.assertEqual((event.index, event.source, event.atr), (K, model, 40.))
                self.assertEqual(event.order, "SELL" if sell else "BUY")
                self.assertEqual(event.level, 7200-trigger if sell else trigger)
                self.assertEqual((event.lower, event.upper), (3560, 3620) if sell else (3580, 3640))
                self.assertFalse(list(entry.reclaims(bars, latest=True)))
                gap = bars.iloc[:K+2].drop(bars.index[K-1])
                self.assertFalse(list(entry.reclaims(gap, latest=True)))

    def test_sweep_must_cross_one_boundary_from_inside_and_reverse(self):
        for changes in ({"Low": 3579}, {"High": 3641}, {"Open": 3579},
                        {"Close": 3580}, {"Close": 3582}, {"Close": 3579}):
            bars = sample("sweep_reclaim")
            for k, value in changes.items():
                bars.loc[bars.index[K], k] = value
            self.assertFalse(latest(bars), changes)
        bars = sample("sweep_reclaim")
        bars.loc[bars.index[K+2], PRICES] = [3583, 3595, 3576, 3594]
        self.assertEqual([ev.index for ev in entry.reclaims(bars)], [K])

    def test_ma_recovery_needs_prior_pullback_trend_and_no_new_extreme(self):
        for offset, col, value in ((-1, "Close", 3596), (0, "Close", 3596.9),
                                   (0, "Open", 3596), (0, "High", 3641)):
            bars = sample("ma_reclaim")
            bars.loc[bars.index[K+offset], col] = value
            self.assertNotIn("ma_reclaim", [s.source for s in latest(bars)])
        bars = sample("ma_reclaim")
        bars.loc[bars.index[K-50:K-20], PRICES] = [3600, 3601, 3599, 3600]
        self.assertFalse(latest(bars))


class HybridCase(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, BT_DAILY_MODE="partial", LIMIT_MODE_PUSH="0"))
        settings = dict(MOMENTUM_HOLD_EXIT=True, HYBRID_EXIT=True, TRAIL_STOP_ATR=1.5,
                        TRAIL_PROFIT_ATR=2, BROKER_UTC_OFFSET_HOURS=-3)
        stack.enter_context(patch.multiple(av, **settings, SPIKE_ATR_MULT=3, BASIS_CRON_BLOCKED=False))
        stack.enter_context(patch.multiple(bt, **settings, BT_MAX_CONCURRENT=1, BT_PAPER_INPUTS=True,
                                          BT_REQUIRE_TREND=False, BT_DELAY_TRAIL=False))


class SourceStudyTests(HybridCase):
    def preview(self, bars, controls=EntryControls()):
        cut = bars.iloc[:K+2]
        out = replay.observe_sources(cut, days(cut), K+1, preview=True, controls=controls)
        self.assertEqual(set(out), {"as_of_open", "shadow_only", "exit_model", "signals"})
        self.assertTrue(out["shadow_only"])
        return out["signals"]

    def study(self, bars, controls=EntryControls()):
        out = replay.study(bars, days(bars), bars.index[K].date(), 1, sources=True, controls=controls)
        json.dumps(out, allow_nan=False)
        self.assertEqual(tuple(out["strategies"]), entry.SOURCES)
        self.assertNotIn("retest_watches_by_first_open", out)
        for name, s in out["strategies"].items():
            self.assertEqual(s["signals"], s["eligible"] + sum(s["signal_vetoes"].values()))
            self.assertEqual(s["eligible"], s["fills"] + sum(s["portfolio_vetoes"].values()))
            self.assertEqual(s["fills"], s["n"] + s["marks_excluded"])
            self.assertEqual(out["folds"][0]["test"][name]["n"], s["n"])
        return out["strategies"]

    def test_breakout_control_is_next_open_market_only_and_rejects_invalid_inputs(self):
        for sell in (False, True):
            bars = market(sell)
            fresh = self.study(bars)["fresh"]
            old = replay.study(bars, days(bars), bars.index[K].date(), 1)["strategies"]["fresh"]
            t, = fresh["trades"]
            for field in ("entry", "stop", "tp1", "tp2", "bars_held", "rr", "exit_date"):
                self.assertEqual(t[field], old["trades"][0][field])
            self.assertEqual(t["quoted_entry"], bars.Open.iat[K+1])
            self.assertEqual(t["tp1_method"], "signal 1R")
            self.assertEqual(t["wait_bars"], 0)
        with self.assertRaises(ValueError):
            replay.study(bars, days(bars), bars.index[K].date(), 1, legacy={}, sources=True)
        with patch.object(av, "SPIKE_ATR_MULT", 5), self.assertRaises(ValueError):
            self.preview(bars)
        bars.loc[bars.index[K+1], "ATR"] = float("nan")
        self.assertEqual(self.preview(bars)["fresh"]["status"], "eligible_before_exposure")
        with self.assertRaisesRegex(ValueError, "ATR"):
            self.study(bars)

    def test_real_gates_frozen_targets_both_directions_and_unchanged_hybrid(self):
        for model, bracket in zip(entry.RECLAIMS, ((3570, 3616, 3653), (3572, 3632, 3662))):
            for sell in (False, True):
                bars = sample(model, sell)
                snapshot = self.preview(bars)[model]
                self.assertEqual(snapshot["status"], "eligible_before_exposure")
                s = self.study(bars)[model]
                t, = s["trades"]
                self.assertEqual(t["entry_mode"], model)
                self.assertEqual((t["signal_date"], t["entry_date"], t["exit_date"]),
                                 tuple(str(bars.index[K+i]) for i in (0, 1, 3)))
                self.assertEqual((t["stop"], t["tp1"], t["tp2"]),
                                 tuple(7200-v for v in bracket) if sell else bracket)
                self.assertEqual(snapshot["quote"], t["quoted_entry"])
                self.assertAlmostEqual(t["entry"], bars.Open.iat[K+1] + (-.15 if sell else .15))
                self.assertGreater(t["rr_tp1"], 1.)
                self.assertLess(t["rr_tp1_net"], 1.)
                self.assertEqual((s["tp1_hits"], s["tp2_hits"], t["exit_reason"]), (1, 1, "Trailing stop"))
                self.assertAlmostEqual(s["before_cost_r"] - s["slippage_r"], s["net_r"], delta=.00011)
                self.assertAlmostEqual(s["net_r"] - s["slippage_r"], s["stress_r"], delta=.00011)

    def test_changes_after_the_open_cannot_authorize_the_signal_but_can_stop_it(self):
        for name in entry.RECLAIMS:
            bars = sample(name)
            snap = self.preview(bars)
            bars.loc[bars.index[K+1:], ["Low", "High", "Close", "Volume", "ATR"]] = [1, 3604, 5, 0, 999]
            bars.loc[bars.index[K+2:], "Open"] = 5
            self.assertEqual(self.preview(bars), snap)
            t, = self.study(bars)[name]["trades"]
            self.assertEqual((t["exit_reason"], t["bars_held"], t["atr"]), ("Stop loss", 1, 10.))
            self.assertEqual(t["entry_date"], t["exit_date"])
            self.assertLess(t["rr"], -1.)

    def test_open_is_not_backfilled_and_the_next_quote_cannot_repair_an_invalid_signal(self):
        for model, trigger in zip(entry.RECLAIMS, (3580., 3595.9)):
            bars = sample(model)
            bars.loc[bars.index[K+1], "Open"] = trigger
            self.assertEqual(self.preview(bars)[model], "outside_entry_zone")
            bars.loc[bars.index[K+1], "Open"] = bars.Close.iat[K] + .001
            self.assertEqual(self.preview(bars)[model], "poor_rr")
            bars.loc[bars.index[K+1], "Open"] = bars.Close.iat[K]
            self.assertEqual(self.preview(bars)[model]["status"], "eligible_before_exposure")
            self.assertEqual(self.preview(bars.drop(bars.index[K+1]))[model], "gap")
        bars = sample("sweep_reclaim")
        bars.loc[bars.index[K], "Low"] = 3569
        self.assertEqual(self.preview(bars)["sweep_reclaim"], "stop_inside_signal")
        bars = sample("sweep_reclaim")
        bars.loc[bars.index[K-14], "High"] = 3610
        bars.loc[bars.index[K+1], PRICES] = [3588, 3593, 3587, 3593]
        self.assertEqual(self.preview(bars)["sweep_reclaim"], "signal_rr")

    def test_time_spike_budget_and_policy_cannot_be_bypassed(self):
        for name in entry.RECLAIMS:
            bars = sample(name)
            self.assertEqual(self.preview(bars.shift(freq="-4h"))[name], "danger_hour")
            self.assertEqual(self.preview(sample(name, True), EntryControls("strict_sell"))[name], "strict_sell")
            cap = EntryControls(risk_usd=20.)
            self.assertEqual(self.preview(bars, cap)[name], "below minimum lot")
            result = self.study(bars, cap)[name]
            self.assertEqual(result["portfolio_vetoes"], {"below minimum lot": 1})
            self.assertIsNone(result["stress_r"])
            self.assertEqual(result["forward_atr"]["raw"]["1"]["n"], 1)
            self.assertIsNone(result["forward_atr"]["filled"]["1"]["net"])
        # +31 in four bars, still inside the prior range with the SMA20 rising.
        bars = sample("ma_reclaim")
        bars.loc[bars.index[K-14], "Low"] = 3570
        bars.loc[bars.index[K-4], PRICES] = [3571, 3572, 3570.5, 3571]
        self.assertEqual(self.preview(bars)["ma_reclaim"], "post_spike")

    def test_forward_labels_begin_on_fill_bar_ignore_exit_and_do_not_cross_gaps(self):
        bars = sample("sweep_reclaim")
        a = self.study(bars.iloc[:K+2])["sweep_reclaim"]
        self.assertEqual((a["n"], a["marks_excluded"], a["trades"]), (0, 1, []))
        one = {"n": 1, "gross": .0125, "net": -.0175}
        for kind in ("raw", "filled"):
            self.assertEqual(a["forward_atr"][kind]["1"], one)
            self.assertIsNone(a["forward_atr"][kind]["3"]["net"])
        b = self.study(bars)["sweep_reclaim"]["forward_atr"]["filled"]
        self.assertEqual(b["1"], one)
        self.assertAlmostEqual(b["3"]["net"], (43+.125-.30)/10)
        gap = self.study(bars.drop(bars.index[K+2]))["sweep_reclaim"]
        self.assertEqual(gap["forward_atr"]["raw"]["3"]["n"], 0)
        with patch.object(bt, "HYBRID_EXIT", False), self.assertRaises(ValueError):
            self.preview(bars)


if __name__ == "__main__":
    unittest.main()
