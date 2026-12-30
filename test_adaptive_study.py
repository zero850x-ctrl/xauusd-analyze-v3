"""Round 14: isolate history age and state from fills, fees and look-ahead."""
import json
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import replay_adaptive as study
from test_range_entries import K, days, market
from test_signal_sources import HybridCase
from test_tp1_selection import LOSS, WIN, tape
from test_tp1_study import FLAT, RETURN, TOUCH, candles, play
from xauusd_accounting import EntryControls


VECTOR = (0., 0., 0., 0., 0.)
EV = dict(tp1_net_usd=15.7, tp2_net_usd=39.7, stop_usd=20.6, extra_cost_usd=.6)


class WindowTests(HybridCase):
    def test_inclusive_calendar_bounds_and_strictly_earlier_equal_count(self):
        now = pd.Timestamp("2024-02-29 15:00", tz="UTC")
        left = pd.Timestamp("2021-02-28 15:00", tz="UTC")
        wide = pd.Timestamp("2019-02-28 15:00", tz="UTC")
        step = pd.Timedelta(minutes=30)
        dates = [wide + j*step for j in range(-1, 29)] + [left-step] + [left + j*step for j in range(30)]
        outcomes = [play([x], "two_early") for x in (WIN, LOSS)]
        history = [study.Observation(j, t, VECTOR, None, outcomes[j%2]) for j, t in enumerate(dates)]
        m, n = study.forecasts(history, now, VECTOR, None, EV)
        self.assertEqual(n, 30)
        for name, a, b in (("full", 0, 60), ("roll60", 1, 60), ("roll36", 31, 60), ("older_equal", 1, 30)):
            self.assertEqual((m[name]["first_idx"], m[name]["last_idx"], m[name]["train_n"]), (a, b, b-a+1))
        self.assertEqual(m["roll36"], m["roll36_state"])
        self.assertIsNone(study.forecasts(history[2:], now, VECTOR, None, EV)[0]["older_equal"])
        later, n = study.forecasts(history, now+step, VECTOR, None, EV)
        self.assertEqual(n, 29)
        self.assertIsNone(later["roll36"])
        self.assertIsNone(later["roll36_state"])
        self.assertEqual(later["roll60"]["first_idx"], 2)

    def test_weak_state_shrinks_each_outcome_and_unknown_uses_pool(self):
        at = pd.Timestamp("2024-01-01", tz="UTC")
        full, partial, loss = [play(path, "two_early") for path in ([WIN], [TOUCH, RETURN], [LOSS])]
        history = [study.Observation(j, at, VECTOR, "local" if j < 5 else "other", fill)
                   for j, fill in enumerate([full]*5 + [partial]*10 + [loss]*15)]
        pooled = study._estimate(history, VECTOR, "local", EV)
        local = study._estimate(history, VECTOR, "local", EV, adapt=True)
        self.assertTrue(local["adapted"])
        self.assertEqual((local["matches"], local["hits"]), (5, 15))
        self.assertGreater(local["p"], pooled["p"])
        self.assertAlmostEqual(pooled["hit_usd"], 15.7+39.7/3)
        self.assertAlmostEqual(local["hit_usd"], 15.7+39.7*(5+20/3)/25)
        self.assertAlmostEqual(local["miss_usd"], -20.6)
        for label in (None, "unseen"):
            self.assertEqual(study._estimate(history, VECTOR, label, EV, adapt=True),
                             study._estimate(history, VECTOR, label, EV))
        for rare in (history[:4]+history[-1:]*26, history[:1]*26+history[-4:]):
            self.assertIsNone(study._estimate(rare, VECTOR, "local", EV, adapt=True))

    def test_volatility_window_ends_before_signal(self):
        bars = candles([FLAT]*963)
        bars["ATR"] = 10.
        self.assertIsNone(study.market_state(bars, 961, .3))
        self.assertEqual(study.market_state(bars, 962, .29), "range.low")
        bars.loc[bars.index[960], "ATR"] = 11.
        self.assertEqual(study.market_state(bars, 962, -.30), "trend.high")
        bars.loc[bars.index[-2:], ["Close", "ATR"]] = [9999., np.nan]
        self.assertEqual(study.market_state(bars, 962, .30), "trend.high")
        bars.loc[bars.index[0], "ATR"] = 0.
        self.assertIsNone(study.market_state(bars, 962, .30))


