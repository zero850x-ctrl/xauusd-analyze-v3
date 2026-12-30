"""Adversarial timing, calibration and single-slot checks for the R15 study."""
import copy
import json
import sys
import unittest
from unittest.mock import patch

import numpy as np

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import replay_range_high as study
from test_range_entries import K, days, market
from test_signal_sources import HybridCase
from test_tp1_selection import ARM, LOSS, WIN, tape
from test_tp1_study import FLAT, RETURN, TOUCH, candles, play
from xauusd_accounting import EntryControls


class IsolationTests(HybridCase):
    def test_only_change_the_frozen_cell_not_training_or_unknowns(self):
        def gates(state, *accepted):
            return study.admissions(dict(veto="", state=state, accepted=accepted))

        self.assertEqual(gates("range.high", "full", "roll36"), ["full"])
        self.assertEqual(gates("range.high", "state"), ["adjust", "state"])
        self.assertEqual(gates("range.high", "full", "state"), ["full", "adjust", "state"])
        for state in (None, "range.low", "trend.high", "trend.low"):
            self.assertEqual(gates(state, "full"), ["full", "adjust", "skip"])
            self.assertEqual(gates(state, "state"), ["state"])
        self.assertEqual(study.admissions({"veto": "one_step"}), [])

    def test_forecast_bias_is_probability_plus_two_conditional_errors(self):
        def model(p, hit, miss):
            return dict(p=p, hit_usd=hit, miss_usd=miss, train_n=30, adapted=False,
                        stress_usd=p*hit+(1-p)*miss-.6)

        d = dict(ev=dict(stop_usd=20.6, extra_cost_usd=.6),
                 models=dict(full=model(.6, 51.4, -18.6), state=model(.5, 55.4, -20.6)))
        group = [(d, play([row], "two_early")) for row in (WIN, LOSS)]
        g = study._calibration(group)
        self.assertAlmostEqual(g["realized_usd"], 16.8)
        self.assertAlmostEqual(g["realized_planned_r"], 16.8/20.6)
        full, state = g["models"]["full"], g["models"]["state"]
        self.assertAlmostEqual(full["bias_usd"], 6.)
        self.assertAlmostEqual(full["bias_parts_usd"]["probability"], 7.)
        self.assertAlmostEqual(full["bias_parts_usd"]["on_hit"], -2.)
        self.assertAlmostEqual(full["bias_parts_usd"]["on_miss"], 1.)
        self.assertAlmostEqual(state["bias_usd"], 0.)
        self.assertAlmostEqual(g["component_mse"]["probability"], (39**2+37**2)/2/20.6**2)
        self.assertIsNone(state["bias_ci95"]["p"])
        self.assertIsNone(g["paired"]["state-full"]["brier"]["ci95"])

    def test_closes_after_stop_or_on_tp_bar_cannot_warn_and_no_trail_is_post_run_only(self):
        back = (3600, 3601, 3595, 3598)
        touch_back = (3600, 3617, 3595, 3598)
        for sell in (False, True):
            def diagnostic(path):
                bars = candles([FLAT]*30+path, sell)
                pair = tape(bars, [30], sell)[30]
                rows = bars[["High", "Low", "Close", "Open"]].to_numpy()
                f = study.tp.simulate(copy.copy(pair[0]), rows, bars.index, "two_early", .01)
                return study._path(pair, f, rows)

            self.assertEqual(diagnostic([back, LOSS])["back_close_bar"], 1)
            self.assertIsNone(diagnostic([LOSS, WIN])["back_close_bar"])
            self.assertIsNone(diagnostic([touch_back, RETURN])["back_close_bar"])
            self.assertIsNone(diagnostic([FLAT]*6+[back, LOSS])["back_close_bar"])
            stopped = diagnostic([ARM, RETURN, WIN])
            self.assertEqual((stopped["first_bar"], stopped["original_tp1"]), (None, True))
            self.assertIsNone(diagnostic([ARM, RETURN])["original_tp1"])

    def test_quarter_draws_weight_labels_but_keep_quiet_book_quarters(self):
        q, columns = [6, 6, 7, 9, 10], {"x": [1., 1., 2., 4., 8.]}
        with patch.object(study.np.random, "default_rng") as rng:
            rng.return_value.integers.return_value = np.array([[0, 1, 2, 3, 4], [0, 3, 2, 2, 2], [2]*5])
            per_label = study._intervals(q, columns)
            total = study._intervals(q, columns, span=(6, 10))
            rng.return_value.integers.assert_called_with(5, size=(10000, 5))
        np.testing.assert_allclose(per_label["x"], np.quantile([16/5, 6/3], [.025, .975]))
        np.testing.assert_allclose(total["x"], np.quantile([16, 6, 0], [.025, .975]))
        self.assertIsNone(study._intervals([6]*5, columns, span=(6, 20))["x"])


