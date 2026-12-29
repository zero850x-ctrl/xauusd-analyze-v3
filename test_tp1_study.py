"""Paired TP1 exits, first-passage labels and causal probability estimates."""
import json
import sys
import unittest
from unittest.mock import patch

import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import backtest as bt
import replay_brackets as r9
import replay_tp1 as study
from test_range_entries import K, PRICES, days, market
from test_signal_sources import HybridCase
from xauusd_accounting import EntryControls, entry_fill, quote_price


def candles(path, sell=False):
    index = pd.date_range("2025-01-01", periods=len(path), freq="30min", tz="UTC")
    bars = pd.DataFrame(path, index=index, columns=PRICES, dtype=float)
    if sell:
        bars[PRICES] = 7200 - bars[["Open", "Low", "High", "Close"]].to_numpy()
    return bars


def order(bars, i=0, sell=False, tp=16, lots=.02):
    side, sign = ("SELL", -1) if sell else ("BUY", 1)
    q = float(bars.Open.iat[i])
    t = bt.Trade(i, bars.index[i], side, "Test", entry_fill(q, side), q-sign*10,
                 quote_price(q+sign*tp), q+sign*40, 10, lots, True, "HIGH", "locked")
    t.quoted_entry = q
    return t


def play(path, rule="hybrid", sell=False, **kwargs):
    bars = candles(path, sell)
    rows = bars[["High", "Low", "Close", "Open"]].to_numpy()
    t = order(bars, sell=sell, **kwargs)
    return study.simulate(t, rows, bars.index, rule, .01)


TOUCH = (3600, 3617, 3595, 3602)
RETURN = (3602, 3605, 3599, 3601)
FLAT = (3600, 3601, 3599, 3600)


