"""Net expectancy must be known at the open, before exposure and realized P&L."""
import json
import sys
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import replay_selection as study
from test_range_entries import K, days, market
from test_signal_sources import HybridCase
from test_tp1_selection import ARM, LOSS, WIN, tape
from test_tp1_study import FLAT, RETURN, TOUCH, candles, order, play
from xauusd_accounting import EntryControls


def history(*groups, sell=False):
    past = study.PayoffHistory()
    for count, path in groups:
        f = play(path, "two_early", sell)
        for _ in range(count):
            past.observe(f)
    return past


def score(past, p, *, sell=False, lots=.02, tp=16):
    t = order(candles([FLAT], sell), sell=sell, lots=lots, tp=tp)
    d = study._plan(t, EntryControls())
    d.update(train_n=past.hits+past.misses, signal=p, geometry=.25, gates=["all", "ready"])
    past.annotate(d, study.brackets._terms(t))
    return d


class PayoffTests(HybridCase):
    def test_one_costed_round_trip_and_independent_hurdles(self):
        for sell in (False, True):
            past = history((15, [WIN]), (15, [LOSS]), sell=sell)
            # Gross target legs = 16 + 40; full stop = 2 * 10; round trip = 2 * .30.
            d = score(past, .5, sell=sell)
            ev = d["ev"]
            for key, value in dict(cost_usd=.6, stop_usd=20.6, tp1_net_usd=15.7, tp2_net_usd=39.7,
                                   hit_usd=55.4, miss_usd=-20.6, before_cost_usd=18., signal_usd=17.4,
                                   stress_usd=16.8, geometry_usd=-1.6, signal_planned_r=17.4/20.6,
                                   break_even_p=20.6/76).items():
                self.assertAlmostEqual(ev[key], value)
            self.assertNotIn("geometry_ev", d["gates"])
            self.assertIn("stress_ev", d["gates"])
            self.assertNotIn("signal_ev", score(past, 20.6/76, sell=sell)["gates"])
            marginal = score(past, .273, sell=sell)
            self.assertIn("signal_ev", marginal["gates"])
            self.assertNotIn("stress_ev", marginal["gates"])

    def test_reprice_partial_hits_and_scratches_at_todays_size_and_target(self):
        past = history((10, [WIN]), (10, [TOUCH, RETURN]), (5, [LOSS]), (5, [ARM, RETURN]))
        # History used .02 lots. This .03 order banks two steps at a different TP1.
        ev = score(past, .4, lots=.03, tp=21)["ev"]
        self.assertAlmostEqual(ev["second_capture"], .5)
        self.assertAlmostEqual(ev["miss_planned_r"], -.5)
        self.assertAlmostEqual(ev["hit_usd"], 2*20.7 + .5*39.7)
        self.assertAlmostEqual(ev["miss_usd"], -.5*30.9)
        self.assertAlmostEqual(ev["signal_usd"], 15.23)
        self.assertAlmostEqual(ev["stress_usd"], 15.23-.9)

    def test_signed_gap_outcomes_and_insufficient_support(self):
        gap = (3582, 3595, 3580, 3585)
        past = history((15, [TOUCH, gap]), (15, [ARM, gap]))
        ev = score(past, .9)["ev"]
        self.assertAlmostEqual(ev["hit_usd"], 15.7-18.3)
        self.assertAlmostEqual(ev["miss_usd"], -36.6)
        self.assertIsNone(ev["break_even_p"])
        self.assertEqual(ev["status"], "nonpositive_ev")
        for n in (0, 4, 26, 30):
            d = score(history((n, [WIN]), (30-n, [LOSS])), .9)
            self.assertEqual(d["ev"]["status"], "insufficient_outcomes")
            self.assertIsNone(d["ev"]["signal_usd"])
            self.assertNotIn("ev_ready", d["gates"])
        with self.assertRaises(ValueError):
            past.observe(play([TOUCH], "two_early"))
        with self.assertRaises(ValueError):
            past.observe(play([WIN], "hybrid"))