class ReplayTests(HybridCase):
    def compare(self, path, starts, *, cap=None):
        # Last 15 mature observations are misses in range.high. The pooled
        # forecast admits the first order; state adjustment rejects it.
        bars = candles([FLAT]*30 + [WIN]*15 + [LOSS]*15 + [FLAT]*99 + path)
        gross = tape(bars, [*range(30, 60), 158, *range(159, len(bars))])
        gross[159][0].tp1_price, gross[159][0].tp2_price = 3610.6, 3619

        def regime(_, i, efficiency):
            return "range.high" if 45 <= i < 60 or i in (158, 159) else "trend.high"

        with patch.object(study.selection, "features", return_value=(0.,)*5), \
                patch.object(study.adaptive, "market_state", regime):
            data = study.compare(bars, starts, gross, EntryControls(risk_usd=cap))
        self.assertFalse(any(t.closed for t, _ in gross.values()))
        json.dumps(data, allow_nan=False)
        return data

    def test_releasing_a_slot_changes_a_non_target_fill_even_across_folds(self):
        d = self.compare([LOSS, WIN], [158, 160])
        a, b, c = d["opportunities"]
        self.assertEqual((a["train_n"], b["train_n"], b["latest_train_idx"]), (29, 30, 59))
        self.assertEqual((b["filled_by"], c["filled_by"]), (["full"], ["adjust", "skip", "state"]))
        v = d["validation"]
        self.assertEqual((v["focus_cold"], v["focus"]["n"], v["r14_stale_subset"]["n"]), (1, 1, 0))
        self.assertEqual(v["gates"]["full_only"]["n"], 1)
        self.assertEqual(v["paths"]["miss_exits"], {"Stop loss": 1})
        self.assertEqual(d["strategies"]["full"]["portfolio_vetoes"], {"cooldown": 1})
        for k in ("adjust", "skip"):
            diff = d["comparisons"][k+"-full"]
            self.assertEqual((diff["removed"], diff["added"], diff["largest_avoided_idx"]), (1, 1, 159))
            self.assertAlmostEqual(diff["delta_focus_usd"], 21.2)
            self.assertAlmostEqual(diff["delta_other_usd"], 54.8)
            self.assertAlmostEqual(diff["delta_usd"], 76.)
            self.assertAlmostEqual(diff["delta_without_largest_avoided_usd"], 54.8)
            self.assertIsNone(diff["ci95"]["usd"])
        for name, book in d["strategies"].items():
            self.assertEqual(book["n"], sum(f["strategies"][name]["n"] for f in d["folds"]))
        late = self.compare([LOSS, WIN], [160])
        self.assertEqual(late["strategies"]["full"]["n"], 0)
        self.assertAlmostEqual(late["comparisons"]["skip-full"]["delta_usd"], 54.8)
        self.assertIsNone(late["comparisons"]["skip-full"]["largest_avoided_idx"])

    def test_pending_trade_stays_out_of_scores_and_does_not_change_forecasts(self):
        d = self.compare([TOUCH], [159])
        a, = d["opportunities"]
        b, = self.compare([LOSS], [159])["opportunities"]
        self.assertTrue(a["observed_tp1"])
        self.assertIsNone(a["shadow_pnl"])
        self.assertNotIn("path", a)
        self.assertEqual((a["models"], a["range_gates"]), (b["models"], b["range_gates"]))
        self.assertEqual((d["validation"]["focus_pending"], d["validation"]["focus"]["n"]), (1, 0))
        self.assertEqual(d["comparisons"], {})
        limited = self.compare([LOSS], [159], cap=20.)
        self.assertEqual(limited["size_vetoes"], {"one_step": 1})
        self.assertNotIn("state", limited["opportunities"][0])
        self.assertIsNone(limited["strategies"]["skip"]["stress_usd"])

    def test_shadow_preview_never_uses_forming_bar_or_bypasses_a_veto(self):
        cut = market(False).iloc[:K+2].copy()
        snap = study.study(cut, days(cut), None)
        self.assertTrue(snap["shadow_only"])
        self.assertEqual(snap["plan"]["range_gates"], [])
        cut.loc[cut.index[-1], ["High", "Low", "Close", "ATR"]] = [4000, 3100, 3100, 900]
        self.assertEqual(study.study(cut, days(cut), None), snap)
        limited = study.study(cut, days(cut), None, controls=EntryControls(risk_usd=20))
        self.assertEqual(limited["status"], "one_step")
        self.assertEqual(study.study(cut.iloc[:-1], days(cut), None)["status"], "no_signal")


if __name__ == "__main__":
    unittest.main()