class ExitTests(HybridCase):
    def test_allocation_includes_cost_and_never_rounds_up_the_entry(self):
        terms = {"loss_per_oz": 10.3, "gain_per_oz": 20.6}
        for lots, split in ((.01, (1, 0, 0)), (.02, (1, 1, 0)), (.03, (1, 1, 1)), (.04, (2, 1, 1))):
            self.assertEqual(study.allocation("lot_thirds", lots, .01, terms), split)
        self.assertEqual(study.allocation("lot_bank_one", .02, .01, terms), (1, 1, 0))
        terms["gain_per_oz"] -= .001
        self.assertEqual(study.allocation("lot_bank_one", .02, .01, terms), (2, 0, 0))
        with self.assertRaises(ValueError):
            study.allocation("lot_thirds", .025, .01, terms)
        with self.assertRaises(ValueError):
            play([FLAT], tp=10.599)
        with self.assertRaises(ValueError):
            play([FLAT], "unknown")

    def test_first_fill_and_net_be_are_costed_once_for_all_weights(self):
        for sell in (False, True):
            for rule, share in (("hybrid", 1/3), ("half", .5), ("front", 2/3), ("bank_one", 10.3/15.7),
                                ("all_tp1", 1), ("lot_thirds", .5), ("lot_bank_one", 1)):
                with self.subTest(sell=sell, rule=rule):
                    f = play([TOUCH, RETURN], rule, sell)
                    t = f.trade
                    self.assertAlmostEqual(t.total_pnl, 15.7 * share * 2)
                    self.assertAlmostEqual(f.planned_r, 15.7 * share / 10.3)
                    self.assertAlmostEqual(f.terms["tp1_then_be"], f.planned_r)
                    self.assertEqual((t.position_size, f.first_bar, t.bars_held), (.02, 1, 1 if share == 1 else 2))
                    self.assertEqual(f.be_exit, share < 1)
                    self.assertEqual(f.on_grid(.01), rule.startswith("lot_") or rule == "all_tp1")
                    if share < 1:
                        self.assertAlmostEqual(t.exit_price, t.entry_price)

    def test_flatten_on_last_paid_target_and_no_phantom_runner(self):
        for sell in (False, True):
            path = [(3600, 3641, 3598, 3637), (3637, 3638, 3600, 3601)]
            a = play(path, "lot_thirds", sell, lots=.01).trade
            self.assertEqual((a.tp2_hit, a.bars_held, a.exit_reason), (False, 1, "TP1"))
            b = play(path, "lot_thirds", sell).trade
            self.assertEqual((b.tp2_hit, b.bars_held, b.exit_reason), (True, 1, "TP2"))
            self.assertAlmostEqual(b.total_pnl, 15.7+39.7)
            c = play(path, "lot_thirds", sell, lots=.03).trade
            self.assertEqual((c.tp2_hit, c.bars_held, c.exit_reason), (True, 2, "Trailing stop"))
            self.assertAlmostEqual(c.total_pnl, 15.7+39.7+21.7)
            flat = play(path, "bank_one", sell, tp=10.6).trade
            self.assertEqual((flat.tp2_hit, flat.exit_reason, flat.bars_held), (False, "TP1", 1))

    def test_confirmed_close_not_wick_and_floor_cannot_loosen_a_tighter_trail(self):
        for sell in (False, True):
            path = [TOUCH, (3602, 3614, 3599, 3613), (3613, 3614, 3600, 3601)]
            self.assertEqual(play(path, sell=sell, tp=12).trade.bars_held, 2)
            delayed = play(path, "close_be", sell, tp=12)
            self.assertEqual((delayed.trade.bars_held, delayed.be_exit), (3, True))
            self.assertTrue(play(path, "trail_only", sell, tp=12).marked)
            for rule in ("hybrid", *study.PROTECTION):
                f = play([(3600, 3623, 3595, 3621), (3621, 3622, 3595, 3600)], rule, sell)
                self.assertFalse(f.be_exit)
                self.assertAlmostEqual(f.trade.exit_price, 3594.15 if sell else 3605.85)

    def test_whole_trade_floor_uses_banked_gain_and_gap_can_still_lose(self):
        for sell in (False, True):
            path = [TOUCH, (3602, 3603, 3589, 3592)]
            self.assertAlmostEqual(play(path, "basket_be", sell).trade.total_pnl, 0)
            self.assertGreater(play(path, "basket_be", sell, tp=16.001).trade.total_pnl, 0)
            self.assertLess(play(path, "trail_only", sell).trade.total_pnl, 0)
            gap = [TOUCH, (3582, 3595, 3580, 3585)]
            for rule in ("hybrid", "basket_be", "bank_one"):
                f = play(gap, rule, sell)
                self.assertAlmostEqual(f.trade.exit_price, 3618.15 if sell else 3581.85)
                self.assertAlmostEqual(f.trade.pnl_tp1, 15.7*2*f.weights[0]/sum(f.weights))
                self.assertLess(f.planned_r, f.terms["tp1_then_be"])

    def test_early_be_needs_full_net_r_close_and_does_not_start_trailing(self):
        for sell in (False, True):
            path = [(3600, 3612, 3596, 3610.6), RETURN, (3601, 3618, 3597, 3605), RETURN]
            early = play(path, "early_be", sell)
            self.assertEqual((early.be_exit, early.first_bar, early.trade.bars_held), (True, None, 2))
            self.assertAlmostEqual(early.planned_r, 0)
            self.assertEqual(play(path, sell=sell).first_bar, 3)
            path[0] = (3600, 3612, 3596, 3610.599)
            self.assertEqual(play(path, "early_be", sell).first_bar, 3)
            path = [(3600, 3618, 3597, 3617), (3617, 3619, 3602, 3618),
                    (3618, 3619, 3601, 3602), RETURN]
            early = play(path, "early_be", sell, tp=25)
            self.assertEqual((early.trade.bars_held, early.be_exit), (4, True))

    def test_ambiguous_candle_stop_first_sensitivity_and_opening_gap(self):
        for sell in (False, True):
            path = [FLAT, (3614, 3645, 3588, 3602)]
            for rule in ("hybrid", "all_tp1", "bank_one", "lot_thirds"):
                f = play(path, rule, sell)
                self.assertEqual((f.first_bar, f.trade.tp2_hit), (2, False))
                self.assertAlmostEqual(f.stop_first_r, -10.3/10.15)
                self.assertGreater(f.trade.rr_achieved, f.stop_first_r)
            tied = play([FLAT, (3603, 3618, 3588, 3602)], sell=sell)
            self.assertFalse(tied.trade.tp1_hit)
            self.assertAlmostEqual(tied.stop_first_r, tied.trade.rr_achieved)
            gap = play([FLAT, (3617, 3620, 3588, 3602)], sell=sell)
            self.assertIsNone(gap.contested_stop)
            self.assertEqual(gap.first_bar, 2)

    def test_trail_can_exit_before_tp1_without_being_an_initial_stop(self):
        path = [(3600, 3623, 3595, 3621), (3621, 3623, 3603, 3610), (3610, 3632, 3606, 3630)]
        for sell in (False, True):
            f = play(path, sell=sell, tp=30)
            rows = candles(path, sell)[["High", "Low", "Close", "Open"]].to_numpy()
            p, _ = study.probability_study({0: f}, 0, rows)
            self.assertEqual((p["original_hits"], p["hits"], f.trade.exit_reason), (1, 0, "Trailing stop"))
            self.assertGreater(f.planned_r, 0)

    def test_unsettled_positions_are_censored_and_timeout_is_final(self):
        for path, observed, hits in (([FLAT], 0, 0), ([TOUCH], 1, 1), ([FLAT]*100, 1, 0)):
            f = play(path)
            rows = candles(path)[["High", "Low", "Close", "Open"]].to_numpy()
            p, _ = study.probability_study({0: f}, 0, rows)
            self.assertEqual((p["observed"], p["hits"]), (observed, hits))
            self.assertEqual(p["horizons"]["1"]["n"], 1)
            self.assertEqual(p["horizons"]["100"]["n"], observed)
            self.assertEqual(f.marked, len(path) < 100)
            self.assertEqual(study._stats({0: f}, .01)["n"], int(not f.marked))
        self.assertIsNone(study._reach([])["rate"])
        self.assertAlmostEqual(f.trade.total_pnl, -.6)