class ReplayTests(HybridCase):
    def test_release_at_100_bars_not_exit_and_no_label_from_open_runner(self):
        bars = candles([FLAT]*30 + [WIN, LOSS]*15 + [WIN] + [FLAT]*98 + [TOUCH])
        gross = tape(bars, [*range(30, 61), 158, 159])
        controls = EntryControls()
        out = study.compare(bars, [158], gross, controls)
        a, b = out["opportunities"]
        self.assertIsNone(a["models"]["roll36"])
        self.assertEqual((b["latest_train_idx"], b["recent_n"], b["models"]["roll36"]["hits"]), (59, 30, 15))
        self.assertTrue(b["observed_tp1"])
        self.assertIsNone(b["shadow_pnl"])
        v = out["validation"]
        self.assertEqual((v["pending"], v["common"]["n"]), (2, 0))
        bars.loc[bars.index[-1], ["High", "Low", "Close"]] = LOSS[1:]
        preview, shadow = study.opportunities(bars, gross, controls, preview=True)
        self.assertNotIn(159, shadow)
        self.assertEqual(preview[159]["models"], b["models"])
        updated = study.compare(bars, [158], gross, controls)
        v = updated["validation"]
        self.assertEqual((v["pending"], v["common"]["n"], v["stale_test"]["n"]), (0, 1, 0))
        self.assertAlmostEqual(v["common"]["models"]["full"]["brier"], b["signal"]**2)
        self.assertAlmostEqual(v["common"]["zero_mse"], (21.2/20.6)**2)
        self.assertAlmostEqual(v["common"]["realized_usd"], -21.2)
        self.assertEqual(v["common"]["models"]["full"], v["common"]["models"]["roll36"])
        json.dumps(out, allow_nan=False)

    def test_same_candidates_separate_cooldowns_and_common_support_book(self):
        bars = candles([FLAT]*30 + [WIN]*25 + [LOSS]*5 + [WIN]*5 + [LOSS]*25 +
                       [FLAT]*99 + [LOSS, (3600, 3721, 3598, 3700)])
        bars.index = (bars.index[:60] - pd.DateOffset(years=4)).append(bars.index[60:])
        gross = tape(bars, [*range(30, 90), 189, 190])
        gross[190][0].tp2_price = 3720
        controls = EntryControls()
        with patch.object(study.selection, "features", return_value=VECTOR):
            out = study.compare(bars, [189, 190], gross, controls)
            old = study.selection.compare(bars, [189, 190], gross, controls, net_ev=True)
            del gross[89]  # only 29 mature recent rows remain
            sparse = study.compare(bars, [189], gross, controls)
        books = out["strategies"]
        for key, value in old["strategies"]["stress_ev.early"].items():
            if key != "comparisons":
                self.assertEqual(books["full"][key], value)
        self.assertEqual(books["full"]["portfolio_vetoes"], {"cooldown": 1})
        self.assertEqual(books["full"]["trades"][0]["bar_idx"], 189)
        self.assertEqual(books["roll36"]["trades"][0]["bar_idx"], 190)
        self.assertAlmostEqual(books["full"]["stress_drawdown_usd"], 21.2)
        self.assertAlmostEqual(books["roll36"]["stress_usd"], 134.8)
        v = out["validation"]
        self.assertEqual((v["stale_test"]["n"], v["equal_n"]["n"]), (2, 2))
        self.assertEqual(sum(w["stale_test"]["n"] for w in out["folds"]), 2)
        self.assertEqual(v["by_state"]["unknown"]["n"], 2)
        s = v["stale_test"]["models"]
        self.assertAlmostEqual(s["recent_p_only"]["mse_planned_r"], s["roll36"]["mse_planned_r"])
        self.assertAlmostEqual(s["recent_payoff_only"]["mse_planned_r"], s["full"]["mse_planned_r"])
        for name, book in books.items():
            self.assertEqual(book["eligible"], book["fills"]+sum(book["portfolio_vetoes"].values()))
            self.assertEqual(book["n"], sum(w["strategies"][name]["n"] for w in out["folds"]))
            self.assertAlmostEqual(book["forecast"]["realized_usd"], book["stress_usd"])
        self.assertEqual(sparse["validation"]["coverage"]["full"], 2)
        self.assertEqual(sparse["validation"]["common"]["n"], 0)
        self.assertEqual(sparse["strategies"]["full"]["n"], 1)
        self.assertIsNone(sparse["strategies"]["shared_full"]["stress_usd"])
        json.dumps(out, allow_nan=False)

    def test_paired_quarter_uses_candidate_counts_and_skips_empty_resamples(self):
        quarters = [100, 100, 100, 101, 103, 104]
        loss = {"a": dict(brier=np.array([1., 1., 1., 0., 0., 0.]), mse_planned_r=np.zeros(6)),
                "b": dict(brier=np.zeros(6), mse_planned_r=np.ones(6))}
        with patch.object(study.np.random, "default_rng") as rng:
            rng.return_value.integers.return_value = np.array([[0, 1, 2, 3, 4], [0, 0, 1, 2, 2], [2]*5])
            result = study._paired_errors(quarters, loss, [("a", "b")])["a-b"]
            rng.return_value.integers.assert_called_once_with(5, size=(10_000, 5))
        self.assertEqual(result["brier"]["delta"], .5)
        np.testing.assert_allclose(result["brier"]["ci95"], np.quantile([.5, 6/7], [.025, .975]))
        self.assertEqual(result["mse_planned_r"]["ci95"], [-1., -1.])
        small = study._paired_errors([100]*6, loss, [("a", "b")])["a-b"]
        self.assertIsNone(small["brier"]["ci95"])

    def test_preview_keeps_price_size_and_cold_start_gates(self):
        cut = market(False).iloc[:K+2].copy()
        snap = study.study(cut, days(cut), None)
        self.assertEqual(snap["status"], "insufficient_history")
        self.assertFalse(snap["plan"]["accepted"])
        cut.loc[cut.index[-1], ["High", "Low", "Close", "ATR"]] = [3900, 3200, 3200, 800]
        self.assertEqual(study.study(cut, days(cut), None), snap)
        capped = study.study(cut, days(cut), None, controls=EntryControls(risk_usd=20))
        self.assertEqual(capped["status"], "one_step")
        self.assertEqual(study.study(cut.iloc[:-1], days(cut), None)["status"], "no_signal")


if __name__ == "__main__":
    unittest.main()
