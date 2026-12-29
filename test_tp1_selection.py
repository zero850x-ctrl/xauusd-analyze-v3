"""Offline entry scoring, executable two-leg orders and selection costs."""
import json
import math
import sys
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import backtest as bt
import replay_selection as study
import replay_tp1 as tp
from test_range_entries import K, days, market
from test_signal_sources import HybridCase
from test_tp1_study import FLAT, RETURN, TOUCH, candles, order, play
from xauusd_accounting import EntryControls
from xauusd_entry import Break


WIN = (3600, 3641, 3598, 3637)
LOSS = (3600, 3602, 3588, 3592)
ARM = (3600, 3612, 3596, 3610.600)


def tape(bars, indices, sell=False, **kwargs):
    out = {}
    for i in indices:
        t = order(bars, i, sell, **kwargs)
        t.signal_date = bars.index[i-1]
        lo, hi = (3601, 3640) if sell else (3560, 3599)
        event = Break(i-1, t.side, lo, hi, float(bars.Close.iat[i-1]), t.atr)
        out[i] = t, event
    return out


class ExecutableTests(HybridCase):
    def test_exact_lots_and_no_runner_for_either_direction(self):
        for rule in tp.TWO_STAGE:
            for sell in (True, False):
                for units in (2, 3, 4, 5):
                    first, second = units-units//2, units//2
                    f = play([WIN, LOSS], rule, sell, lots=units/100)
                    self.assertEqual(f.weights, (first, second, 0))
                    self.assertTrue(f.on_grid(.01))
                    self.assertEqual((f.trade.exit_reason, f.trade.bars_held, f.trade.pnl_tp3), ("TP2", 1, 0))
                    self.assertAlmostEqual(f.trade.total_pnl, 15.7*first+39.7*second)
                    self.assertAlmostEqual(f.planned_r, f.terms["tp2_then_be"])
                    f = play([TOUCH, RETURN], rule, sell, lots=units/100)
                    self.assertAlmostEqual(f.trade.total_pnl, 15.7*first)
                    self.assertAlmostEqual(f.planned_r, f.terms["tp1_then_be"])
            for lots in (.01, .025):
                with self.assertRaises(ValueError):
                    play([WIN], rule, lots=lots)

    def test_early_floor_needs_a_close_and_cannot_protect_the_trigger_bar_or_a_gap(self):
        for sell in (False, True):
            path = [ARM, RETURN, TOUCH, RETURN]
            normal = play(path, "two", sell)
            early = play(path, "two_early", sell)
            self.assertEqual((normal.first_bar, normal.trade.bars_held), (3, 4))
            self.assertEqual((early.first_bar, early.trade.bars_held, early.be_exit), (None, 2, True))
            self.assertAlmostEqual(early.trade.total_pnl, 0)
            path[0] = (*ARM[:3], 3610.599)
            self.assertEqual(play(path, "two_early", sell).first_bar, 3)
            gap = play([ARM, (3582, 3595, 3580, 3585)], "two_early", sell)
            self.assertAlmostEqual(gap.trade.total_pnl, -18.3*2)
            self.assertTrue(gap.be_exit)
            same = play([(3600, 3612, 3589, 3611)], "two_early", sell)
            self.assertAlmostEqual(same.planned_r, -1)

    def test_risk_then_grid_before_admission_never_upsizes(self):
        bars = candles([FLAT]*30 + [WIN])
        for budget, step, reason, allowed in ((20, .01, "one_step", 1), (10, .01, "below minimum lot", 0),
                                               (None, .02, "off_grid", 0)):
            gross = tape(bars, [30], lots=.03)
            d = study.compare(bars, [30], gross, EntryControls(risk_usd=budget, lot_step=step))
            self.assertEqual(d["size_vetoes"], {reason: 1})
            self.assertEqual(d["strategies"]["lot_thirds"]["n"], allowed)
            self.assertEqual(d["strategies"]["all.early"]["n"], 0)
            self.assertNotIn("train_n", d["opportunities"][0])
            self.assertEqual(gross[30][0].position_size, .03)
        d = study.compare(bars, [30], tape(bars, [30], lots=.03), EntryControls(risk_usd=20.6, lot_step=.005))
        t, = d["strategies"]["all.early"]["trades"]
        self.assertEqual((t["position"], t["weights"], t["planned_loss_usd"]), (.02, (2, 2, 0), 20.6))
        self.assertEqual(d["opportunities"][0]["tp1_lots"], .01)
        rejected = study.compare(bars, [30], tape(bars, [30], tp=10.599), EntryControls())
        self.assertEqual(rejected["net_eligible"], 0)