class BookTests(HybridCase):
    def test_predict_then_observe_with_warmup_and_no_pending_outcomes(self):
        past = study.HitHistory()
        bars = candles([FLAT]*64)
        past.observe(play([TOUCH]))
        for i in range(30):
            t = order(bars, i, tp=16 if i < 10 else 25)
            self.assertIsNone(past.forecast(t)["tp1_probability"])
            t.tp1_hit = i < 10
            t.closed, t.exit_date = True, bars.index[i]
            past.observe(study.Fill(t, (1, 1, 1), {}))
        with self.assertRaises(ValueError):
            past.forecast(order(bars, 29))
        p = past.forecast(order(bars, 30))
        self.assertEqual((p["history_n"], p["bucket_n"]), (30, 10))
        self.assertEqual((p["prior_rate"], p["tp1_probability"]), (11/32, (10+20*11/32)/30))
        self.assertEqual(past.forecast(order(bars, 31, tp=30))["tp1_probability"], 11/32)

    def test_release_changes_admission_but_fixed_pairs_preserve_entries(self):
        bars = candles([TOUCH]+[(3602, 3605, 3601, 3604)]*5+
                       [(3604, 3606, 3593, 3604), (3604, 3606, 3593, 3604)])
        tape = {i: (order(bars, i), None) for i in (0, 5, 6, 7)}
        result = study.compare(bars, [0, 6], tape, EntryControls())
        a, b = (result["strategies"][name] for name in ("hybrid", "all_tp1"))
        self.assertEqual([t["bar_idx"] for t in a["trades"]], [0, 7])
        self.assertEqual([t["bar_idx"] for t in b["trades"]], [0, 6])
        self.assertEqual([t["bar_idx"] for t in b["forced_only"]], [7])
        self.assertEqual(b["portfolio_vetoes"], {"cooldown": 2})
        self.assertEqual(b["same_entries"]["n"], 2)
        self.assertEqual(b["vs_hybrid"]["matched"], 1)
        self.assertFalse(any(t.closed or t.bars_held for t, _ in tape.values()))
        cold = study.compare(bars, [6], tape, EntryControls())["strategies"]
        self.assertEqual(cold["hybrid"]["portfolio_vetoes"], {"open_position": 1})
        for name, s in result["strategies"].items():
            self.assertEqual(s["n"], sum(w["test"][name]["n"] for w in result["folds"]))
            self.assertAlmostEqual(s["net_r"], s["tp1_banked_r"]+s["after_tp1_r"]+s["miss_r"], places=4)
            if name != "hybrid":
                self.assertAlmostEqual(s["vs_hybrid"]["delta_r"], s["net_r"]-a["net_r"], delta=.00011)

    def test_control_reproduces_r9_and_no_open_bar_leaks_into_predictions(self):
        for sell in (False, True):
            bars = market(sell)
            start = bars.index[K].date()
            results = study.study(bars, days(bars), start, 1)
            json.dumps(results, allow_nan=False)
            ref = r9.study(bars, days(bars), start, 1)["strategies"]["fresh.both_net"]
            base = results["strategies"]["hybrid"]
            for field in ("n", "net_r", "net_usd", "stress_r", "max_drawdown_r", "tp1_hits", "tp2_hits"):
                self.assertEqual(base[field], ref[field])
            for field in ("entry", "stop", "tp1", "tp2", "exit", "pnl", "rr", "planned_r"):
                self.assertEqual(base["trades"][0][field], ref["trades"][0][field])
            cut = bars.iloc[:K+2].copy()
            before = study.study(cut, days(cut), None)
            self.assertIsNone(before["plan"]["tp1_probability"])
            cut.loc[cut.index[-1], ["High", "Low", "Close", "ATR"]] = [3900, 3200, 3200, 800]
            self.assertEqual(study.study(cut, days(cut), None), before)
            capped = study.study(bars, days(bars), start, 1, controls=EntryControls(risk_usd=5))
            for s in capped["strategies"].values():
                self.assertEqual((s["n"], s["tp1_rate"], s["portfolio_vetoes"]), (0, None, {"below minimum lot": 1}))
            with patch.object(bt, "HYBRID_EXIT", False), self.assertRaises(ValueError):
                study.study(cut, days(cut), None)


if __name__ == "__main__":
    unittest.main()