class ReplayTests(HybridCase):
    def test_mature_labels_only_and_open_runner_not_a_settled_return(self):
        bars = candles([FLAT]*30 + [WIN, LOSS]*15 + [WIN] + [FLAT]*98 + [TOUCH])
        gross = tape(bars, [*range(30, 61), 158, 159])
        controls = EntryControls()
        d = study.compare(bars, [158], gross, controls, net_ev=True)
        a, b = d["opportunities"]
        self.assertEqual(a["ev"]["status"], "insufficient_history")
        self.assertEqual((b["latest_train_idx"], b["ev"]["hit_n"], b["ev"]["miss_n"]), (59, 15, 15))
        self.assertTrue(b["observed_tp1"])
        self.assertIsNone(b["shadow_pnl"])
        v = d["validation"]["ev"]
        self.assertEqual((v["n"], v["pending"], v["mse_planned_r"]["signal"]), (0, 1, None))
        bars.loc[bars.index[159], ["High", "Low", "Close"]] = LOSS[1:]
        preview, shadow = study.opportunities(bars, gross, controls, preview=True, net_ev=True)
        self.assertNotIn(159, shadow)
        self.assertEqual(preview[159]["ev"], b["ev"])
        changed = study.compare(bars, [158], gross, controls, net_ev=True)
        self.assertEqual(changed["opportunities"][1]["ev"], b["ev"])
        v = changed["validation"]["ev"]
        self.assertEqual((v["n"], v["pending"]), (1, 0))
        self.assertAlmostEqual(v["mse_planned_r"]["zero"], 1.)
        self.assertAlmostEqual(v["mse_planned_r"]["signal"], (b["ev"]["signal_planned_r"]+1)**2)
        self.assertFalse(any(t.closed for t, _ in gross.values()))
        json.dumps(d, allow_nan=False)

    def test_same_probability_different_room_and_new_fill_after_skipping_a_loss(self):
        bars = candles([FLAT]*30 + [WIN, LOSS]*15 + [FLAT]*99 + [LOSS, WIN])
        gross = tape(bars, [*range(30, 60), 159, 160])
        gross[159][0].tp1_price, gross[159][0].tp2_price = 3610.6, 3612
        original = study.forecast

        def fixed(vector, past, labels):
            if len(labels) < 30:
                return original(vector, past, labels)
            return dict(train_n=len(labels), prior=.5, geometry=.25, signal=.4, gates=["all", "ready"])

        with patch.object(study, "forecast", fixed):
            d = study.compare(bars, [159, 160], gross, EntryControls(), net_ev=True)
            old = study.compare(bars, [159, 160], gross, EntryControls())
        books = d["strategies"]
        self.assertNotIn("ev", old["validation"])
        self.assertNotIn("ev", old["opportunities"][0])
        self.assertEqual({k: books[k] for k in old["strategies"]}, old["strategies"])
        self.assertEqual(books["signal.early"]["n"], 0)  # hit-rate gate rejects both
        self.assertNotIn("signal_ev.two", books)
        self.assertEqual(books["ev_ready.early"]["portfolio_vetoes"], {"cooldown": 1})
        book = books["signal_ev.early"]
        self.assertEqual([t["bar_idx"] for t in book["trades"]], [160])
        diff = book["comparisons"]["all.early"]
        self.assertEqual((diff["matched"], diff["removed"], diff["added"]), (0, 1, 1))
        self.assertAlmostEqual(diff["avoided_usd"], 20.6)
        self.assertAlmostEqual(diff["delta_usd"], 76.)
        self.assertAlmostEqual(d["validation"]["ev"]["selected"]["realized_usd"], 55.4)
        self.assertAlmostEqual(d["validation"]["ev"]["rejected"]["realized_usd"], -20.6)
        for name, stats in books.items():
            self.assertEqual(stats["eligible"], stats["fills"]+sum(stats["portfolio_vetoes"].values()))
            self.assertEqual(stats["n"], sum(w["test"][name]["n"] for w in d["folds"]))

    def test_preview_preserves_signal_price_and_size_vetoes(self):
        cut = market(False).iloc[:K+2].copy()
        out = study.study(cut, days(cut), None, net_ev=True)
        self.assertEqual(out["ev_early_status"], "insufficient_history")
        self.assertIsNone(out["plan"]["ev"]["signal_usd"])
        cut.loc[cut.index[-1], ["High", "Low", "Close", "ATR"]] = [3900, 3200, 3200, 800]
        self.assertEqual(study.study(cut, days(cut), None, net_ev=True), out)
        capped = study.study(cut, days(cut), None, controls=EntryControls(risk_usd=20), net_ev=True)
        self.assertEqual(capped["ev_early_status"], "one_step")
        self.assertNotIn("ev", capped["plan"])
        self.assertEqual(study.study(cut.iloc[:-1], days(cut), None, net_ev=True)["ev_early_status"], "no_signal")


if __name__ == "__main__":
    unittest.main()