class PredictionTests(HybridCase):
    def test_pre_signal_returns_exclude_breakout_and_features_are_direction_symmetric(self):
        history = [(v, v+1, v-1, v) for v in range(3570, 3591)]
        for sell in (True, False):
            bars = candles(history + [(3590, 3602, 3586, 3600), WIN], sell)
            args = tape(bars, [22], sell)[22]
            vector = study.features(bars, *args)
            for a, b in zip(vector, (math.log(10/16), math.log(.8), .75, 1., .1)):
                self.assertAlmostEqual(a, b)
            bars.loc[bars.index[22], ["High", "Low", "Close"]] = [3900, 3100, 3200]
            self.assertEqual(study.features(bars, *args), vector)
            bars = candles([FLAT]*21 + [(3600,)*4, LOSS], sell)
            self.assertEqual(study.features(bars, *tape(bars, [22], sell)[22])[2:4], (0., 0.))

    def test_same_price_control_separates_signal_information_and_uses_common_hurdle(self):
        good, bad = (0., 0., 1., 0., .1), (0., 0., -1., 0., .1)
        history, y = [good, bad]*15, [1, 0]*15
        a, b = (study.forecast(x, history, y) for x in (good, bad))
        self.assertEqual((a["prior"], a["geometry"], b["geometry"]), (.5, .5, .5))
        self.assertGreater(a["signal"], .5)
        self.assertLess(b["signal"], .5)
        self.assertEqual(a["gates"], list(study.GATES))
        self.assertEqual(b["gates"], ["all", "ready", "geometry"])
        for bit in (0, 1):
            estimate = study.forecast(good, history, [bit]*30)
            self.assertAlmostEqual(estimate["prior"], (30*bit+1)/32)
            self.assertTrue(0 < estimate["signal"] < 1)

    def test_fast_fills_wait_100_bars_even_during_exposure_and_preview_uses_only_open(self):
        # 31 fast outcomes; only 30 have aged 100 candles by the open at 159.
        bars = candles([FLAT]*30 + [WIN, LOSS]*15 + [WIN] + [FLAT]*98 + [LOSS])
        courses = tape(bars, [*range(30, 61), 158, 159])
        result = study.compare(bars, [158], courses, EntryControls())
        a, b = result["opportunities"]
        self.assertEqual((a["train_n"], a["latest_train_idx"], a["signal"], a["gates"]), (29, 58, None, ["all"]))
        self.assertEqual((b["train_n"], b["latest_train_idx"], b["prior"]), (30, 59, .5))
        self.assertIn("ready.early", b["filled_by"])
        self.assertNotIn("all.early", b["filled_by"])  # still in the position opened at 158
        self.assertFalse(b["observed_tp1"])
        self.assertEqual((result["cold_start"], result["validation"]["observed"]), (1, 1))
        bars.loc[bars.index[159], ["High", "Low", "Close"]] = WIN[1:]
        full, shadow = study.opportunities(bars, courses, EntryControls())
        cut, preview = study.opportunities(bars, courses, EntryControls(), preview=True)
        self.assertNotIn(159, preview)
        self.assertTrue(shadow[159].trade.tp1_hit)
        self.assertEqual(full[159], cut[159])
        self.assertEqual(full[159], {k: b[k] for k in full[159]})
        self.assertFalse(any(t.closed or t.bars_held for t, _ in courses.values()))
        json.dumps(result, allow_nan=False)

    def test_timeout_is_mature_and_pending_is_not_a_negative(self):
        for last, known in ((FLAT, 0), (TOUCH, 1)):
            bars = candles([FLAT]*159 + [last])
            d = study.compare(bars, [159], tape(bars, [*range(30, 60), 159]), EntryControls())
            row, = d["opportunities"]
            self.assertEqual(row["train_n"], 30)
            self.assertEqual(row["observed_tp1"], True if known else None)
            self.assertIsNone(row["shadow_pnl"])
            v = d["validation"]
            self.assertEqual(v["observed"], known)
            self.assertEqual(v["opportunities"]["ready"]["censored"], 1-known)
            self.assertEqual(v["forecasts"]["prior"]["brier"], (31/32)**2 if known else None)
            self.assertEqual(d["strategies"]["ready.early"]["marks_excluded"], 1)
            self.assertEqual(d["strategies"]["ready.early"]["n"], 0)


class PortfolioTests(HybridCase):
    def test_early_release_changes_exposure_but_not_forced_pairs(self):
        bars = candles([FLAT]*30 + [ARM, RETURN] + [FLAT]*4 + [LOSS, LOSS])
        gross = tape(bars, [30, 35, 36, 37])
        d = study.compare(bars, [30, 36], gross, EntryControls())
        a, b = (d["strategies"][k] for k in ("all.two", "all.early"))
        self.assertEqual([t["bar_idx"] for t in a["trades"]], [30, 37])
        self.assertEqual([t["bar_idx"] for t in b["trades"]], [30, 36])
        self.assertEqual(b["portfolio_vetoes"], {"cooldown": 2})
        self.assertEqual((b["same_entries"]["n"], b["same_entries"]["better"]), (2, 1))
        delta = b["comparisons"]["all.two"]
        self.assertEqual((delta["matched"], delta["removed"], delta["added"]), (1, 1, 1))
        self.assertAlmostEqual(delta["delta_usd"], 20.6)
        resumed = study.compare(bars, [36], gross, EntryControls(), details=False)
        self.assertNotIn("opportunities", resumed)
        self.assertEqual(resumed["strategies"]["all.two"]["portfolio_vetoes"], {"open_position": 1})
        for name, stats in d["strategies"].items():
            self.assertEqual(stats["eligible"], stats["fills"]+sum(stats["portfolio_vetoes"].values()))
            self.assertEqual(stats["n"], sum(w["test"][name]["n"] for w in d["folds"]))

    def test_skips_separate_missed_profits_from_avoided_losses_and_unsettled_marks(self):
        base = {0: play([WIN], "two"), 6: play([LOSS], "two"), 12: play([FLAT], "two")}
        d = study.difference(base, {7: play([TOUCH, RETURN], "two")})
        self.assertEqual((d["removed"], d["removed_tp1"], d["added"]), (2, 1, 1))
        self.assertAlmostEqual(d["foregone_usd"], 55.4)
        self.assertAlmostEqual(d["avoided_usd"], 20.6)
        self.assertAlmostEqual(d["delta_usd"], 15.7-55.4+20.6)
        self.assertAlmostEqual(d["delta_r"], d["added_r"]+d["avoided_r"]-d["foregone_r"])

    def test_locked_refs_preview_and_no_signal(self):
        for sell in (False, True):
            bars = market(sell)
            first = bars.index[K].date()
            d = study.study(bars, days(bars), first, 1)
            ref = tp.study(bars, days(bars), first, 1)
            for key in ("hybrid", "lot_thirds"):
                for field in ("net_r", "tp1_hits", "net_usd", "stress_r", "portfolio_vetoes"):
                    self.assertEqual(d["strategies"][key][field], ref["strategies"][key][field])
            cut = bars.iloc[:K+2].copy()
            out = study.study(cut, days(cut), None)
            p, s = out["plan"], -1 if sell else 1
            self.assertEqual(out["signal_early_status"], "insufficient_history")
            self.assertAlmostEqual(p["tp1_lots"]+p["tp2_lots"], p["lots"])
            self.assertAlmostEqual(p["be_trigger"], p["quote"]+s*.3)
            self.assertAlmostEqual(p["early_be_close"], p["be_trigger"]+s*p["loss_per_oz"])
            self.assertNotIn("tp1_then_be", p)
            cut.loc[cut.index[-1], ["High", "Low", "Close", "ATR"]] = [3900, 3200, 3200, 800]
            self.assertEqual(study.study(cut, days(cut), None), out)
            small = study.study(cut, days(cut), None, controls=EntryControls(risk_usd=20))
            self.assertEqual(small["signal_early_status"], "one_step")
            self.assertNotIn("tp1_lots", small["plan"])
            self.assertEqual(study.study(cut.iloc[:-1], days(cut), None)["signal_early_status"], "no_signal")
        with patch.object(bt, "MAX_BARS_HELD", 99), self.assertRaises(ValueError):
            study.compare(bars, [K], {}, EntryControls())


if __name__ == "__main__":
    unittest.main()
